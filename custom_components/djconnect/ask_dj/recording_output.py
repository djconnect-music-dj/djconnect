"""Resolve an inline output only into the existing inventory-owned choice."""
import re

from ..music_intent import parse_spoken_music_request


def resume_output_name(text):
    """A bare music command with a speaker, without a catalogue subject."""
    match = re.fullmatch(
        r"(?:start|zet|speel|hervat) (?:de )?muziek op (?:de speaker )?(.{1,128})",
        " ".join(text.split()).rstrip(" .!?"),
        re.I,
    )
    return match[1] if match else ""


async def resume_on_named_output(hass, runtime, name, *, command):
    from .dialogue import DialogueError, EffectGrant, current_turn
    from .read_copy import text
    from ..playback_request import failure
    from ..spotify_backend import SpotifyBackendError, SpotifyOutputError

    turn = current_turn.get()
    if turn is None or turn.participant_actor is not None:
        raise DialogueError("playback_effect_not_authorized", 403)
    language = turn.style["language"]
    devices = await current_inventory(hass, runtime)
    await turn.guard()
    matches = [device for device in devices if _available_device(device)
               and device["name"].casefold() == name.casefold()]
    if len(matches) != 1:
        return failure("output_unavailable", language)
    device = matches[0]
    output_id = device["id"]
    # One explicit resume may transfer only to the uniquely named live device.
    turn.effect_grants = (EffectGrant(frozenset({"output", "play"}), "named_output_resume", output_id=output_id),)
    try:
        result = await command(hass, runtime, "set_output", output_id, play=True)
    except SpotifyOutputError as exc:
        return failure(exc.code, language, uncertain=exc.uncertain)
    except SpotifyBackendError as exc:
        return failure("playback_failed", language, uncertain=exc.http_status is None or exc.http_status >= 500)
    await turn.guard()
    if result.get("success") is not True:
        return result
    playback = result.get("playback") or {}
    observed_output = (playback.get("device") or {}).get("id") or playback.get("device_id")
    confirmed = observed_output == output_id and playback.get("is_playing") is True
    answer = text("named_output_playing" if confirmed else "named_output_requested", name=device["name"])
    return {"success": True, "text": answer, "playback": playback, "images": [], "playback_actions": [],
            "action_outcome": {"state": "dispatched", "readback_confirmed": confirmed,
                               "selected_output_id": output_id, "retry_automatically": False},
            **({"playback_projection_receipt": result["playback_projection_receipt"]}
               if "playback_projection_receipt" in result else {})}


async def current_inventory(hass, runtime):
    """A source read, not a freshness label inferred from retained UI state."""
    from ..use_cases import run_music_command
    try:
        result = await run_music_command(hass, runtime, 'devices', {'inventory':'current_provider'})
    except Exception:  # An unavailable source cannot authorize suffix removal.
        return []
    if (not isinstance(result, dict) or result.get('success') is not True
            or result.get('inventory') != 'current_provider' or not isinstance(result.get('devices'), list)):
        return []
    return result['devices']


def _available_device(device):
    return (isinstance(device, dict) and type(device.get('id')) is str and bool(device['id'])
            and type(device.get('name')) is str and bool(device['name'])
            and not device.get('is_restricted') and not device.get('cached'))


def inventory_suffix(text, devices):
    """Matching produces data, never an output grant or transfer."""
    if not parse_spoken_music_request(text).get('album'):
        return None
    matches = []
    for device in devices:
        if not _available_device(device):
            continue
        match = re.fullmatch(r'(.+?)\s+(?:op|on|auf|sur|en)\s+'
                             + re.escape(device['name']) + r'[.!?]*', text.strip(), re.I)
        if match and parse_spoken_music_request(match[1]).get('album'):
            matches.append((match[1], device))
    return matches[0] if len(matches) == 1 else None


async def prepare(hass, runtime, text, payload, classification, *, inventory, offer, turn):
    album = parse_spoken_music_request(text).get('album') or ''
    if turn is None or not re.search(r'\s(?:op|on|auf|sur|en)\s', album, re.I):
        return text, None
    devices = await inventory(hass, runtime)
    await turn.guard()
    matched = inventory_suffix(text, devices)
    if matched is None:
        return text, None
    cleaned, device = matched
    # Only an existing owner-selected exact output permits immediate reuse.
    # No local string match can create an EffectGrant or choose an output.
    if turn.play_output_id == device['id']:
        return cleaned, None
    return text, await offer(hass, runtime, cleaned, payload or {}, classification,
                            devices=[device])
