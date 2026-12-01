"""The exact configured HA TTS provider; no provider fallback or inferred gender."""
from __future__ import annotations

import ipaddress
import io
import wave
import hashlib
import json


class ProcessorUnavailable(ValueError):
    pass


def _local_service_address(service):
    try:
        address = ipaddress.ip_address(service.host) if service else None
    except (ValueError, AttributeError):
        return None, False
    return address, True


def _qualified_piper_program(address, programs):
    if (not address or not (address.is_private or address.is_loopback) or address.is_unspecified
        or address.is_multicast or len(programs) != 1 or programs[0].name.lower() != "piper"):
        return None
    return programs[0]


def _installed_piper_voice(program, voice_id, language):
    voice = next((v for v in program.voices
                  if v.installed and v.name == voice_id and language in v.languages), None)
    return voice


def _local_processing(entity, language, voice_id):
    """Additional locality proof only for sources requiring local processing.

    This is not the provider compatibility gate. Unknown providers remain usable
    for independently cloud-qualified text, but are never assumed local.
    """
    try:
        from homeassistant.components.wyoming.tts import WyomingTtsProvider
    except ImportError:
        return None
    service = entity.service if type(entity) is WyomingTtsProvider else None
    address, parsed = _local_service_address(service)
    if not parsed:
        return None
    info = getattr(getattr(entity, "coordinator", None), "data", None)
    programs = [p for p in info.tts if p.installed] if service and info else []
    program = _qualified_piper_program(address, programs)
    if program is None:
        return None
    voice = _installed_piper_voice(program, voice_id, language)
    if voice is None:
        return None
    return {"provider_version": program.version, "voice_version": voice.version}


def _selected_pipeline(hass, conf):
    """Use HA's supported selector, including its real preferred/default rule."""
    try:
        from homeassistant.components.assist_pipeline.pipeline import async_get_pipeline
        return async_get_pipeline(hass, str(conf.get("assist_pipeline_id") or "").strip() or None)
    except Exception:
        raise ProcessorUnavailable("processor_not_qualified") from None


def preference_context():
    """Client-local Session preference; never shared pipeline/Profile settings."""
    return {"scope": "owner_session_device", "storage_owner": "client",
            "key_fields": ["ha_installation", "profile_id", "session_id", "device_id"],
            "runtime_mutable": True, "session_end": "discard"}


def _voice_identity(voice, seen):
    identifier = getattr(voice, "voice_id", None)
    name = getattr(voice, "name", None)
    if (not isinstance(identifier, str) or not 0 < len(identifier) <= 128
            or identifier != identifier.strip() or not identifier.isprintable()
            or identifier in seen or not isinstance(name, str) or not name.strip()
            or not name.isprintable()):
        return None
    return identifier, name


def voice_inventory(entity, language, *, configured_voice=None):
    """Only supported HA Voice metadata; bounded, no inferred gender."""
    from itertools import islice
    callback = getattr(entity, "async_get_supported_voices", None)
    voices = callback(language) if callable(callback) else []
    cloud_genders = _cloud_voice_genders(entity, language)
    result = []
    seen = set()
    for voice in islice(voices or [], 512):
        identity = _voice_identity(voice, seen)
        if identity is None:
            continue
        identifier, name = identity
        seen.add(identifier)
        explicit = getattr(voice, "gender", None)
        explicit = getattr(explicit, "value", explicit)
        gender = explicit if explicit in ("female", "male") else None
        if cloud_genders is not None:
            # Only exact provider metadata; never derive gender from a name.
            mapped = cloud_genders.get(identifier)
            gender = mapped if gender is None or gender == mapped else None
        result.append({"voice_id": identifier, "name": name[:120], "gender": gender})
    # Some Cloud languages contain more than64 voices. Keep qualified gender
    # targets and the configured voice visible without making caller IDs a way
    # to bypass the advertised selection bound. Even iteration stays bounded.
    priority = {configured_voice, *(cloud_genders or {})}
    result.sort(key=lambda v: v["voice_id"] not in priority)
    return result[:64]


def _cloud_gender_metadata(key, identifier, language):
    """Accept only the installed provider's typed locale/gender map entries."""
    if not isinstance(key, tuple) or len(key) != 2:
        return None
    locale, gender = key
    value = getattr(gender, "value", gender)
    if locale == language and value in ("female", "male") and isinstance(identifier, str):
        return identifier, value
    return None


