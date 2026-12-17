"""Publish an imported profile last, under a fresh local identity."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
import json
from uuid import uuid4

from .ask_dj_history import MAX_MESSAGES_PER_USER, _compact_store_data as compact_chat
from .domain.profile.dj_settings import DJSettings, SETTINGS_VERSION
from .domain.storage import _duplicate_profile_name, _new_id, _profile_from_storage
from .music_dna import _compact_store_data as compact_dna
from .profile_privacy import resolve_profile_privacy_policy


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("invalid_timestamp")
    return stamp.isoformat()


def _restore_sessions(tx, owner, sessions):
    for session in sessions:
        sid = "session-" + uuid4().hex
        created = _timestamp(session["created_at"])
        started = _timestamp(session["started_at"]) if session.get("started_at") else ""
        ended = _timestamp(session["ended_at"]) if session.get("ended_at") else ""
        interrupted = _timestamp(session["interrupted_at"]) if session.get("interrupted_at") else ""
        # A saved active snapshot is historical. It must never start playback.
        if not ended and not interrupted:
            interrupted = started or created
        tx.execute(
            "INSERT INTO djconnect_persistent_sessions "
            "(session_id,owner_profile_id,lifecycle_status,created_at,started_at,ended_at,"
            "interrupted_at,updated_at,history_revision) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, owner, "ENDED" if ended else "INTERRUPTED", created, started, ended,
             interrupted, ended or interrupted, len(session["entries"])),
        )
        for order, entry in enumerate(session["entries"], start=1):
            if not isinstance(entry, dict) or not isinstance(entry.get("text", ""), (str, type(None))):
                raise ValueError("invalid_entry")
            eid = uuid4().hex
            body = {key: entry[key] for key in ("text", "kind", "role", "playback", "moment_type")
                    if key in entry}
            tx.execute(
                "INSERT INTO djconnect_session_entries "
                "(entry_id,session_id,owner_profile_id,entry_order,kind,reference_id,body,"
                "occurred_at,retained_until) VALUES (?,?,?,?,?,?,?,?,?)",
                (eid, sid, owner, order, "imported_snapshot", eid, json.dumps(body),
                 _timestamp(entry["occurred_at"]), _timestamp(entry["retained_until"])),
            )


def _restore_sql(tx, owner, parts):
    defaults = parts["dj_settings"]
    if defaults:
        if defaults["contract_version"] != SETTINGS_VERSION:
            raise ValueError("unsupported_settings")
        settings = DJSettings.from_dict(defaults["values"])
        tx.execute(
            "INSERT INTO djconnect_profile_dj_settings "
            "(owner_profile_id,settings,revision,updated_at,contract_version) VALUES (?,?,?,?,?)",
            (owner, json.dumps(settings.as_dict()), 1, datetime.now(UTC).isoformat(), SETTINGS_VERSION),
        )
    _restore_sessions(tx, owner, parts["sessions"])


def _rollback_sql(tx, owner):
    tx.execute("DELETE FROM djconnect_persistent_sessions WHERE owner_profile_id=?", (owner,))
    tx.execute("DELETE FROM djconnect_profile_dj_settings WHERE owner_profile_id=?", (owner,))


def _chat_state(messages):
    if len(messages) > MAX_MESSAGES_PER_USER:
        raise ValueError("chat_limit")
    restored = []
    for item in messages:
        if item["role"] not in ("assistant", "user", "system") or not isinstance(item["text"], str):
            raise ValueError("invalid_message")
        message = {key: item[key] for key in ("role", "text", "message_kind", "origin", "intent")
                   if key in item}
        message.update(id=uuid4().hex, created_at=_timestamp(item["created_at"]), status="delivered",
                       images=[], links=[], sources=[], playback_actions=[], audio_url=None)
        # References are descriptive only. Replayed actions and local media grants stay absent.
        for field in ("links", "sources", "items"):
            rows = item.get(field, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("invalid_message_metadata")
            if rows:
                message[field] = [
                    {k: v for k, v in row.items()
                     if isinstance(v, str) and (k in {"label", "title", "name", "artist", "album", "source", "kind"}
                                                or (k == "url" and v.startswith("https://")))}
                    for row in rows
                ]
        restored.append(message)
    return {"messages": restored, "history_revision": len(restored), "clear_revision": 0}


@asynccontextmanager
async def staged_data(hass, owner, parts):
    """The profile and session locks are already held. Publish only after all stores acknowledge."""
    domain = hass.data["djconnect"]
    history = domain["ask_dj_history_manager"]
    dna = domain["memory_manager"]
    service = domain["persistence_service"]
    key = "profile:" + owner
    await history.async_load()
    await dna.async_load()
    chat = _chat_state(parts["chat"])
    memory = compact_dna({"memories": {key: parts["music_dna"]}})["memories"][key]
    if type(memory.get("enabled", False)) is not bool:
        raise ValueError("invalid_consent")
    async with history._write_lock, dna._save_lock:
        history._require_settled_erasure()
        if key in history._data["users"] or key in dna.data["memories"]:
            raise ValueError("scope_collision")
        try:
            await service.async_in_transaction(lambda tx: _restore_sql(tx, owner, parts))
            staged = deepcopy(history._data)
            staged["users"][key] = chat
            await history._store.async_save(compact_chat(staged))
            dna.data["memories"][key] = memory
            await dna._store.async_save(compact_dna(dna.data))
            yield
            history._publish_committed_data(staged)
        except BaseException:
            dna.data["memories"].pop(key, None)
            await service.async_in_transaction(lambda tx: _rollback_sql(tx, owner))
            await history._store.async_save(compact_chat(history._data))
            await dna._store.async_save(compact_dna(dna.data))
            raise


async def restore_profile(manager, parts, name, enable_dna):
    household = await manager.async_load()
    name = name.strip()
    if not name or len(name) > 100 or _duplicate_profile_name(household, name):
        raise ValueError("invalid_profile_name")
    owner = _new_id("profile")
    source = deepcopy(parts["profile"])
    if not source.get("profile_id") or not source.get("display_name"):
        raise ValueError("missing_profile")
    from .domain.profile.models import ProfilePrivacyMode, ProfileType
    ProfilePrivacyMode(source["privacy_mode"])
    ProfileType(source["profile_type"])
    if not isinstance(source["preferences"], dict):
        raise ValueError("invalid_preferences")
    for key in ("entitlements", "capabilities", "capability_policy", "references", "state"):
        source.pop(key, None)
    for key in ("default_backend_id", "default_music_account_id", "fallback_playback_zone_id"):
        source["preferences"].pop(key, None)
    if not parts["dj_settings"]:
        source.get("metadata", {}).pop("dj_settings_version", None)
    source.update(profile_id=owner, display_name=name)
    profile = _profile_from_storage(source)
    policy = resolve_profile_privacy_policy(profile)
    if not policy.allow_personal_read or not policy.allow_profile_export:
        raise PermissionError
    dna = parts["music_dna"]
    if type(dna.get("enabled", False)) is not bool:
        raise ValueError("invalid_consent")
    parts = {**parts, "music_dna": {**dna, "enabled": enable_dna is True and dna.get("enabled") is True}}
    candidate = replace(household, profiles={**household.profiles, owner: profile})
    # Do not let a closed Options dialog interrupt a cross-store write.
    save = asyncio.create_task(manager.async_save(candidate, archive_restore=(owner, parts)))
    while True:
        try:
            await asyncio.shield(save)
            break
        except asyncio.CancelledError:
            if save.cancelled():
                raise
    return owner
