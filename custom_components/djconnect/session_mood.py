"""Narrow versioned ordinary-pairing transport for active owner Session mood."""

from __future__ import annotations

import re
from typing import Any

from .const import API_SESSION_MOOD, CLIENT_TYPES, DOMAIN
from .session_opening import PERSONA_NAMES, PERSONAS

VERSION = 1
MOODS = ("chill", "groove", "energy", "party")
SPOKEN_SESSION_ACTIONS = {f"set_session_{axis}": axis for axis in ("mood", "presence", "persona")}
_PERSONA_LABELS = {
    "en": PERSONA_NAMES,
    "nl": ("Thuis-dj", "Radio-dj", "Club-dj", "Festival-dj"),
    "de": ("DJ zu Hause", "Radio-DJ", "Club-DJ", "Festival-DJ"),
    "fr": ("DJ à la maison", "DJ radio", "DJ de club", "DJ de festival"),
    "es": ("DJ en casa", "DJ de radio", "DJ de club", "DJ de festival"),
}


def spoken_setting(text):
    from .session_opening import COPY, PRESENCES

    words = " ".join(text.casefold().split()).rstrip(" .!?")
    match = re.fullmatch(
        r"(?:zet (?:de |sessie)?(?:stemming|mood) op|set (?:the )?(?:session )?mood to"
        r"|stell(?:e)? (?:die )?stimmung auf|mets l[’']ambiance (?:sur|à)"
        r"|pon (?:el )?(?:ánimo|ambiente) en) (" + "|".join(MOODS) + ")",
        words,
    )
    if match:
        return "mood", match[1]
    match = re.fullmatch(
        r"(?:zet (?:de )?(?:dj[- ]?)?aanwezigheid op|set (?:the )?dj presence to"
        r"|stell(?:e)? (?:die )?dj[- ]präsenz auf|mets la présence (?:du )?dj (?:sur|à)"
        r"|pon la presencia (?:del )?dj en) (.+)", words,
    )
    if match:
        for copy in COPY.values():
            for presence, label in zip(PRESENCES, copy[4], strict=True):
                if match[1] == label.casefold():
                    return "presence", presence
    match = re.fullmatch(
        r"(?:zet (?:het )?(?:dj[- ]?)?karakter op|set (?:the )?dj (?:character|persona) to"
        r"|stell(?:e)? (?:den )?dj[- ]charakter auf|mets le caractère du dj (?:sur|à)"
        r"|pon el carácter del dj en) (.+)", words,
    )
    if match:
        choice = match[1].replace("-", " ")
        for labels in _PERSONA_LABELS.values():
            for persona, label in zip(PERSONAS, labels, strict=True):
                if choice == label.casefold().replace("-", " "):
                    return "persona", persona
    return None


def _spoken_setting_reply(language, axis, value, *, error=None):
    index = ("en", "nl", "de", "fr", "es").index(language)
    if error == "active_session_not_found":
        text = ("There is no active DJ session.", "Er is geen actieve DJ-sessie.",
                "Es gibt keine aktive DJ-Session.", "Il n’y a pas de session DJ active.",
                "No hay ninguna sesión DJ activa.")[index]
    elif error:
        text = ("The session setting changed. Please try again.", "De sessie-instelling is gewijzigd. Probeer het opnieuw.",
                "Die Session-Einstellung hat sich geändert. Versuche es erneut.", "Le réglage de la session a changé. Réessaie.",
                "El ajuste de la sesión ha cambiado. Inténtalo otra vez.")[index]
    elif axis == "presence":
        from .session_opening import COPY, PRESENCES

        label = COPY[language][4][PRESENCES.index(value)]
        text = ("DJ presence for this session is now {label}.", "De DJ-aanwezigheid van deze sessie staat nu op {label}.",
                "Die DJ-Präsenz dieser Session ist jetzt {label}.", "La présence du DJ pour cette session est maintenant {label}.",
                "La presencia del DJ en esta sesión ahora es {label}.")[index].format(label=label)
    elif axis == "persona":
        label = _PERSONA_LABELS[language][PERSONAS.index(value)]
        text = ("The DJ character for this session is now {label}.", "Het DJ-karakter van deze sessie staat nu op {label}.",
                "Der DJ-Charakter dieser Session ist jetzt {label}.", "Le caractère du DJ pour cette session est maintenant {label}.",
                "El carácter del DJ en esta sesión ahora es {label}.")[index].format(label=label)
    else:
        text = ("The mood for this session is now {mood}.", "De stemming van deze sessie staat nu op {mood}.",
                "Die Stimmung dieser Session ist jetzt {mood}.", "L’ambiance de cette session est maintenant {mood}.",
                "El ambiente de esta sesión ahora es {mood}.")[index].format(mood=value.title())
    return {"success": error is None, "text": text, "action": f"set_session_{axis}", "error": error}