def _cloud_voice_genders(entity, language):
    """Installed Cloud metadata, intersected by the caller with live inventory.

    None means another provider or unavailable metadata. Do not copy catalogues
    or invoke the deprecated Cloud gender request option (which creates Repairs).
    """
    if type(entity).__module__ != "homeassistant.components.cloud.tts":
        return None
    try:
        from homeassistant.components.cloud.tts import CloudTTSEntity, CloudProvider
        from hass_nabucasa.voice import MAP_VOICE
    except ImportError:
        return None
    if type(entity) not in (CloudTTSEntity, CloudProvider) or not isinstance(MAP_VOICE, dict):
        return None
    result = {}
    for key, identifier in MAP_VOICE.items():
        metadata = _cloud_gender_metadata(key, identifier, language)
        if metadata is not None:
            result[metadata[0]] = metadata[1]
    return result


def _gender_targets(inventory, configured_voice):
    """Stable, advertised targets; prefer the already configured matching voice."""
    targets = {}
    for gender in ("female", "male"):
        identifiers = sorted(v["voice_id"] for v in inventory if v["gender"] == gender)
        if identifiers:
            targets[gender] = configured_voice if configured_voice in identifiers else identifiers[0]
    return targets


def _pipeline_speech_binding(pipeline, conf):
    from .tts import _first_attr

    selected_id = str(conf.get("assist_pipeline_id") or "").strip()
    pipeline_id = str(_first_attr(pipeline, "id") or "")
    if selected_id and selected_id != pipeline_id:
        # The legacy helper returns alternatives too. Session speech must not
        # silently use them when an explicitly selected pipeline is missing.
        raise ProcessorUnavailable("processor_not_qualified")
    engine_id = str(_first_attr(pipeline, "tts_engine", "tts_engine_id") or "")
    language = str(_first_attr(pipeline, "tts_language", "language") or "")
    voice_id = str(_first_attr(pipeline, "tts_voice", "voice") or "")
    return pipeline_id, engine_id, language, voice_id


def _qualified_tts_entity(tts, hass, engine_id, language, locale):
    try:
        entity = tts.get_engine_instance(hass, engine_id) if engine_id else None
    except (KeyError, ValueError, AttributeError):
        raise ProcessorUnavailable("processor_not_qualified") from None
    if (entity is None or not callable(getattr(entity, "async_get_tts_audio", None))):
        raise ProcessorUnavailable("processor_not_qualified")
    if not getattr(entity, "available", True):
        raise ProcessorUnavailable("tts_provider_unavailable")
    if (language.replace("_", "-").split("-", 1)[0] != locale
            or language not in entity.supported_languages):
        raise ProcessorUnavailable("no_matching_locale")
    return entity


def _inventory_voice(voices, voice_id):
    return next((voice for voice in voices if voice["voice_id"] == voice_id), None)


def _preferred_voice(voices, voice_id, preference, selected_voice):
    if preference != "default":
        targets = _gender_targets(voices, voice_id)
        if preference not in targets:
            raise ProcessorUnavailable("voice_gender_unavailable")
        if selected_voice is not None:
            if not any(v["voice_id"] == selected_voice and v["gender"] == preference for v in voices):
                raise ProcessorUnavailable("no_matching_voice")
        else:
            voice_id = targets[preference]
    return voice_id


def _qualified_voice_selection(voices, voice_id, preference, selected_voice, explicit_voice):
    if selected_voice is not None:
        if _inventory_voice(voices, selected_voice) is None:
            raise ProcessorUnavailable("no_matching_voice")
        voice_id = selected_voice
    voice_id = _preferred_voice(voices, voice_id, preference, selected_voice)
    actual = _inventory_voice(voices, voice_id)
    if voice_id and actual is None and (explicit_voice or voices):
        raise ProcessorUnavailable("no_matching_voice")
    if voices and not voice_id:
        # An inventory is not permission to pick its first voice.
        raise ProcessorUnavailable("no_matching_voice")
    return voice_id, actual


