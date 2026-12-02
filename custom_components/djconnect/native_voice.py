"""Native HA ingress authority; intelligence and dialogue remain in Ask DJ."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import re
from uuid import uuid4

from .const import CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS
from .session_conversation import SessionConversationError
from .domain.errors import ResolverError

current_admission: ContextVar[VoiceAdmission | None] = ContextVar("djconnect_native_voice", default=None)


@dataclass(frozen=True)
class VoiceAdmission:
    hass: object
    runtime: object
    device_id: str
    profile_id: str
    household: object
    registry_device: object
    options: str
    authority_revision: int
    bound_runtime: object = None

    def validate(self):
        """Recheck installation consent, actual endpoint and the loaded entry at every fence."""
        from homeassistant.helpers import device_registry as dr
        from .api_handlers import _ha_native_service_identity
        from .profile_context import profile_storage
        _ha_native_service_identity(self.hass, self.runtime)
        storage = profile_storage(self.hass)
        if (storage.household is not self.household
                or dr.async_get(self.hass).async_get(self.device_id) is not self.registry_device
                or _configuration_digest(self.runtime) != self.options):
            raise SessionConversationError("native_voice_authority_changed", 409)
        profile = storage.resolver().resolve_personal_voice_endpoint(self.device_id)
        if profile.profile_id != self.profile_id:
            raise SessionConversationError("native_voice_authority_changed", 409)
        return profile


def active_for(hass, runtime):
    value = current_admission.get()
    if isinstance(runtime, NativeRuntimeView):
        value = runtime.admission
    return value if value is not None and value.hass is hass and (value.runtime is runtime or value.bound_runtime is runtime) else None


class NativeRuntimeView:
    """Per-turn routing, never shared mutable personal context on the agent entry.

    The original loaded entry remains the transport owner. Existing provider
    entries retain credentials/caches; profile_backend resolves them from this
    admitted Profile, never from the synthetic agent's old default binding.
    """

    def __init__(self, admission):
        self.admission = admission

    @property
    def config(self):
        from .profile_backend import _PROVIDER_CONFIG_KEYS, PROFILE_BACKEND_ENTRY_ID, profile_backend_entry_id
        profile = self.admission.validate()
        conf = {key: value for key, value in self.admission.runtime.config.items()
                if key not in {*_PROVIDER_CONFIG_KEYS, PROFILE_BACKEND_ENTRY_ID, "music_account_id", "profile_id"}}
        conf.update(profile_id=profile.profile_id, music_backend=profile.preferences.default_backend_id,
                    music_account_id=profile.preferences.default_music_account_id)
        owner = profile_backend_entry_id(self.admission.hass, profile.profile_id)
        if owner:
            conf[PROFILE_BACKEND_ENTRY_ID] = owner
        return conf

    def __getattr__(self, name):
        if name.startswith("profile_context_"):
            raise AttributeError(name)
        return getattr(self.admission.runtime, name)


async def admit(hass, runtime, user_input):
    """Only an actual HA device and explicit personal endpoint mapping confer personal access."""
    from homeassistant.helpers import device_registry as dr
    from .api_handlers import _ha_native_service_identity
    from .profile_context import profile_storage
    _ha_native_service_identity(hass, runtime)
    device_id = getattr(user_input, "device_id", None)
    if not isinstance(device_id, str) or not device_id or len(device_id) > 128:
        raise SessionConversationError("native_voice_endpoint_required", 403)
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise SessionConversationError("native_voice_endpoint_required", 403)
    storage = profile_storage(hass)
    await storage.async_load()
    try:
        profile = storage.resolver().resolve_personal_voice_endpoint(device_id)
    except ResolverError as exc:
        raise SessionConversationError("native_voice_personal_access_required", 403) from exc
    # HA's public conversation API can carry a caller-supplied device_id. An
    # authenticated HA user must ALSO be mapped to this Profile; a device label
    # alone must not let a different user impersonate an admitted satellite.
    user_id = getattr(getattr(user_input, "context", None), "user_id", None)
    if user_id and storage.household.shared.ha_user_profile_ids.get(user_id) != profile.profile_id:
        raise SessionConversationError("native_voice_personal_access_required", 403)
    value = VoiceAdmission(hass, runtime, device_id, profile.profile_id, storage.household,
                           device, _configuration_digest(runtime), storage.authority_revision)
    object.__setattr__(value, "bound_runtime", NativeRuntimeView(value))
    value.validate()
    return value


def _configuration_digest(runtime):
    # Capture configuration identity without retaining a second plaintext secret copy.
    # Status and scope timestamps can be refreshed during a turn by other clients.
    config = {
        key: value for key, value in runtime.config.items()
        if key not in {CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS}
    }
    evidence = config.get("spotify_scope_evidence")
    if isinstance(evidence, dict):
        config["spotify_scope_evidence"] = {
            key: value for key, value in evidence.items() if key != "observed_at"
        }
    return hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()


def _spoken_album_choice(shown, text, clock):
    if not shown or shown["deadline"] <= clock():
        return None
    offered = shown.get("native_spoken_album_ids", ())
    spoken = text.casefold().strip(" .!")
    matches = [
        item["action_id"] for item in shown["items"]
        if item["action_id"] in offered and item["title"].casefold().strip(" .!") == spoken
    ]
    if len(matches) == 1:
        return {"operation": "play", "result_set_id": shown["result_set_id"], "action_id": matches[0]}
    return None


def _speak_album_offer(result, shown, user_input, clock):
    from .ask_dj import _play_something_from_artist_request

    if (
        not result.get("success") or not shown or shown["deadline"] <= clock()
        or (result.get("intent") or {}).get("intent") != "artist_item_list"
        or (result.get("result_set") or {}).get("result_set_id") != shown["result_set_id"]
        or not _play_something_from_artist_request(user_input.text, include_listening_request=True)
    ):
        return False
    albums = {}
    for action in shown["items"]:
        title = action.get("title")
        if action.get("kind") == "album" and isinstance(title, str) and 0 < len(title.strip()) <= 120:
            key = title.casefold().strip(" .!")
            if key:
                albums.setdefault(key, []).append((title.strip(), action["action_id"]))
    offered = [choices[0] for choices in albums.values() if len(choices) == 1][:3]
    if not offered:
        return False
    shown["native_spoken_album_ids"] = tuple(action_id for _, action_id in offered)
    titles = ". ".join(title.rstrip(".") for title, _ in offered)
    prompt = copy_for("choose_album_title", user_input.language)
    result["text"] = f"{titles}. {prompt}"
    return True


def _spoken_numbered_choice(shown, text, clock):
    from .ask_dj.dialogue import choice_index, explicit_activate

    if not shown or shown["deadline"] <= clock() or explicit_activate(text):
        return None
    offered = shown.get("native_spoken_numbered_options", ())
    if not offered:
        return None
    spoken = text.casefold().strip(" .!")
    keys = ("1 één een one eins un uno", "2 twee two zwei deux dos", "3 drie three drei trois tres")
    number = re.sub(r"^(?:optie|option|nummer|number|numéro|número|opción)\s+", "", spoken)
    index = next((i for i, words in enumerate(keys) if number in words.split()), None)
    if index is None:
        index = choice_index(text)
    if index is None:
        artist = re.sub(r"^(?:(?:die|that one|that)\s+)?(?:van|by)\s+", "", spoken)
        matches = [i for i, (_, names) in enumerate(offered) if artist in names]
        index = matches[0] if len(matches) == 1 else None
    if index is not None and index < len(offered):
        return {"operation": "play", "result_set_id": shown["result_set_id"], "action_id": offered[index][0]}
    return None


def _speak_numbered_offer(result, shown, language, clock, *, selected_by_voice=False):
    intent = (result.get("intent") or {}).get("intent")
    output_choice = (selected_by_voice and result.get("action") == "select_output"
                     and intent == "select_output_for_recommendation")
    clarification = intent == "clarification_needed"
    if (
        not result.get("success") or not shown or shown["deadline"] <= clock()
        or (intent != "track_title_choices" and not output_choice and not clarification)
        or (result.get("result_set") or {}).get("result_set_id") != shown["result_set_id"]
    ):
        return False
    kinds = {"output"} if output_choice else {"track"}
    if clarification:
        kinds = {"track", "album", "artist", "playlist"}
    options = []
    labels = []
    for action in shown["items"][:3]:
        title = str(action.get("title") or "").strip()
        artist = str(action.get("subtitle") or "").strip() if not output_choice else ""
        if (action.get("kind") not in kinds
                or not 0 < len(title) <= 120 or len(artist) > 120):
            continue
        if output_choice and action.get("command") != "ask_dj_play_recommendation_on_output":
            continue
        labels.append(f"{len(labels) + 1}. " + ", ".join(filter(None, (title, artist))) + ".")
        aliases = tuple(name.casefold().strip(" .!") for name in (title, artist) if name)
        options.append((action["action_id"], aliases))
    if not options:
        return False
    shown["native_spoken_numbered_options"] = tuple(options)
    prompt = ("choose_result_option" if clarification else
              "choose_speaker_option" if output_choice else "choose_track_option")
    result["text"] = " ".join(labels + [copy_for(prompt, language)])
    return True


def _spoken_playlist_inventory(result, language):
    if not result.get("success") or (result.get("intent") or {}).get("intent") != "spotify_user_playlists":
        return None
    from .ask_dj.read_copy import playlist_inventory_names
    names = playlist_inventory_names(result.get("playback_actions"))
    if names:
        return copy_for("playlist_inventory", language) + " " + ". ".join(names) + "."
    return None


def source_authority(hass, runtime, owner_profile_id, expected_source=None):
    """Qualify the actual native principal and existing provider owner, never fabricate pairing.

    This is personal Core read/source authority. It grants no independent shared
    display, guest, physical speech-delivery or provider redistribution rights.
    """
    from .profile_backend import profile_backend_runtime
    try:
        admission = runtime.admission
        profile = admission.validate()
        if admission.hass is not hass or profile.profile_id != owner_profile_id:
            return lambda: False
        household = admission.household
        prefs = profile.preferences
        account = household.music_accounts.get(prefs.default_music_account_id)
        backend = household.music_backends.get(prefs.default_backend_id)
        provider = profile_backend_runtime(hass, runtime, provider_only=True)
        entry = provider.entry
        original = _configuration_digest(provider)
        source = {"backend_id": prefs.default_backend_id,
                  "music_account_id": prefs.default_music_account_id,
                  "provider_account_id": getattr(account, "provider_account_id", ""),
                  "provider_entry_id": entry.entry_id}
        if expected_source and any(source.get(key) != value for key, value in expected_source.items()):
            return lambda: False
    except (AttributeError, KeyError, ValueError, ResolverError):
        return lambda: False

    def allowed():
        try:
            current = admission.validate()
            return bool(account is not None and backend is not None
                and current is profile and str(profile.state) == "active"
                and str(account.state) == "active" and str(backend.state) == "active"
                and owner_profile_id in account.linked_profile_ids
                and account.backend_id == backend.backend_id
                and profile_backend_runtime(hass, runtime, provider_only=True) is provider
                and hass.data.get("djconnect", {}).get(entry.entry_id) is provider
                and hass.config_entries.async_get_entry(entry.entry_id) is entry
                and entry.disabled_by is None
                and getattr(entry.state, "value", entry.state) == "loaded"
                and _configuration_digest(provider) == original)
        except (AttributeError, KeyError, ValueError, ResolverError):
            return False
    return allowed


def guard_model(hass, data):
    """A native ingress can never call another DJConnect ingress or an implicit default agent."""
    value = current_admission.get()
    if value is None or value.hass is not hass:
        return
    value.validate()
    require_native_backend(hass, data)


def require_native_backend(hass, data):
    """The same nonrecursive backend rule for personal and shared native input."""
    from homeassistant.components.conversation import async_get_agent
    identifier = data.get("agent_id")
    agent = async_get_agent(hass, identifier) if identifier else None
    from .conversation import DJConnectConversationAgent
    if agent is None or isinstance(agent, DJConnectConversationAgent):
        raise SessionConversationError("native_voice_backend_agent_required", 409)


def conversation_reference(user_input, entry_id, endpoint_id):
    """Stable first-delivery reference when HA has not returned a conversation ID.

    This derives an identifier only; endpoint/Profile admission remains separate.
    A retry of the same real HA Context must not manufacture a new conversation.
    """
    supplied = getattr(user_input, 'conversation_id', None)
    if supplied:
        if not isinstance(supplied, str) or not supplied.strip() or len(supplied) > 128:
            raise SessionConversationError('invalid_conversation_context', 400)
        return supplied
    origin = getattr(getattr(user_input, 'context', None), 'id', None)
    if isinstance(origin, str) and origin and len(origin) <= 128:
        return 'ha-' + hashlib.sha256(json.dumps([entry_id, endpoint_id, origin]).encode()).hexdigest()
    return uuid4().hex


def offer_public_followup(hass, runtime, turn, result):
    """Keep a grounded personal conversation open without adding a factual claim."""
    if (active_for(hass, runtime) is None or turn.effect_started or turn.fast_control
            or result.get("success") is not True or result.get("error")
            or result.get("knowledge_basis") != "fetched_public_music_research_v1"
            or (result.get("model_processing_basis") != "qualified_dialogue_v1"
                and result.get("research_answer_qualification") != "literal_group_identity_v1")
            or result.get("playback_actions") or result.get("confirmation_actions")):
        return False
    from .ask_dj.public_research import safe_subject

    subject = safe_subject(turn.public_research.get("resolved_public_subject"), qualified=True)
    answer = str(result.get("text") or "").strip()
    if not subject or not answer:
        return False
    if not answer.endswith("?"):
        prompt = copy_for("public_followup", turn.style["language"]).format(subject=subject)
        if len(answer) + len(prompt) + 1 > 4000:
            return False
        answer += " " + prompt
        result.update(text=answer, dj_text=answer, message=answer)
    return True


async def exchange(hass, runtime, user_input):
    """Translate HA transport once; the existing app boundary owns the complete turn."""
    if current_admission.get() is not None:
        raise SessionConversationError("native_voice_recursive_agent", 409)
    from .guest_conversation import current_guest, voice_exchange
    if current_guest.get() is not None:
        raise SessionConversationError("native_voice_recursive_agent", 409)
    shared = await voice_exchange(hass, runtime, user_input)
    if shared is not None:
        return shared
    value = await admit(hass, runtime, user_input)
    from .pipeline import _assist_context
    token = current_admission.set(value)
    try:
        guard_model(hass, _assist_context(hass, runtime.config))
        conversation_id = conversation_reference(user_input, runtime.entry.entry_id, value.device_id)
        if not isinstance(conversation_id, str) or len(conversation_id) > 128:
            raise SessionConversationError("invalid_conversation_context", 400)
        if not getattr(runtime, "native_voice_epoch", None):
            runtime.native_voice_epoch = uuid4().hex
        thread = "ha-" + hashlib.sha256(json.dumps([
            runtime.entry.entry_id, value.device_id, value.profile_id, conversation_id,
            runtime.native_voice_epoch, value.authority_revision,
        ]).encode()).hexdigest()
        context = {"thread_id": thread}
        from .session_runtime import session_runtime_manager
        active = session_runtime_manager(hass).current_active(value.profile_id)
        from .http import _history_manager
        history = _history_manager(hass, runtime)
        threads = history.dialogue.owners.get("profile:" + value.profile_id, {})
        for key, old in list(threads.items()):
            if (key.startswith("ha-") and old.native_voice_session_id
                    and (active is None or old.native_voice_session_id != active.session_id)
                    and not old.inflight):
                old.reset("native_voice_session_ended")
                del threads[key]
        if active is not None:
            context["session_id"] = active.session_id
        # HA's context id identifies this delivery attempt, never a DJ Session.
        request_context = getattr(user_input, "context", None)
        request_id = getattr(request_context, "id", None) or uuid4().hex
        identifier = "ha-turn-" + hashlib.sha256(json.dumps([
            runtime.entry.entry_id, value.device_id, value.profile_id,
            conversation_id, request_id, user_input.text,
        ]).encode()).hexdigest()
        payload = {"text": user_input.text, "language": user_input.language,
                   "client_message_id": identifier, "conversation_context": context,
                   "audio_response": "never", "speech_contract_version": 3}
        frame = threads.get(thread)
        numbered_choice = None
        if frame is not None:
            numbered_choice = _spoken_numbered_choice(frame.result_set, user_input.text, history.dialogue.clock)
            choice = numbered_choice or _spoken_album_choice(frame.result_set, user_input.text, history.dialogue.clock)
            if choice is not None:
                payload["choice_action"] = choice
        from .api_handlers import async_handle_ask_dj_message_payload
        result, status = await async_handle_ask_dj_message_payload(
            hass, payload, voice_input=True, _ha_service_runtime=runtime)
        value.validate()
        if status >= 400:
            raise SessionConversationError(str(result.get("error") or "native_voice_unavailable"), status)
        if speech := _spoken_playlist_inventory(result, user_input.language):
            result = {**result, "text": speech}
        frame = history.dialogue.owners.get("profile:" + value.profile_id, {}).get(thread)
        public_followup = (result.pop("_native_public_followup", False) is True and frame is not None
                           and frame.current_client_id == identifier and not result.get("deduplicated"))
        if frame is not None:
            frame.native_voice_session_id = context.get("session_id") or (
                result.get("session_lifecycle", {}).get("session", {}).get("session_id")
                if result.get("action") == "session_start" and result.get("success") else "")
        spoken_offer = frame is not None and (
            (frame.current_client_id == identifier and not result.get("deduplicated")
             and _speak_numbered_offer(result, frame.result_set, user_input.language, history.dialogue.clock,
                                       selected_by_voice=numbered_choice is not None))
            or _speak_album_offer(result, frame.result_set, user_input, history.dialogue.clock)
        )
        current_track_followup = False
        if (frame is not None and frame.current_client_id == identifier and frame.result_set
                and result.get("success") and not result.get("deduplicated")
                and (result.get("intent") or {}).get("intent") == "current_track_reference"
                and (result.get("result_set") or {}).get("result_set_id") == frame.result_set["result_set_id"]):
            tracks = [item["uri"] for item in frame.result_set["items"]
                      if item.get("kind") == "track" and item.get("uri", "").startswith("spotify:track:")]
            if len(tracks) == 1 and frame.result_set["deadline"] > history.dialogue.clock():
                frame.result_set["native_current_track"] = (identifier, tracks[0])
                current_track_followup = True
        # A requested continuation is not an assertion about hardware listening support.
        pending = public_followup or spoken_offer or current_track_followup or bool(frame and (frame.pending or (
            frame.result_set and frame.result_set.get("first_play_admission") is not None
            and frame.result_set["deadline"] > _history_manager(hass, runtime).dialogue.clock())))
        return result, conversation_id, pending
    finally:
        current_admission.reset(token)


COPY = {
    "public_followup": (
        "Wat wil je nog weten over {subject}?",
        "What else would you like to know about {subject}?",
        "Was möchtest du noch über {subject} wissen?",
        "Qu’aimerais-tu savoir d’autre sur {subject} ?",
        "¿Qué más quieres saber sobre {subject}?",
    ),
    "choose_track_option": (
        "Zeg het nummer van de versie die je wilt horen.",
        "Say the option number for the version you want to hear.",
        "Sag die Nummer der Version, die du hören möchtest.",
        "Dis le numéro de la version que tu veux écouter.",
        "Di el número de la versión que quieres escuchar.",
    ),
    "choose_result_option": (
        "Zeg het nummer van de optie die je wilt afspelen.",
        "Say the number of the option you want to play.",
        "Sag die Nummer der Option, die du abspielen möchtest.",
        "Dis le numéro de l’option que tu veux écouter.",
        "Di el número de la opción que quieres reproducir.",
    ),
    "choose_speaker_option": (
        "Zeg het nummer of de naam van de speaker waarop je wilt afspelen.",
        "Say the option number or name of the speaker you want to use.",
        "Sag die Nummer oder den Namen des Lautsprechers.",
        "Dis le numéro ou le nom de l’enceinte de ton choix.",
        "Di el número o el nombre del altavoz que quieres usar.",
    ),
    "playlist_inventory": (
        "Dit zijn playlists uit je Spotify-bibliotheek.",
        "Here are playlists from your Spotify library.",
        "Hier sind Playlists aus deiner Spotify-Bibliothek.",
        "Voici des playlists de ta bibliothèque Spotify.",
        "Estas son listas de tu biblioteca de Spotify.",
    ),
    "choose_album_title": (
        "Zeg de titel van het album dat je wilt afspelen.",
        "Say the title of the album you want to play.",
        "Sag den Titel des Albums, das du abspielen möchtest.",
        "Dis le titre de l’album que tu veux écouter.",
        "Di el título del álbum que quieres reproducir.",
    ),
    "shared_context": (
        "De kamer-toegang is gewijzigd. Activeer Assist opnieuw en stel je vraag nog eens.",
        "Room access has changed. Activate Assist again and ask your question again.",
        "Der Raumzugriff hat sich geändert. Aktiviere Assist erneut und stelle deine Frage noch einmal.",
        "L’accès de la pièce a changé. Réactive Assist et pose à nouveau ta question.",
        "El acceso de la sala ha cambiado. Activa Assist de nuevo y repite tu pregunta.",
    ),
    "empty": (
        "Ik heb niets verstaan. Probeer het nog eens.", "I did not hear anything. Please try again.",
        "Ich habe nichts verstanden. Bitte versuche es noch einmal.",
        "Je n’ai rien compris. Réessayez.", "No he entendido nada. Inténtalo de nuevo.",
    ),
    "admission": (
        "Geef dit spraakapparaat eerst persoonlijke toegang tot een DJConnect-profiel in de integratieopties.",
        "First grant this voice device personal access to a DJConnect profile in the integration options.",
        "Erlaube diesem Sprachgerät zuerst persönlichen Zugriff auf ein DJConnect-Profil in den Integrationsoptionen.",
        "Autorisez d’abord cet appareil vocal à accéder à un profil DJConnect dans les options de l’intégration.",
        "Primero autoriza el acceso personal de este dispositivo de voz a un perfil DJConnect en las opciones de la integración.",
    ),
    "backend": (
        "Kies voor DJConnect een afzonderlijke AI-conversatieagent als backend, niet DJConnect DJ zelf.",
        "Select a separate AI conversation agent as the DJConnect backend, rather than DJConnect DJ itself.",
        "Wähle einen separaten KI-Konversationsagenten als DJConnect-Backend statt DJConnect DJ selbst.",
        "Choisissez un agent de conversation IA distinct comme backend DJConnect, plutôt que DJConnect DJ lui-même.",
        "Selecciona un agente de conversación de IA distinto como backend de DJConnect, en lugar del propio DJConnect DJ.",
    ),
    "unavailable": (
        "DJConnect kon je verzoek niet verwerken. Probeer het opnieuw.",
        "DJConnect could not process your request. Please try again.",
        "DJConnect konnte deine Anfrage nicht verarbeiten. Bitte versuche es erneut.",
        "DJConnect n’a pas pu traiter votre demande. Réessayez.",
        "DJConnect no ha podido procesar tu solicitud. Inténtalo de nuevo.",
    ),
}


def copy_for(key, language):
    family = str(language or "en").replace("_", "-").split("-", 1)[0].lower()
    return COPY[key][("nl", "en", "de", "fr", "es").index(family) if family in {"nl", "en", "de", "fr", "es"} else 1]