async def apply_spoken_setting(manager, active, turn, axis, value, *, authorize):
    from .persistence.dj_settings import SettingsCommitError
    from .session_runtime import MoodRevisionConflictError, PersonaRevisionConflictError, PresenceRevisionConflictError

    language = turn.style["language"]
    if active is None:
        return _spoken_setting_reply(language, axis, value, error="active_session_not_found"), None
    turn.require_effect(f"set_session_{axis}")
    await turn.before_effect()
    update = {"mood": manager.async_update_mood, "presence": manager.async_update_presence,
              "persona": manager.async_update_persona}[axis]
    field = "dj_persona" if axis == "persona" else f"selected_{axis}"
    try:
        confirmed = await update(
            owner_profile_id=active.owner_profile_id, session_id=active.session_id,
            **{field: value}, expected_revision=getattr(active, f"{axis}_revision"), authorize=authorize,
        )
    except (MoodRevisionConflictError, PersonaRevisionConflictError, PresenceRevisionConflictError, SettingsCommitError):
        return _spoken_setting_reply(language, axis, value, error=f"{axis}_revision_conflict"), None
    if confirmed is None:
        return _spoken_setting_reply(language, axis, value, error="active_session_not_found"), None
    return _spoken_setting_reply(language, axis, getattr(confirmed, field)), confirmed


def capability() -> dict[str, Any]:
    """Describe the existing symbolic Session choices; never grant authority."""
    return {
        "available": True,
        "version": VERSION,
        "path": API_SESSION_MOOD,
        "method": "POST",
        "authentication": "paired_device_bearer",
        "moods": list(MOODS),
        "ordering": "expected_mood_revision",
        "scope": "active_device_bound_owner_session",
        "write_scopes": ["session_only"],
    }


async def async_handle_mood(hass, data, *, headers=None):
    return await async_handle_owner_setting(hass, data, headers=headers, setting="mood")