def _provider_configuration_revision(entity, defaults, configured_voice, voices):
    # Opaque equality evidence: never expose entry data, prompts or secrets.
    entry = getattr(entity, "entry", None)
    subentry = getattr(entity, "subentry", None)
    platform = getattr(entity, "platform", None)
    platform_entry = getattr(platform, "config_entry", None)
    revision = hashlib.sha256(json.dumps({
        "entry_modified": str(getattr(entry or platform_entry, "modified_at", "")),
        "subentry": getattr(subentry, "data", {}), "defaults": dict(defaults),
        "pipeline_voice": configured_voice,
        "voice_inventory": voices,
    }, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return revision, platform


def _configured_voice_descriptor(entity, *, engine_id, pipeline_id, language, voice_id, actual,
                                 selected_voice, preference, explicit_voice, revision, platform, local):
    return entity, {"processor": "ha_configured", "engine": engine_id,
                    "pipeline_id": pipeline_id,
                    "provider": str(getattr(platform, "platform_name", "") or engine_id.split(".")[0]),
                    "voice_id": voice_id or None,
                    "voice_name": actual["name"] if actual else None,
                    "voice_selection": "session_device_preference" if selected_voice is not None or preference != "default" else ("configured" if explicit_voice else "provider_default"),
                    "locale": language, "gender": actual["gender"] if actual else None,
                    "processing_scope": "qualified_local" if local else "configured_provider",
                    "configuration_revision": revision, **(local or {})}


def configured_processor(hass, conf, locale, preference, *, selected_voice=None):
    """Resolve only the selected HA provider, language and voice, without I/O."""
    try:
        from homeassistant.components import tts
    except ImportError:
        raise ProcessorUnavailable("processor_not_qualified") from None

    pipeline = _selected_pipeline(hass, conf)
    pipeline_id, engine_id, language, voice_id = _pipeline_speech_binding(pipeline, conf)
    configured_voice, explicit_voice = voice_id, bool(voice_id)
    entity = _qualified_tts_entity(tts, hass, engine_id, language, locale)
    defaults = entity.default_options or {}
    if not voice_id:
        voice_id = str(defaults.get("voice") or "")
    voices = voice_inventory(entity, language, configured_voice=voice_id)
    voice_id, actual = _qualified_voice_selection(voices, voice_id, preference, selected_voice, explicit_voice)
    local = _local_processing(entity, language, voice_id)
    revision, platform = _provider_configuration_revision(entity, defaults, configured_voice, voices)
    return _configured_voice_descriptor(
        entity, engine_id=engine_id, pipeline_id=pipeline_id, language=language,
        voice_id=voice_id, actual=actual, selected_voice=selected_voice,
        preference=preference, explicit_voice=explicit_voice, revision=revision,
        platform=platform, local=local)


MOOD_DELIVERY = {
    "chill": "Use a relaxed, gentle, unhurried delivery, soft emphasis and comfortable pauses. Stay warmly engaged, not sleepy or whispered.",
    "groove": "Use a warm, easy conversational rhythm, lightly buoyant phrasing and natural melodic emphasis.",
    "energy": "Use lively, confident delivery with crisp articulation, animated pitch contours and forward momentum. Do not shout.",
    "party": "Sound celebratory, playful and excited: animated pitch contours, bright emphatic accents and buoyant rhythmic phrasing. Keep clear natural speech; do not shout.",
}


def _prosody_provider_qualified(entity):
    available = False
    try:
        from homeassistant.components.openai_conversation.tts import OpenAITTSEntity
        available = (type(entity) is OpenAITTSEntity
                     and entity.subentry.data.get("chat_model") == "gpt-4o-mini-tts"
                     and isinstance(entity.subentry.data.get("prompt", ""), str)
                     and len(entity.subentry.data.get("prompt", "")) <= 4000)
    except (ImportError, AttributeError):
        pass
    return available


def mood_prosody(entity, mood=None):
    """Qualify actual HA per-request instructions; speed is not expression."""
    available = _prosody_provider_qualified(entity)
    return {"version": 1, "available": available,
            "moods": list(MOOD_DELIVERY) if available else [],
            "mood": mood if mood in MOOD_DELIVERY else None,
            "state": "applied" if available and mood in MOOD_DELIVERY else "unavailable",
            "reason": (None if available and mood in MOOD_DELIVERY else
                       "accepted_mood_unknown" if available else "provider_prosody_not_qualified")}


def _qualified_wav(body, TtsAudio):

    try:
        with wave.open(io.BytesIO(body), "rb") as audio:
            if (audio.getcomptype() != "NONE" or not 1 <= audio.getnchannels() <= 2
                or not 1 <= audio.getsampwidth() <= 4 or not 8000 <= audio.getframerate() <= 192000
                or not 0 < audio.getnframes() <= 2 * 1024 * 1024):
                raise ProcessorUnavailable("unsupported_audio_type")
            if len(audio.readframes(audio.getnframes())) != audio.getnframes() * audio.getnchannels() * audio.getsampwidth():
                raise ProcessorUnavailable("unsupported_audio_type")
    except (EOFError, wave.Error):
        raise ProcessorUnavailable("unsupported_audio_type") from None

    return TtsAudio(body, "wav", "audio/wav")


def _qualified_audio(mime, body, _audio_type, TtsAudio):

    if not isinstance(body, bytes) or not 0 < len(body) <= 2 * 1024 * 1024:
        raise ProcessorUnavailable("unsupported_audio_extent")
    kind = _audio_type(mime, body)
    if kind == "mp3" and _valid_mp3(body):
        return TtsAudio(body, "mp3", "audio/mpeg")
    if kind != "wav" or not body.startswith(b"RIFF") or body[8:12] != b"WAVE":
        raise ProcessorUnavailable("unsupported_audio_type")
    return _qualified_wav(body, TtsAudio)


async def synthesize(entity, voice, text):
    """Call the exact already configured HA entity once, with the admitted text."""
    from .tts import _audio_type, TtsAudio

    options = dict(entity.default_options or {})
    expression = voice.get("mood_prosody") or {}
    qualified = mood_prosody(entity, expression.get("mood"))
    if qualified["state"] == "applied":
        original = entity.subentry.data.get("prompt", "")
        options["prompt"] = original + "\n\nDJConnect vocal delivery: " + MOOD_DELIVERY[qualified["mood"]] + (
            " Speak the supplied text verbatim in its original language. These instructions concern vocal intonation only."
            " Do not add or remove words, laughter, sound effects or facts. Preserve the selected voice."
        )
    if voice["voice_id"]:
        options["voice"] = voice["voice_id"]
        if _cloud_voice_genders(entity, voice["locale"]) is not None:
            options.pop("gender", None)
    from .ai_costs import current_cost_scope, record_cost

    scope = current_cost_scope()
    try:
        mime, body = await entity.async_get_tts_audio(text, voice["locale"], options)
    finally:
        if scope is not None:
            # HA's speech entity returns the audio bytes without billable audio/text usage.
            await record_cost(getattr(entity, "hass", None), (scope[0], "tts"), None)
    return _qualified_audio(mime, body, _audio_type, TtsAudio)


def _mp3_frame_offset(body):
    """Skip only a structurally bounded original ID3 header/footer."""
    offset = 0
    if body.startswith(b"ID3"):
        if len(body) < 10 or any(b & 0x80 for b in body[6:10]):
            return None
        offset = 10 + sum(b << shift for b, shift in zip(body[6:10], (21, 14, 7, 0)))
        if body[5] & 0x10:
            offset += 10  # ID3v2.4 footer.
    return offset


def _mp3_frame_size(header):
    """Return a complete Layer-III frame size only for qualified header fields."""
    a, b, c, _ = header
    version, layer = (b >> 3) & 3, (b >> 1) & 3
    bitrate, rate = c >> 4, (c >> 2) & 3
    if (a != 0xFF or b & 0xE0 != 0xE0 or version == 1 or layer != 1
            or bitrate in (0, 15) or rate == 3):
        return None
    rates = (44100, 48000, 32000)
    sample_rate = rates[rate] // {3: 1, 2: 2}.get(version, 4)
    bitrates = ((0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
                if version == 3 else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))
    size = (144 if version == 3 else 72) * bitrates[bitrate] * 1000 // sample_rate + ((c >> 1) & 1)
    return size


def _valid_mp3(body):
    """Require two complete contiguous Layer-III frames, not an ID3/MIME claim."""
    offset = _mp3_frame_offset(body)
    if offset is None:
        return False
    for _ in range(2):
        if len(body) < offset + 4:
            return False
        size = _mp3_frame_size(body[offset:offset+4])
        if size is None:
            return False
        offset += size
        if offset > len(body):
            return False
    return True


def voice_options(hass, conf):
    """Read current provider support; no synthesis, lookup, inferred gender or writes."""
    from .tts import _first_attr
    options = {"schema_version": 1, "authority": "configured_ha_assist_pipeline_provider",
               "preference_scope": "device_local", "default_preference": "default",
               "default_available": False, "supported_preferences": ["default"],
               "gender_selection": {"available": False, "values": [],
                                    "reason": "provider_gender_metadata_unavailable"},
               "provider_voice": None, "cache_policy": "private,no-store",
               "preference_context": preference_context(), "voices": [],
               "voice_selection": {"available": False, "maximum_voices": 64}}
    try:
        pipeline = _selected_pipeline(hass, conf)
        locale = str(_first_attr(pipeline, "tts_language", "language") or "").replace("_", "-").split("-", 1)[0]
        entity, voice = configured_processor(hass, conf, locale, "default")
        inventory = voice_inventory(entity, voice["locale"], configured_voice=voice["voice_id"])
    except ProcessorUnavailable as exc:
        options["state"] = "unavailable"
        options["reason"] = str(exc)
    except Exception:
        options["state"] = "unavailable"
        options["reason"] = "processor_not_qualified"
    else:
        options.update(state="available", reason=None, default_available=True, provider_voice=voice,
                       voices=inventory, voice_selection={"available": bool(inventory), "maximum_voices": 64})
        options["mood_prosody"] = mood_prosody(entity)
        targets = _gender_targets(inventory, voice["voice_id"])
        if targets:
            options["gender_selection"] = {"available": True, "values": list(targets),
                "voice_ids": targets, "reason": None}
            options["supported_preferences"] += list(targets)
    import hashlib
    import json
    options["revision"] = hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()[:24]
    return options
