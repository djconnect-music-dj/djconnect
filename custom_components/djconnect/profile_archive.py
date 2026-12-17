"""One portable, data-only archive for a single authorized DJConnect profile."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
import json
import re
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from .const import VERSION
from .domain.profile.dj_settings import SETTINGS_VERSION
from .discovery_artwork import strip_artwork
from .profile_export import _is_secret_key
from .profile_privacy import resolve_profile_privacy_policy

MAX_BYTES = 32 * 1024 * 1024
FILES = ("profile", "dj_settings", "music_dna", "chat", "sessions")
SCHEMA_VERSION = 1
SECTION_VERSIONS = {key: 1 for key in FILES}
MANIFEST = {
    "format": "djconnect.profile",
    "version": SCHEMA_VERSION,
    "release_version": VERSION,
    "section_versions": SECTION_VERSIONS,
    "files": [f"{key}.json" for key in FILES],
}
LOCAL_FIELDS = {
    "device_id", "client_id", "device_name", "preferred_device_id", "user_id",
    "pending_followup", "source_context", "source_binding", "audio_url", "images",
    "playback_actions", "confirmation_actions", "session_speech", "session_media_reference",
    "historical_entry_references", "provider_display_source", "media_reference",
    "artwork", "image_url", "artwork_url", "session_turn", "client_message_id",
    "device_token", "created_by", "turn_id", "playback_action", "action_url",
    "speech_processing_basis", "raw_audio", "prompt", "origin_message_id",
}


def portable(value):
    if isinstance(value, dict):
        return {key: portable(item) for key, item in value.items()
                if key.lower() not in LOCAL_FIELDS and (key == "last_profile_refresh" or not _is_secret_key(key))}
    if isinstance(value, list):
        return [portable(item) for item in value]
    if isinstance(value, str) and "/api/djconnect/" in value:
        return ""
    return value


def _serialize(parts):
    return encode_archive(portable(strip_artwork(parts)))


def encode_archive(parts):
    if set(parts) != set(FILES):
        raise ValueError("incomplete_archive")
    output = BytesIO()
    size = 0
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name, value in {"manifest": MANIFEST, **parts}.items():
            raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
            size += len(raw)
            if size > MAX_BYTES:
                raise ValueError("archive_too_large")
            archive.writestr(name + ".json", raw)
    if output.tell() > MAX_BYTES:
        raise ValueError("archive_too_large")
    return output.getvalue()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate_field")
    return result


class IncompatibleArchive(ValueError):
    """No known safe reader for the profile itself."""


@dataclass(frozen=True)
class ArchivePlan:
    parts: dict
    release: str
    skipped: tuple[str, ...]

    @property
    def needs_confirmation(self):
        return bool(self.skipped) or self.release.split(".")[:2] != VERSION.split(".")[:2]


def decode_archive(raw):
    """Only compatible archives may be used without the HA warning step."""
    plan = plan_archive(raw)
    if plan.needs_confirmation:
        raise IncompatibleArchive("confirmation_required")
    return plan.parts


def plan_archive(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("archive_too_large")
    with ZipFile(BytesIO(raw)) as archive:
        names = ["manifest.json", *MANIFEST["files"]]
        if sorted(archive.namelist()) != sorted(names):
            raise ValueError("invalid_archive_members")
        remaining = MAX_BYTES
        parts = {}
        for name in names:
            info = archive.getinfo(name)
            if (info.orig_filename != name or info.file_size > remaining or info.flag_bits & 1
                    or info.compress_type not in (ZIP_DEFLATED, ZIP_STORED)):
                raise ValueError("invalid_archive")
            with archive.open(info) as member:
                data = member.read(remaining + 1)
            remaining -= len(data)
            if remaining < 0 or len(data) != info.file_size:
                raise ValueError("invalid_size")
            parts[name[:-5]] = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    manifest = parts.pop("manifest")
    if (not isinstance(manifest, dict) or manifest.get("format") != MANIFEST["format"]
            or type(manifest.get("version")) is not int or manifest["version"] != SCHEMA_VERSION
            or manifest.get("files") != MANIFEST["files"]):
        raise IncompatibleArchive("unsupported_archive")
    release = manifest.get("release_version")
    versions = manifest.get("section_versions")
    if (not isinstance(release, str) or not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", release)
            or not isinstance(versions, dict)):
        raise IncompatibleArchive("missing_versions")
    skipped = []
    for key in FILES:
        version = versions.get(key)
        if type(version) is not int or version != SECTION_VERSIONS[key]:
            if key == "profile":
                raise IncompatibleArchive("unsupported_profile")
            skipped.append(key)
            parts[key] = [] if key in ("chat", "sessions") else {}
    defaults = parts["dj_settings"]
    if isinstance(defaults, dict) and defaults and (
            type(defaults.get("contract_version")) is not int or defaults["contract_version"] != SETTINGS_VERSION):
        skipped.append("dj_settings")
        parts["dj_settings"] = {}
    if any(not isinstance(parts[key], dict) for key in FILES[:3]) or any(
            not isinstance(parts[key], list) for key in FILES[3:]):
        raise ValueError("invalid_sections")
    json.dumps(parts, allow_nan=False)
    if portable(strip_artwork(parts)) != parts:
        raise ValueError("unsafe_archive")
    return ArchivePlan(parts, release, tuple(skipped))


async def _sessions(query, owner):
    sessions = []
    cursor = ""
    while True:
        page = await query.async_session_page(owner, cursor=cursor, include_active=True)
        for session in page["sessions"]:
            entries = []
            after = ""
            while True:
                timeline = await query.async_timeline_page(owner, session["session_id"], cursor=after)
                entries.extend(timeline["entries"])
                after = timeline["next_cursor"]
                if not after:
                    break
            sessions.append({**session, "entries": entries})
        cursor = page["next_cursor"]
        if not cursor:
            return sessions


async def export_archive(hass, owner):
    from .domain.storage import _profile_to_storage
    from .music_dna import _compact_store_data
    from .persistence.dj_settings import ProfileDJSettingsRepository
    from .profile_context import profile_storage
    from .session_conversation import async_history_grant_revision, query_service

    domain = hass.data["djconnect"]
    manager = profile_storage(hass)
    household = await manager.async_load()
    profile = household.profiles[owner]
    policy = resolve_profile_privacy_policy(profile)
    if not (policy.allow_personal_read and policy.allow_profile_export):
        raise PermissionError
    history = domain["ask_dj_history_manager"]
    memory = domain["memory_manager"]
    scope = "profile:" + owner
    query = query_service(hass, history)
    repository = ProfileDJSettingsRepository(domain["persistence_service"])

    async def revisions():
        return (await query._repository.async_owner_revision(owner, include_active=True),
                await async_history_grant_revision(hass, owner),
                await history.async_scope_revision(scope),
                await repository.async_export_defaults([owner], authorize=lambda: manager.household is household))

    before = await revisions()
    await memory.async_load()
    dna = deepcopy(memory.data["memories"].get(scope, {}))
    history_page = await history.async_history(scope)
    chat = []
    for message in history_page["messages"]:
        if await query.async_conversation_source_visible(owner, message):
            chat.append(message)
    parts = {
        "profile": _profile_to_storage(profile),
        "dj_settings": before[3].get(owner, {}),
        "music_dna": strip_artwork(_compact_store_data({"memories": {scope: dna}})["memories"][scope]),
        "chat": chat,
        "sessions": await _sessions(query, owner),
    }
    raw = await hass.async_add_executor_job(_serialize, parts)
    if (before != await revisions() or manager.household is not household
            or memory.data["memories"].get(scope, {}) != dna):
        raise ValueError("profile_changed")
    return raw


def read_upload(hass, upload_id):
    from homeassistant.components.file_upload import process_uploaded_file

    with process_uploaded_file(hass, upload_id) as path:
        with path.open("rb") as stream:
            return plan_archive(stream.read(MAX_BYTES + 1))