async def async_handle_owner_setting(hass, data, *, headers=None, setting):
    """Validate and commit through the existing owner resolver and Runtime lock."""
    from .api_handlers import _async_owner_broadcast_session_context
    from .profile_context import profile_storage
    from .request_auth import (
        authorize_runtime_device_request,
        request_token,
        resolve_runtime,
        runtime_matches_device,
    )
    from .session_runtime import DJPersona, MoodRevisionConflictError, PresenceRevisionConflictError, PersonaRevisionConflictError
    from .presence_policy import POLICIES, canonical_presence
    from .persistence.dj_settings import SettingsCommitError

    assert setting in {"mood", "presence", "persona"}
    selected_key = f"selected_{setting}"
    revision_key = f"{setting}_revision"
    expected_key = f"expected_{setting}_revision"
    values = {"mood": MOODS, "presence": POLICIES, "persona": tuple(p.value for p in DJPersona)}[setting]
    conflict_type = {"mood": MoodRevisionConflictError, "presence": PresenceRevisionConflictError, "persona": PersonaRevisionConflictError}[setting]
    selected_attribute = "dj_persona" if setting == "persona" else selected_key

    def error(code, status, **extra):
        return {"success": False, "error": code, **extra}, status

    fields = {
        "contract_version",
        "client_type",
        "device_id",
        "session_id",
        selected_key,
        expected_key,
    }
    session_only = (
        setting == "mood"
        and isinstance(data, dict)
        and data.get("write_scope") == "session_only"
    )
    if session_only:
        fields.add("write_scope")
    if not isinstance(data, dict) or set(data) != fields:
        return error("invalid_request", 400)
    if type(data["contract_version"]) is not int or data["contract_version"] != VERSION:
        return error("unsupported_contract_version", 400)
    if setting == "presence":
        try:
            data = {**data, selected_key: canonical_presence(data[selected_key])}
        except ValueError:
            return error("invalid_selected_presence", 400)
    if type(data[selected_key]) is not str or data[selected_key] not in values:
        return error(f"invalid_selected_{setting}", 400)
    revision = data[expected_key]
    if type(revision) is not int or revision < 0:
        return error(f"invalid_{setting}_revision", 400)
    if (
        type(data["client_type"]) is not str
        or data["client_type"] not in CLIENT_TYPES
        or (setting in {"presence", "persona"} and data["client_type"] == "windows")
        or any(type(data[key]) is not str or not data[key] for key in ("device_id", "session_id"))
    ):
        return error("invalid_request", 400)
    headers = headers or {}
    if not str(headers.get("Authorization", "")).startswith("Bearer "):
        return error("unauthorized", 401)
    runtime = resolve_runtime(hass, data["device_id"], headers)
    if runtime is None:
        return error("unauthorized", 401)
    entry = getattr(runtime, "entry", None)
    entry_id = str(getattr(entry, "entry_id", ""))
    generation = getattr(runtime, "_receiver_end_generation", 0)

    def pairing_is_current():
        domain = hass.data.get(DOMAIN, {})
        if (
            entry is None
            or domain.get(entry_id) is not runtime
            or hass.config_entries.async_get_entry(entry_id) is not entry
            or entry.disabled_by is not None
            or getattr(getattr(entry, "state", None), "value", None) != "loaded"
        ):
            return False
        conf = {**entry.data, **entry.options}
        known = (
            getattr(runtime, "device_status", {}).get("device_id")
            or getattr(runtime, "pairing_device_id", "")
            or conf.get("device_id")
        )
        if (
            conf.get("device_token") != request_token(headers)
            or conf.get("device_id") != data["device_id"]
            or known != data["device_id"]
            or conf.get("client_type") != data["client_type"]
            or headers.get("X-DJConnect-Device-ID", data["device_id"]) != data["device_id"]
            or getattr(runtime, "_receiver_end_generation", 0) != generation
        ):
            return False
        return runtime_matches_device(
            runtime, data["device_id"]
        ) and authorize_runtime_device_request(
            runtime, headers, data["device_id"], data["client_type"]
        )

    # Reject before the generic authorizer can learn a pending setup-code identity.
    if not pairing_is_current():
        return error("unauthorized", 401)
    result, status, manager, profile_id = await _async_owner_broadcast_session_context(
        hass, data, headers=headers, source=f"active_session_{setting}"
    )
    if manager is None:
        return result, status
    active_settings = manager.current_active(profile_id)
    if not session_only and active_settings is not None and active_settings.settings_contract_version == 2:
        return error('settings_contract_upgrade_required', 426,
                     settings_contract_version=2, settings_path='/api/djconnect/v1/profile/settings')

    def owner_is_current():
        """Synchronous final authority fence after lock acquisition, before commit."""
        if (
            not pairing_is_current()
            or hass.data.get(DOMAIN, {}).get("session_runtime_manager") is not manager
            or manager.receiver_entry_generation(entry_id) != generation
        ):
            return False
        try:
            profile = profile_storage(hass).resolver().resolve_bound_device(data["device_id"])
            return profile.profile_id == profile_id and profile.state.value == "active"
        except Exception:
            return False

    try:
        update = {"mood": manager.async_update_mood, "presence": manager.async_update_presence,
                  "persona": manager.async_update_persona}[setting]
        active = await update(
            owner_profile_id=profile_id,
            session_id=data["session_id"],
            **{selected_attribute: DJPersona(data[selected_key]) if setting == "persona" else data[selected_key]},
            expected_revision=revision,
            authorize=owner_is_current,
            legacy_user_choice=not session_only,
        )
    except SettingsCommitError:
        if session_only:
            return error("session_settings_conflict", 409)
        return error('settings_contract_upgrade_required', 426,
                     settings_contract_version=2, settings_path='/api/djconnect/v1/profile/settings')
    except PermissionError:
        return error("unauthorized", 401)
    except conflict_type as exc:
        return error(
            f"{setting}_revision_conflict",
            409,
            current={
                "session_id": exc.active.session_id,
                selected_key: getattr(exc.active, selected_attribute),
                revision_key: getattr(exc.active, revision_key),
            },
        )
    if active is None:
        return error("active_session_not_found", 404)
    accepted_revision = getattr(active, revision_key)
    def delivery_guard():
        current = manager.current_active(profile_id)
        if (not owner_is_current() or current is None or current.session_id != active.session_id
                or getattr(current, revision_key) != accepted_revision):
            raise PermissionError("setting_result_withdrawn")
    from .transport_delivery import register_delivery_admission
    register_delivery_admission(delivery_guard)
    return {
        "success": True,
        "contract_version": VERSION,
        "session_id": active.session_id,
        selected_key: getattr(active, selected_attribute),
        revision_key: getattr(active, revision_key),
        "changed": getattr(active, revision_key) != revision,
        **({"write_scope": "session_only"} if session_only else {}),
    }, 200
