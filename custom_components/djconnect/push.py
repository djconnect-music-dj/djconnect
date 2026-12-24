"""Best-effort DJConnect push relay support for Apple clients."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from .central_api import (
    DJConnectCentralApiError,
    async_ensure_install_token,
    async_post as async_central_post,
    central_api_configured,
    ensure_ha_install_id,
)
from .const import (
    CLIENT_TYPE_IOS,
    CLIENT_TYPE_MACOS,
    CLIENT_TYPE_WATCHOS,
    CONF_CENTRAL_API_BOOTSTRAP_PROOF,
    CONF_CLIENT_TYPE,
    CONF_LAST_DEVICE_STATUS,
    CONF_DEVICE_ID,
    CONF_DJCONNECT_INSTALL_TOKEN,
    CONF_HA_INSTALL_ID,
    CONF_LAST_PUSH_STATUS,
    DOMAIN,
)
from .push_evidence import PushChannel, PushOutcome, PushRoute, ask_dj_correlation, log_push_evidence, ordinary_alert_route

SUPPORTED_CLIENT_TYPES = {CLIENT_TYPE_IOS, CLIENT_TYPE_MACOS, CLIENT_TYPE_WATCHOS}
SUPPORTED_ENVIRONMENTS = {"development", "production"}
RELAY_ENVIRONMENTS = {"sandbox", "production"}
_NATIVE_SURFACE_TOKEN_FIELDS = frozenset({"token_role", "widget_kind", "activity_id", "surface_target"})
ENVIRONMENT_ALIASES = {
    "sandbox": "development",
    "develop": "development",
    "dev": "development",
}
EVENT_ASK_DJ_RESPONSE = "ask_dj_response"
EVENT_ASK_DJ_CONFIRM = "ask_dj_confirm"
EVENT_MUSIC_DISCOVERY_READY = "music_discovery_ready"
EVENT_TEST_PUSH = "test_push"
EVENT_PLAYBACK_CHANGE = "playback_change"
PUSHABLE_EVENTS = {
    EVENT_ASK_DJ_RESPONSE,
    EVENT_ASK_DJ_CONFIRM,
    EVENT_MUSIC_DISCOVERY_READY,
    EVENT_TEST_PUSH,
}
RATE_LIMIT_WINDOW_SECONDS = 30
RATE_LIMIT_BURST_SECONDS = 10 * 60
RATE_LIMIT_BURST_MAX = 5
RECENT_ACTIVE_SECONDS = 30
_REGISTRATION_STATUS_INTERVAL_SECONDS = 30
_ORDINARY_CATEGORIES = frozenset({"ask_dj", "dj_moments_v1"})
_UNCHANGED_RECEIPT = object()

_LOGGER = logging.getLogger(__name__)


async def async_register(
    hass: Any,
    runtime: Any,
    *,
    user_id: str | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Forward an Apple push token registration to the central DJConnect relay."""
    cleaned = _registration_payload(runtime, user_id=user_id, payload=payload)
    if not cleaned:
        _log_registration_failure(runtime, payload, "invalid_push_registration")
        return {"success": False, "error": "invalid_push_registration"}
    current_status = _status_for(runtime, cleaned["device_id"], cleaned["client_type"])
    original_id = _registration_id(current_status.get("registration_id"))
    revoked = _revoked_categories(current_status.get("revoked_categories"))
    if "replaces_revoked_registration_id" in payload:
        requested_replacement = _registration_id(payload["replaces_revoked_registration_id"])
        if not (requested_replacement and requested_replacement == original_id
                and revoked and set(revoked).intersection(cleaned["categories"])):
            return {"success": False, "error": "push_registration_replacement_mismatch"}
        cleaned["replaces_revoked_registration_id"] = requested_replacement
    elif revoked and set(revoked).intersection(cleaned["categories"]):
        return {"success": False, "error": "push_registration_revoked",
                **_registration_status_fields(current_status)}
    incoming_proof = _clean_text(
        payload.get(CONF_CENTRAL_API_BOOTSTRAP_PROOF) or payload.get("bootstrap_proof"),
        4096,
    )
    _LOGGER.info(
        "DJConnect push register request: client_type=%s device_id=%s "
        "push_environment=%s app_bundle_id=%s app_version=%s locale=%s "
        "push_token_present=%s bootstrap_proof_present=%s "
        "install_token_present=%s ha_install_id_present=%s",
        cleaned.get("client_type") or "missing",
        cleaned.get("device_id") or "missing",
        cleaned.get("apns_environment") or "missing",
        cleaned.get("app_bundle_id") or "missing",
        cleaned.get("app_version") or "missing",
        cleaned.get("locale") or "missing",
        bool(cleaned.get("apns_token")),
        bool(incoming_proof),
        central_api_configured(runtime),
        bool(ensure_ha_install_id(runtime)),
    )
    _remember_registration_identity(runtime, payload)
    if not central_api_configured(runtime) and not incoming_proof:
        error = "missing_bootstrap_proof"
        response_environment = _response_environment(cleaned.get("apns_environment"))
        _remember_status(
            runtime,
            cleaned.get("device_id"),
            cleaned.get("client_type"),
            registered=False,
            environment=response_environment,
            error=error,
        )
        _persist_push_status(hass, runtime)
        _log_registration_failure(runtime, payload, error, cleaned=cleaned)
        return {
            "success": False,
            "push_supported": _push_supported(runtime, cleaned.get("client_type")),
            "push_registered": False,
            "push_environment": response_environment,
            "error": error,
            "last_push_error": error,
        }
    if incoming_proof and not central_api_configured(runtime):
        token_result = await async_ensure_install_token(
            hass,
            runtime,
            bootstrap_proof=incoming_proof,
            device_id=cleaned.get("device_id"),
            client_type=cleaned.get("client_type"),
        )
        if not token_result.get("success"):
            error = _clean_text(token_result.get("error"), 120) or "missing_install_token"
            response_environment = _response_environment(cleaned.get("apns_environment"))
            _remember_status(
                runtime,
                cleaned.get("device_id"),
                cleaned.get("client_type"),
                registered=False,
                environment=response_environment,
                error=error,
            )
            _persist_push_status(hass, runtime)
            _log_registration_failure(runtime, payload, error, cleaned=cleaned)
            return {
                "success": False,
                "push_supported": _push_supported(runtime, cleaned.get("client_type")),
                "push_registered": False,
                "push_environment": response_environment,
                "error": error,
                "last_push_error": error,
            }
    if "dj_moments_v1" in cleaned["categories"]:
        binding = app_moment_recipient_binding(hass, runtime, cleaned["device_id"], cleaned["client_type"])
        if binding is not None:
            cleaned["moment_owner_hash"] = binding
    owner = _capture_registration_scope(hass, runtime, cleaned["device_id"], cleaned["client_type"])
    watch_profile = (_watch_ask_dj_profile(hass, cleaned["device_id"])
                     if owner is not None and cleaned["client_type"] == CLIENT_TYPE_WATCHOS
                     and "ask_dj" in cleaned["categories"] else None)
    result = await _post_relay(hass, runtime, "/v1/push/register", cleaned)
    response_environment = _response_environment(cleaned.get("apns_environment"))
    if owner is not None and not owner():
        return {"success": False, "error": "push_registration_scope_changed"}
    new_id = _registration_id(result.get("id"))
    terminal = _revoked_categories(result.get("affected_categories"))
    if (owner is not None
            and result.get("status") == 409 and result.get("error") == "push_registration_revoked"
            and result.get("state") == "revoked" and new_id and terminal
            and (not original_id or original_id == new_id)):
        _remember_status(runtime, cleaned["device_id"], cleaned["client_type"], registered=False,
                         environment=response_environment, error="push_registration_revoked",
                         registration_id=new_id)
        status = _status_for(runtime, cleaned["device_id"], cleaned["client_type"])
        status["revoked_categories"] = sorted(set(terminal) | set(_revoked_categories(status.get("revoked_categories"))))
        _persist_push_status(hass, runtime)
        return {"success": False, "error": "push_registration_revoked", "push_registered": False,
                **_registration_status_fields(status)}
    if "replaces_revoked_registration_id" in cleaned and result.get("success") and (
            not new_id or new_id == original_id):
        result = {"success": False, "error": "push_registration_replacement_unconfirmed"}
    elif owner is not None and result.get("success") and not new_id:
        result = {"success": False, "error": "push_registration_receipt_required"}
    if result.get("success"):
        _remember_status(
            runtime,
            cleaned.get("device_id"),
            cleaned.get("client_type"),
            registered=True,
            environment=response_environment,
            error=None,
            registration_id=new_id if new_id else _UNCHANGED_RECEIPT,
        )
        if new_id and watch_profile is not None and _watch_ask_dj_profile(hass, cleaned["device_id"]) == watch_profile:
            tag = _watch_ask_dj_receipt_tag(
                runtime, cleaned["ha_install_id"], cleaned["device_id"], new_id,
                cleaned["ha_user_hash"], watch_profile,
            )
            if tag is not None:
                _status_for(runtime, cleaned["device_id"], cleaned["client_type"])["watch_ask_dj_owner_tag"] = tag
    else:
        error = _clean_text(result.get("error"), 120) or None
        _remember_status(
            runtime,
            cleaned.get("device_id"),
            cleaned.get("client_type"),
            registered=False,
            environment=response_environment,
            error=error,
        )
        _log_registration_failure(runtime, payload, error or "push_registration_failed", cleaned=cleaned)
    _persist_push_status(hass, runtime)
    return {
        "success": bool(result.get("success")),
        "push_supported": _push_supported(runtime, cleaned.get("client_type")),
        "push_registered": bool(result.get("success")),
        "push_environment": response_environment or _response_environment(result.get("push_environment")),
        "last_push_error": _clean_text(result.get("error"), 120) or None,
        **({"push_registration_id": new_id} if result.get("success") and new_id else {}),
    }


async def async_unregister(
    hass: Any,
    runtime: Any,
    *,
    user_id: str | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Forward an Apple push token unregister request to the central relay."""
    device_id = _clean_text(payload.get("device_id"), 160)
    client_type = _clean_client_type(payload.get("client_type"))
    push_token = _clean_text(payload.get("apns_token") or payload.get("push_token"), 4096)
    if (
        not _device_id_matches_client_type(device_id, client_type)
        or not _valid_push_token(push_token)
        or not _NATIVE_SURFACE_TOKEN_FIELDS.isdisjoint(payload)
    ):
        _log_registration_failure(runtime, payload, "invalid_push_registration")
        return {"success": False, "error": "invalid_push_registration"}
    # A withdrawal is pinned to the original app token; the client need not
    # supply enrollment fields again or guess its APNs environment.
    cleaned = {
        "ha_install_id": ensure_ha_install_id(runtime),
        "device_id": device_id,
        "client_type": client_type,
        "apns_token": push_token,
    }
    _remember_registration_identity(runtime, payload)
    owner = _capture_registration_scope(hass, runtime, device_id, client_type)
    result = await _post_relay(hass, runtime, "/v1/push/unregister", cleaned)
    if owner is not None and not owner():
        return {"success": False, "error": "push_registration_scope_changed"}
    response_environment = (
        _response_environment(payload.get("push_environment"))
        or _status_for(runtime, device_id, client_type).get("push_environment")
    )
    if result.get("success"):
        _remember_status(
            runtime,
            cleaned.get("device_id"),
            cleaned.get("client_type"),
            registered=False,
            environment=response_environment,
            error=None,
            registration_id=None,
        )
        _persist_push_status(hass, runtime)
    return {
        "success": bool(result.get("success")),
        "push_supported": _push_supported(runtime, cleaned.get("client_type")),
        "push_registered": False,
        "push_environment": response_environment or _response_environment(result.get("apns_environment")),
        "last_push_error": _clean_text(result.get("error"), 120) or None,
    }


async def async_status(
    hass: Any,
    runtime: Any,
    *,
    user_id: str | None,
    device_id: str | None,
    client_type: str | None,
) -> dict[str, Any]:
    """Return local relay capability/status without storing APNs tokens in HA."""
    _remember_client_activity(runtime, device_id, client_type)
    status = _status_for(runtime, device_id, client_type)
    supported = _push_supported(runtime, client_type)
    if supported:
        await _refresh_registration_status(hass, runtime, device_id, client_type, status, user_id=user_id)
        status = _status_for(runtime, device_id, client_type)
    cached_registration = bool(status.get("push_registered"))
    error = _clean_text(status.get("last_push_error"), 120) or None
    if cached_registration and _clean_client_type(client_type) in SUPPORTED_CLIENT_TYPES and not supported:
        # A legacy local ACK cannot authorize delivery after this paired
        # entry has lost its own API credential. It can provision again
        # without withdrawing its independently set notification choices.
        error = "missing_install_token"
    elif cached_registration and supported and not _registration_id(status.get("registration_id")) and (
            _capture_registration_scope(hass, runtime, device_id, client_type) is not None):
        # Upgrade an old local success through the normal paired registration
        # so we have a real central receipt to check. This does not opt out.
        cached_registration = False
        error = "push_registration_receipt_required"
    return {
        "push_supported": supported,
        "push_registered": cached_registration and supported,
        "push_environment": status.get("push_environment"),
        "last_push_error": error,
        **(_registration_status_fields(status) if supported else {}),
        **({"watch_ask_dj_owner_ready": supported and cached_registration
            and _current_watch_ask_dj_readiness(runtime, user_id)} if client_type == CLIENT_TYPE_WATCHOS else {}),
    }


def _registration_id(value):
    if type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    return None


def _revoked_categories(value):
    if (type(value) is list and 0 < len(value) <= len(_ORDINARY_CATEGORIES)
            and all(type(category) is str and category in _ORDINARY_CATEGORIES for category in value)
            and len(value) == len(set(value))):
        return list(value)
    return []


def _registration_status_fields(status):
    registration_id = _registration_id(status.get("registration_id"))
    revoked = _revoked_categories(status.get("revoked_categories"))
    if not registration_id:
        return {}
    if revoked:
        return {"push_registration_id": registration_id, "push_revoked_registration_id": registration_id,
                "push_revoked_categories": revoked}
    return {"push_registration_id": registration_id} if status.get("push_registered") else {}


def _capture_registration_scope(hass, runtime, device_id, client_type, *, allow_device_status_cache=False):
    entry = getattr(runtime, "entry", None)
    if entry is None or not _device_id_matches_client_type(device_id, client_type):
        return None
    domain = getattr(hass, "data", {}).get(DOMAIN, {})
    if domain.get(entry.entry_id) is not runtime:
        return None
    entry_data, entry_options = entry.data, entry.options
    original_data = {key: value for key, value in entry_data.items() if key != CONF_LAST_DEVICE_STATUS}
    config = {**entry_data, **entry_options}
    if (config.get(CONF_DEVICE_ID) != device_id or config.get(CONF_CLIENT_TYPE) != client_type
            or not config.get(CONF_DJCONNECT_INSTALL_TOKEN) or not config.get(CONF_HA_INSTALL_ID)):
        return None
    key = _status_key(device_id, client_type)

    def receipt_ref():
        statuses = getattr(runtime, "push_status", None)
        return statuses.get(key) if isinstance(statuses, dict) else None

    status = receipt_ref()

    def current():
        return (getattr(hass, "data", {}).get(DOMAIN) is domain
                and domain.get(entry.entry_id) is runtime and runtime.entry is entry
                and entry.options is entry_options
                and ((not allow_device_status_cache and entry.data is entry_data)
                     or (allow_device_status_cache and original_data == {
                         key: value for key, value in entry.data.items() if key != CONF_LAST_DEVICE_STATUS
                     }))
                and receipt_ref() is status)
    return current


def _watch_ask_dj_profile(hass, device_id):
    """Snapshot only the current bound Watch/Profile incarnation."""
    from .domain.device.models import DevicePairingState
    from .domain.errors import ResolverError
    from .domain.storage import STORE_KEY

    store = getattr(hass, "data", {}).get(DOMAIN, {}).get(STORE_KEY)
    if store is None:
        return None
    device = store.household.devices.get(device_id)
    if (device is None or device.client_type != CLIENT_TYPE_WATCHOS
            or device.pairing_state != DevicePairingState.PAIRED
            or not re.fullmatch(r"[a-f0-9]{32}", device.binding_generation or "")):
        return None
    try:
        profile = store.resolver().resolve_bound_device(device_id)
    except ResolverError:
        return None
    if profile.profile_id != device.linked_profile_id:
        return None
    return store, store.authority_revision, device.binding_generation, profile.profile_id


def _watch_ask_dj_receipt_tag(runtime, install_id, device_id, receipt_id, actor_hash, profile_scope):
    """Opaque local proof against reusing an anonymous actor across pair generations."""
    token = getattr(runtime, "device_token", None)
    if type(token) is not str or not token or len(token) > 4096:
        return None
    _, _, generation, profile_id = profile_scope
    payload = json.dumps([
        "DJC-LOCAL-WATCH-ASK-DJ-RECEIPT-V1",
        install_id, device_id, receipt_id, actor_hash, generation, profile_id,
    ], separators=(",", ":"), ensure_ascii=True)
    return hmac.digest(token.encode(), payload.encode(), "sha256").hex()


def _current_watch_ask_dj_readiness(runtime, user_id):
    evidence = getattr(runtime, "watch_ask_dj_readiness", None)
    if evidence is None:
        return False
    current, actor_hash, expires = evidence
    return time.monotonic() < expires and actor_hash == _hash_value(user_id) and current()


async def _refresh_registration_status(hass, runtime, device_id, client_type, status, *, user_id=None):
    registration_id = _registration_id(status.get("registration_id"))
    watch = client_type == CLIENT_TYPE_WATCHOS
    owner = _capture_registration_scope(hass, runtime, device_id, client_type, allow_device_status_cache=watch)
    if owner is None or not registration_id:
        return
    install_id = ensure_ha_install_id(runtime)
    coordinates = {"ha_install_id": install_id, "device_id": device_id,
                   "client_type": client_type, "registration_id": registration_id}
    profile_scope = _watch_ask_dj_profile(hass, device_id) if watch else None
    actor_hash = _hash_value(user_id) if profile_scope is not None else None
    if profile_scope is not None:
        stored_tag = status.get("watch_ask_dj_owner_tag")
        candidate = _watch_ask_dj_receipt_tag(runtime, install_id, device_id, registration_id, actor_hash, profile_scope)
        if candidate is None or type(stored_tag) is not str or not hmac.compare_digest(stored_tag, candidate):
            actor_hash = None
    # An unqualified registration probe cannot spend the original owner's
    # Ask DJ proof budget or discard a proof that is still current.
    probe_attr = "watch_ask_dj_registration_probe" if actor_hash is not None else "push_registration_probe"
    probe_scope = (registration_id, stored_tag) if actor_hash is not None else registration_id
    previous = getattr(runtime, probe_attr, None)
    now = time.monotonic()
    if previous and previous[0] == probe_scope and now - previous[1] < _REGISTRATION_STATUS_INTERVAL_SECONDS:
        return
    setattr(runtime, probe_attr, (probe_scope, now))
    if actor_hash is not None:
        runtime.watch_ask_dj_readiness = None
    proof_request = (coordinates | {"ask_dj_v1": {"expected_ha_user_hash": actor_hash}}
                     if actor_hash is not None else coordinates)
    try:
        result = await async_central_post(
            hass, runtime, "/v1/push/registration/status", proof_request, timeout=4, retry=False,
        )
        if actor_hash is not None and not result.get("success") and result.get("error") == "unsafe_payload" and owner():
            # A pre-v1 Relay can still report revoked registrations. Its
            # four-field response can never establish current Ask DJ proof.
            result = await async_central_post(
                hass, runtime, "/v1/push/registration/status", coordinates, timeout=4, retry=False,
            )
            result.pop("ask_dj_v1", None)
    except DJConnectCentralApiError:
        return
    if not owner():
        return
    if not result.get("success") or result.get("ok") is not True:
        return
    existing = _revoked_categories(status.get("revoked_categories"))
    if result.get("state") == "active" and result.get("affected_categories") == [] and not existing:
        status["push_registered"] = True
        status["last_push_error"] = None
        _persist_push_status(hass, runtime)
        readiness = result.get("ask_dj_v1")
        if (actor_hash is not None and type(readiness) is dict and readiness.keys() == {"current"}
                and readiness["current"] is True and _watch_ask_dj_profile(hass, device_id) == profile_scope):
            registration_current = _capture_registration_scope(
                hass, runtime, device_id, client_type, allow_device_status_cache=True,
            )
            if registration_current is not None:
                def current():
                    return (registration_current() and status.get("push_registered") is True
                            and not status.get("revoked_categories")
                            and _watch_ask_dj_profile(hass, device_id) == profile_scope)

                runtime.watch_ask_dj_readiness = (current, actor_hash, now + _REGISTRATION_STATUS_INTERVAL_SECONDS)
    elif result.get("state") == "revoked":
        revoked = _revoked_categories(result.get("affected_categories"))
        if revoked:
            if watch:
                runtime.watch_ask_dj_readiness = None
            status["revoked_categories"] = sorted(set(revoked) | set(existing))
            status["push_registered"] = False
            status["last_push_error"] = "push_registration_revoked"
            _persist_push_status(hass, runtime)


async def async_bootstrap(
    hass: Any,
    runtime: Any,
    *,
    user_id: str | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Report that HA cannot mint Apple push bootstrap proofs."""
    del user_id
    cleaned = _bootstrap_payload(runtime, payload=payload)
    if not cleaned:
        _log_registration_failure(runtime, payload, "invalid_push_bootstrap")
        return {"success": False, "error": "invalid_push_bootstrap"}
    _remember_registration_identity(runtime, cleaned)
    status = _status_for(runtime, cleaned.get("device_id"), cleaned.get("client_type"))
    response_environment = _clean_text(cleaned.get("push_environment"), 32) or "sandbox"
    _remember_status(
        runtime,
        cleaned.get("device_id"),
        cleaned.get("client_type"),
        registered=False,
        environment=response_environment,
        error="bootstrap_proof_unavailable",
    )
    _persist_push_status(hass, runtime)
    _LOGGER.info(
        "DJConnect push bootstrap unavailable: client_type=%s device_id=%s "
        "push_environment=%s app_bundle_id=%s app_version=%s locale=%s "
        "bootstrap_proof_present=False install_token_present=%s "
        "ha_install_id_present=%s reason=bootstrap_proof_unavailable",
        cleaned.get("client_type") or "missing",
        cleaned.get("device_id") or "missing",
        response_environment,
        cleaned.get("app_bundle_id") or "missing",
        cleaned.get("app_version") or "missing",
        cleaned.get("locale") or "missing",
        central_api_configured(runtime),
        bool(ensure_ha_install_id(runtime)),
    )
    return {
        "success": False,
        "push_supported": _clean_client_type(cleaned.get("client_type")) in SUPPORTED_CLIENT_TYPES,
        "push_registered": bool(status.get("push_registered")) and central_api_configured(runtime),
        "push_environment": response_environment,
        "error": "bootstrap_proof_unavailable",
        "last_push_error": "bootstrap_proof_unavailable",
    }


async def async_send_ask_dj_device_event(
    hass: Any,
    runtime: Any,
    *,
    user_id: str | None,
    device_id: str,
    client_type: str,
    history_revision: int | None,
    needs_confirmation: bool,
    is_current: Callable[[], bool],
    client_message_id: Any = None,
    private_reply_expires_at: int | None = None,
    paired_headers=None,
    owner_profile_id: str | None = None,
    committed_at_ms: int | None = None,
) -> None:
    """Notify only the paired device that requested this committed reply."""
    if not _device_id_matches_client_type(device_id, client_type):
        return
    relay_route = {CLIENT_TYPE_WATCHOS: PushRoute.RELAY_WATCHOS, CLIENT_TYPE_IOS: PushRoute.RELAY_IOS}.get(client_type)
    route = ordinary_alert_route(client_type) or relay_route
    if private_reply_expires_at is None:
        if type(history_revision) is not int or history_revision < 1:
            return
    elif (type(private_reply_expires_at) is not int or history_revision is not None
          or private_reply_expires_at <= int(time.time()) or needs_confirmation):
        return
    # Apple can focus the exact committed reply using its opaque correlation ID.
    # Arbitrary client strings are never copied into this notification.
    correlation = ask_dj_correlation(client_message_id)
    if correlation is None:
        log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route, PushOutcome.WITHHELD)
        return
    event = EVENT_ASK_DJ_CONFIRM if needs_confirmation else EVENT_ASK_DJ_RESPONSE
    if not is_current():
        _LOGGER.debug("DJConnect Ask DJ push skipped: reason=authority_changed")
        log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route, PushOutcome.WITHHELD)
        return
    if client_type in (CLIENT_TYPE_IOS, CLIENT_TYPE_MACOS):
        from .native_pair_enrollment import KEY, NativePairEnrollment
        from .surface_push_contract import SurfacePushError

        service = getattr(hass, "data", {}).get(DOMAIN, {}).get(KEY)
        if type(service) is NativePairEnrollment:
            try:
                if getattr(service, "_ordinary_alert_consent", None) is None:
                    log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route, PushOutcome.WITHHELD)
                    return
                claimed = await service._ordinary_alert_consent.has_channel_claim(runtime, device_id, "ask_dj")
                if claimed:
                    if paired_headers is None or owner_profile_id is None:
                        log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route, PushOutcome.WITHHELD)
                        return
                    receipt = await service._ordinary_ask_dj.send_once(
                        paired_headers, runtime, device_id=device_id, owner_profile_id=owner_profile_id,
                        created_at_ms=committed_at_ms, history_revision=history_revision,
                        needs_confirmation=needs_confirmation, client_message_id=correlation,
                        private_reply_expires_at=private_reply_expires_at, is_current=is_current, client_type=client_type,
                    )
                    log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route,
                                      receipt["state"], receipt["provider_status"])
                    return
            except (OSError, SurfacePushError):
                # No valid receipt is not evidence of provider rejection or permission to resend.
                log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route,
                                  PushOutcome.UNKNOWN)
                return
            if not is_current():
                log_push_evidence(_LOGGER, PushChannel.ASK_DJ, route, PushOutcome.WITHHELD)
                return
        if client_type == CLIENT_TYPE_MACOS:
            # Missing/expired native authority is not a request to try the
            # old relay (including after a pair or consent proof is pruned).
            log_push_evidence(_LOGGER, PushChannel.ASK_DJ, ordinary_alert_route(client_type), PushOutcome.WITHHELD)
            return
    decision = should_send_push(
        runtime, user_id=user_id, event_type=event, source_device_id=device_id,
        client_type=client_type, explicit_user_request=True,
    )
    if not decision.get("send"):
        log_push_evidence(_LOGGER, PushChannel.ASK_DJ, relay_route, PushOutcome.WITHHELD)
        _LOGGER.debug("DJConnect Ask DJ push skipped: client_type=%s reason=%s", client_type, decision["reason"])
        return
    payload = build_relay_event_payload(runtime, user_id=user_id, event_type=event,
                                       history_revision=history_revision, client_message_id=correlation)
    payload.update(ha_user_hash=_hash_value(user_id), target_device_id=device_id, client_types=[client_type])
    # Older relays reject these event names instead of ignoring the target.
    if private_reply_expires_at is not None:
        payload.pop("open_target", None)
        payload.update(event_type="ask_dj_private_device_response",
                       private_reply_expires_at=private_reply_expires_at)
    else:
        payload["event_type"] = "ask_dj_device_confirm" if needs_confirmation else "ask_dj_device_response"
    try:
        result = await async_central_post(hass, runtime, "/v1/push/event", payload, retry=False, timeout=5)
    except DJConnectCentralApiError:
        log_push_evidence(_LOGGER, PushChannel.ASK_DJ, relay_route, PushOutcome.UNKNOWN)
        return
    if result.get("success") is not True or result.get("ok") is not True:
        log_push_evidence(_LOGGER, PushChannel.ASK_DJ, relay_route, PushOutcome.UNKNOWN)
        return
    counts = tuple(
        value if type(value) is int and value in (0, 1) else None
        for value in (result.get("matched"), result.get("delivered"), result.get("failed"))
    )
    # This route returns counts, never a provider HTTP status or device receipt.
    outcome = {(1, 1, 0): "relay_reported_acceptance", (1, 0, 1): "relay_reported_failure",
               (0, 0, 0): "withheld"}.get(counts, "unknown")
    if outcome == "unknown":
        counts = (None, None, None)
    if relay_route is not None:
        _LOGGER.debug("DJConnect push evidence: channel=ask_dj route=%s state=%s provider_status=None "
                      "matched=%s apns_accepted=%s failed=%s", relay_route, outcome, *counts)


async def async_send_event(
    hass: Any,
    runtime: Any,
    *,
    user_id: str | None,
    event_type: str,
    history_revision: int | None = None,
    client_message_id: str | None = None,
    source_device_id: str | None = None,
    client_type: str | None = None,
    explicit_user_request: bool = False,
    announcement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Send a privacy-safe wake/sync event to the central push relay."""
    if event_type == EVENT_TEST_PUSH:
        return await _send_device_test_push(
            hass, runtime, source_device_id, client_type, explicit_user_request
        )
    decision = should_send_push(
        runtime,
        user_id=user_id,
        event_type=event_type,
        source_device_id=source_device_id,
        client_type=client_type,
        explicit_user_request=explicit_user_request,
    )
    if not decision.get("send"):
        reason = _clean_text(decision.get("reason"), 120) or None
        if reason in {"missing_bootstrap_proof", "missing_install_token"}:
            if event_type != EVENT_MUSIC_DISCOVERY_READY:
                _remember_status(
                    runtime,
                    source_device_id,
                    client_type,
                    registered=False,
                    error=reason,
                )
                _persist_push_status(hass, runtime)
            return {
                "success": False,
                "push_supported": relay_configured(runtime),
                "sent": 0,
                "errors": 1,
                "disabled": True,
                "error": reason,
                "last_push_error": reason,
            }
        return {
            "success": True,
            "push_supported": relay_configured(runtime),
            "sent": 0,
            "disabled": bool(decision.get("disabled")),
            "suppressed": reason,
        }
    payload = build_relay_event_payload(
        runtime,
        user_id=user_id,
        event_type=event_type,
        history_revision=history_revision,
        client_message_id=client_message_id,
        announcement=announcement,
    )
    if not payload:
        return {"success": True, "push_supported": relay_configured(runtime), "sent": 0, "disabled": True}
    result = await _post_relay(hass, runtime, "/v1/push/event", payload)
    error = _clean_text(result.get("error"), 120) or None
    if event_type == EVENT_MUSIC_DISCOVERY_READY:
        # A delivery request cannot assert or clear this device's APNs registration.
        # Relay counts are aggregate across the eligible destinations.
        delivered, failed = result.get("delivered"), result.get("failed")
        success = (result.get("success") is True and result.get("ok") is True
                   and type(delivered) is int and delivered >= 0 and type(failed) is int and failed >= 0)
        return {
            "success": success, "push_supported": relay_configured(runtime),
            "sent": delivered if success else 0, "errors": failed if success else 1,
            "disabled": bool(result.get("disabled")),
            "error": (error or "push_delivery_unknown") if not success else None,
        }
    if result.get("success"):
        _remember_status(
            runtime,
            source_device_id,
            client_type,
            registered=True,
            error=None,
        )
        _persist_push_status(hass, runtime)
    else:
        _remember_status(
            runtime,
            source_device_id,
            client_type,
            registered=False,
            error=error,
        )
        _persist_push_status(hass, runtime)
    return {
        "success": bool(result.get("success")),
        "push_supported": relay_configured(runtime),
        "sent": int(bool(result.get("success"))),
        "errors": 0 if result.get("success") else 1,
        "disabled": bool(result.get("disabled")),
        "error": error,
        "last_push_error": error,
    }


async def _send_device_test_push(hass, runtime, device_id, client_type, explicit_user_request):
    base = {"push_supported": relay_configured(runtime), "success": False, "sent": 0, "errors": 1}
    decision = should_send_push(
        runtime, user_id=None, event_type=EVENT_TEST_PUSH, source_device_id=device_id,
        client_type=client_type, explicit_user_request=explicit_user_request,
    )
    if not decision.get("send"):
        return {**base, "disabled": decision["disabled"], "error": decision["reason"]}
    scope_current = _capture_registration_scope(
        hass, runtime, device_id, client_type, allow_device_status_cache=True,
    )
    if scope_current is None or not scope_current():
        return {**base, "error": "test_push_recipient_unavailable"}
    status = _status_for(runtime, device_id, client_type)
    receipt = _registration_id(status.get("registration_id"))
    if receipt is None or not status.get("push_registered") or status.get("revoked_categories"):
        return {**base, "error": "test_push_recipient_unavailable"}
    try:
        # A lost response does not imply a failed send. Never retry the button's effect.
        reply = await async_central_post(
            hass, runtime, "/v1/push/test",
            {"device_id": device_id, "client_type": client_type, "registration_id": receipt},
            retry=False,
        )
    except DJConnectCentralApiError:
        return {**base, "error": "test_push_delivery_unknown"}
    state = reply.get("state")
    if scope_current() and reply.get("success") is True and reply.get("ok") is True and isinstance(state, str):
        if state == "accepted":
            return {**base, "success": True, "sent": 1, "errors": 0, "provider_accepted": True}
        reason = {
            "recipient_unavailable": "test_push_recipient_unavailable",
            "provider_failed": "test_push_provider_failed",
        }.get(state)
    else:
        reason = None
    return {**base, "error": reason or "test_push_delivery_unknown"}


def build_relay_event_payload(
    runtime: Any,
    *,
    user_id: str | None,
    event_type: str,
    history_revision: int | None = None,
    client_message_id: str | None = None,
    announcement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the small relay event payload; no prompts, responses or tokens."""
    event = _clean_text(event_type, 64)
    if event == EVENT_TEST_PUSH or event not in PUSHABLE_EVENTS:
        return {}
    payload: dict[str, Any] = {
        "ha_install_id": ensure_ha_install_id(runtime),
        "ha_user_hash": _hash_value(user_id) if user_id else None,
        "event_type": event,
        "open_target": _open_target_for_event(event),
        "client_types": sorted(SUPPORTED_CLIENT_TYPES),
    }
    if event == EVENT_MUSIC_DISCOVERY_READY:
        payload.update(
            {
                "title": "DJConnect",
                "body": "Je nieuwe aanbevelingen staan klaar!",
                "deeplink": "djconnect://music-discovery",
                "refresh_target": "music_discovery",
            }
        )
    if payload["ha_user_hash"] is None:
        payload.pop("ha_user_hash")
    if client_message_id:
        payload["client_message_id"] = _clean_text(client_message_id, 120)
    if history_revision is not None:
        try:
            payload["history_revision"] = int(history_revision)
        except (TypeError, ValueError):
            pass
    safe_announcement = _safe_announcement_push_payload(announcement)
    if safe_announcement:
        payload["announcement"] = safe_announcement
    return payload


def _open_target_for_event(event: str) -> str:
    if event == EVENT_MUSIC_DISCOVERY_READY:
        return "music_discovery"
    return "ask_dj"


def _safe_announcement_push_payload(announcement: dict[str, Any] | None) -> dict[str, Any]:
    """Return privacy-safe announcement hints for push wake/sync payloads."""
    if not isinstance(announcement, dict):
        return {}
    delivery = _clean_text(announcement.get("delivery") or announcement.get("output"), 40)
    if delivery not in {"client_device", "both", "ha_speaker", "text_only"}:
        return {}
    return {
        "delivery": delivery,
        "audio_available": bool(announcement.get("audio_url")),
        "speaker_delivery": "attempted" if delivery in {"both", "ha_speaker"} else "none",
    }


def should_send_push(
    runtime: Any,
    *,
    user_id: str | None,
    event_type: str,
    source_device_id: str | None = None,
    client_type: str | None = None,
    explicit_user_request: bool = False,
    now: float | None = None,
    consume_rate_limit: bool = True,
) -> dict[str, Any]:
    """Apply the strict DJConnect push policy before relay delivery."""
    event = _clean_text(event_type, 64)
    if event not in PUSHABLE_EVENTS:
        return {"send": False, "disabled": True, "reason": "event_not_pushable"}
    if event == EVENT_ASK_DJ_RESPONSE and not explicit_user_request:
        return {"send": False, "disabled": True, "reason": "not_explicit_user_request"}
    if event == EVENT_TEST_PUSH:
        if not explicit_user_request:
            return {"send": False, "disabled": True, "reason": "not_explicit_user_request"}
        status = _status_for(runtime, source_device_id, client_type)
        if (not relay_configured(runtime) or not status.get("push_registered")
                or not _registration_id(status.get("registration_id")) or status.get("revoked_categories")):
            return {"send": False, "disabled": True, "reason": "test_push_recipient_unavailable"}
        if consume_rate_limit and _rate_limited(runtime, None, source_device_id, client_type, now=now):
            return {"send": False, "disabled": True, "reason": "rate_limited"}
        return {"send": True}
    if not relay_configured(runtime):
        return {"send": False, "disabled": True, "reason": "missing_bootstrap_proof"}
    if _target_recently_active(runtime, source_device_id, client_type, now=now):
        return {"send": False, "disabled": True, "reason": "client_recently_active"}
    if consume_rate_limit and _rate_limited(runtime, user_id, source_device_id, client_type, now=now):
        return {"send": False, "disabled": True, "reason": "rate_limited"}
    return {"send": True}


def relay_configured(runtime: Any | None = None) -> bool:
    """Return whether the central DJConnect API is configured."""
    return central_api_configured(runtime) if runtime is not None else False


def _push_supported(runtime: Any, client_type: Any) -> bool:
    """Return whether this runtime/client type can use Apple push."""
    return relay_configured(runtime) and _clean_client_type(client_type) in SUPPORTED_CLIENT_TYPES


def _relay_ready_or_bootstrappable(runtime: Any) -> bool:
    """Return true when push has an install token."""
    return relay_configured(runtime)


def redact_push_token(value: Any) -> str:
    token = str(value or "")
    if len(token) <= 10:
        return "<redacted>"
    return f"{token[:4]}...{token[-4:]}"


async def _post_relay(
    hass: Any,
    runtime: Any,
    path: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    try:
        return await async_central_post(hass, runtime, path, payload)
    except DJConnectCentralApiError as exc:
        return {"success": False, "disabled": True, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("DJConnect push relay request failed best-effort: %s", exc.__class__.__name__)
        return {"success": False, "error": "push_relay_unavailable"}


def app_moment_recipient_binding(
    hass: Any, runtime: Any, device_id: str, client_type: str, *, owner_profile_id: str | None = None
) -> str | None:
    """Resolve the real device/Profile incarnation without learning a HA user."""
    if client_type not in {"ios", "macos"} or not _device_id_matches_client_type(device_id, client_type):
        return None
    domain = getattr(hass, "data", {}).get(DOMAIN, {})
    if domain.get(runtime.entry.entry_id) is not runtime:
        return None
    from .domain.device.models import DevicePairingState
    from .domain.errors import ResolverError
    from .domain.profile.models import ProfilePrivacyMode
    from .domain.storage import STORE_KEY
    from .profile_privacy import resolve_profile_privacy_policy
    from .request_auth import runtime_matches_device

    storage = domain.get(STORE_KEY)
    if storage is None or not runtime_matches_device(runtime, device_id):
        return None
    device = storage.household.devices.get(device_id)
    if (device is None or device.client_type != client_type or device.pairing_state != DevicePairingState.PAIRED
            or not re.fullmatch(r"[a-f0-9]{32}", device.binding_generation)):
        return None
    try:
        profile = storage.resolver().resolve_bound_device(device_id)
    except ResolverError:
        return None
    if resolve_profile_privacy_policy(profile).mode != ProfilePrivacyMode.NORMAL or (
        owner_profile_id is not None and profile.profile_id != owner_profile_id
    ):
        return None
    scope = f"DJC-APP-MOMENT-OWNER-V1\0{profile.profile_id}\0{device_id}\0{device.binding_generation}"
    return hashlib.sha256(scope.encode()).hexdigest()


def _registration_payload(
    runtime: Any, *, user_id: str | None, payload: dict[str, Any]
) -> dict[str, Any]:
    # Native WidgetKit/ActivityKit tokens have distinct topic/lifecycle owners.
    # Silently accepting their metadata here would overwrite the app alert row.
    if not _NATIVE_SURFACE_TOKEN_FIELDS.isdisjoint(payload):
        return {}
    device_id = _clean_text(payload.get("device_id"), 160)
    client_type = _clean_client_type(payload.get("client_type"))
    push_token = _clean_text(payload.get("apns_token") or payload.get("push_token"), 4096)
    push_environment = _clean_environment(payload.get("push_environment"))
    if (
        not _device_id_matches_client_type(device_id, client_type)
        or not _valid_push_token(push_token)
        or not push_environment
    ):
        return {}
    categories = ["ask_dj"]
    # Watch Moment consent is owned by the separate signed preference operation.
    # Older native hosts omit categories and keep the Ask DJ default.
    requested = payload.get("categories")
    if "categories" in payload:
        if not isinstance(requested, list) or len(requested) > 2 or any(
            not isinstance(category, str) or category not in {"ask_dj", "dj_moments_v1"}
            for category in requested
        ):
            return {}
        # A Watch can register its token with only Moments selected. Keep that
        # token reachable without undoing an explicit Ask DJ opt-out.
        categories = list(dict.fromkeys(
            category for category in requested if client_type != "watchos" or category == "ask_dj"
        ))
    if (payload.get("private_reply_readback") is True and isinstance(requested, list)
            and "ask_dj" in requested and "ask_dj" in categories):
        categories.append("ask_dj_private_reply_v1")
    if payload.get("test_push_authorized") is True:
        categories.append("test_push_v1")
    bundle_id = _clean_text(payload.get("app_bundle_id"), 200)
    return {
        "ha_install_id": ensure_ha_install_id(runtime),
        "ha_user_hash": _hash_value(user_id),
        "device_id": device_id,
        "client_type": client_type,
        "apns_token": push_token,
        "apns_environment": _relay_environment(push_environment),
        "app_bundle_id": bundle_id,
        "app_version": _clean_text(payload.get("app_version"), 64),
        "locale": _clean_text(payload.get("locale"), 32),
        "categories": categories,
    }


def _bootstrap_payload(runtime: Any, *, payload: dict[str, Any]) -> dict[str, Any]:
    device_id = _clean_text(payload.get("device_id"), 160)
    client_type = _clean_client_type(payload.get("client_type"))
    push_environment = _clean_environment(payload.get("push_environment"))
    if not _device_id_matches_client_type(device_id, client_type):
        return {}
    return {
        "ha_install_id": ensure_ha_install_id(runtime),
        "device_id": device_id,
        "client_type": client_type,
        "push_environment": _relay_environment(push_environment) if push_environment else "sandbox",
        "app_bundle_id": _clean_text(payload.get("app_bundle_id"), 200),
        "app_version": _clean_text(payload.get("app_version"), 64),
        "locale": _clean_text(payload.get("locale"), 32),
    }


def _remember_registration_identity(runtime: Any, payload: dict[str, Any]) -> None:
    """Keep runtime identity aligned before central token bootstrap."""
    device_id = _clean_text(payload.get(CONF_DEVICE_ID) or payload.get("device_id"), 160)
    client_type = _clean_client_type(payload.get(CONF_CLIENT_TYPE) or payload.get("client_type"))
    if not device_id and not client_type:
        return
    status = getattr(runtime, "device_status", None)
    if not isinstance(status, dict):
        status = {}
        setattr(runtime, "device_status", status)
    if device_id:
        status[CONF_DEVICE_ID] = device_id
    if client_type:
        status[CONF_CLIENT_TYPE] = client_type


def _remember_status(
    runtime: Any,
    device_id: Any,
    client_type: Any,
    *,
    registered: bool,
    environment: Any = None,
    error: Any = None,
    registration_id: Any = _UNCHANGED_RECEIPT,
) -> None:
    statuses = getattr(runtime, "push_status", None)
    if not isinstance(statuses, dict):
        statuses = {}
        setattr(runtime, "push_status", statuses)
    key = _status_key(device_id, client_type)
    previous = statuses.get(key, {})
    old_id = _registration_id(previous.get("registration_id"))
    receipt = old_id if registration_id is _UNCHANGED_RECEIPT else _registration_id(registration_id)
    statuses[key] = {
        "push_registered": bool(registered),
        "push_environment": _clean_text(environment, 32) or None,
        "last_push_error": _clean_text(error, 120) or None,
    }

    if receipt:
        statuses[key]["registration_id"] = receipt
        revoked = _revoked_categories(previous.get("revoked_categories")) if receipt == old_id else []
        if revoked:
            statuses[key]["revoked_categories"] = revoked


def stored_push_status(item):
    """Decode only token-free per-pair status and any own opaque receipt."""
    result = {
        "push_registered": bool(item.get("push_registered")),
        "push_environment": _clean_text(item.get("push_environment"), 32) or None,
        "last_push_error": _clean_text(item.get("last_push_error"), 120) or None,
    }
    receipt = _registration_id(item.get("registration_id"))
    if receipt:
        result["registration_id"] = receipt
        tag = item.get("watch_ask_dj_owner_tag")
        if type(tag) is str and re.fullmatch(r"[a-f0-9]{64}", tag):
            result["watch_ask_dj_owner_tag"] = tag
        revoked = _revoked_categories(item.get("revoked_categories"))
        if revoked:
            result["revoked_categories"] = revoked
    return result


def _persist_push_status(hass: Any, runtime: Any) -> None:
    """Persist safe APNs registration status without APNs or install tokens."""
    entry = getattr(runtime, "entry", None)
    updater = getattr(getattr(hass, "config_entries", None), "async_update_entry", None)
    statuses = getattr(runtime, "push_status", None)
    if entry is None or not callable(updater) or not isinstance(statuses, dict):
        return
    safe_statuses = {str(key): stored_push_status(item) for key, item in statuses.items() if isinstance(item, dict)}
    data = dict(getattr(entry, "data", {}) or {})
    if data.get(CONF_LAST_PUSH_STATUS) == safe_statuses:
        return
    data[CONF_LAST_PUSH_STATUS] = safe_statuses
    try:
        from .surface_pair_journal import persist_pair_cache

        persist_pair_cache(runtime, updater, field=CONF_LAST_PUSH_STATUS, value=safe_statuses)
    except (KeyError, TypeError):
        try:
            setattr(entry, "data", data)
        except AttributeError:
            _LOGGER.debug("DJConnect could not persist APNs registration status")


def _remember_client_activity(runtime: Any, device_id: Any, client_type: Any) -> None:
    if not _clean_text(device_id, 160) or _clean_client_type(client_type) not in SUPPORTED_CLIENT_TYPES:
        return
    status = getattr(runtime, "device_status", None)
    if not isinstance(status, dict):
        status = {}
    active = _status_indicates_foreground(status)
    if not active and not any(key in status for key in _ACTIVITY_STATE_KEYS):
        return
    activity = getattr(runtime, "push_client_activity", None)
    if not isinstance(activity, dict):
        activity = {}
        setattr(runtime, "push_client_activity", activity)
    activity[_status_key(device_id, client_type)] = {
        "active": active,
        "updated_at": _now_monotonic(),
    }


_ACTIVITY_STATE_KEYS = {
    "foreground",
    "is_foreground",
    "app_foreground",
    "app_active",
    "client_active",
    "screen_active",
    "app_state",
    "scene_phase",
    "lifecycle_state",
}


def _status_indicates_foreground(status: dict[str, Any]) -> bool:
    for key in ("foreground", "is_foreground", "app_foreground", "app_active", "client_active", "screen_active"):
        if _boolish(status.get(key)):
            return True
    for key in ("app_state", "scene_phase", "lifecycle_state"):
        if str(status.get(key) or "").strip().lower() in {"active", "foreground", "visible", "resumed"}:
            return True
    return False


def _target_recently_active(
    runtime: Any,
    device_id: Any,
    client_type: Any,
    *,
    now: float | None = None,
) -> bool:
    activity = getattr(runtime, "push_client_activity", None)
    if not isinstance(activity, dict):
        return False
    item = activity.get(_status_key(device_id, client_type))
    if not isinstance(item, dict) or not item.get("active"):
        return False
    return (_now_monotonic(now) - float(item.get("updated_at") or 0)) <= RECENT_ACTIVE_SECONDS


def _rate_limited(runtime: Any, user_id: str | None, device_id: Any, client_type: Any, *, now: float | None = None) -> bool:
    timestamp = _now_monotonic(now)
    limits = getattr(runtime, "push_rate_limits", None)
    if not isinstance(limits, dict):
        limits = {}
        setattr(runtime, "push_rate_limits", limits)
    key = "|".join((_hash_value(user_id), _status_key(device_id, client_type)))
    recent = [item for item in limits.get(key, []) if timestamp - float(item) <= RATE_LIMIT_BURST_SECONDS]
    if recent and timestamp - recent[-1] < RATE_LIMIT_WINDOW_SECONDS:
        limits[key] = recent
        return True
    if len(recent) >= RATE_LIMIT_BURST_MAX:
        limits[key] = recent
        return True
    recent.append(timestamp)
    limits[key] = recent
    return False


def _status_for(runtime: Any, device_id: Any, client_type: Any) -> dict[str, Any]:
    statuses = getattr(runtime, "push_status", None)
    if not isinstance(statuses, dict):
        return {}
    return statuses.get(_status_key(device_id, client_type), {})


def _status_key(device_id: Any, client_type: Any) -> str:
    return f"{_clean_text(device_id, 160)}|{_clean_client_type(client_type)}"


def _hash_value(value: Any) -> str:
    return hashlib.sha256(str(value or "anonymous").encode()).hexdigest()


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "active", "foreground"}


def _now_monotonic(value: float | None = None) -> float:
    return float(value if value is not None else time.monotonic())


def _clean_client_type(value: Any) -> str:
    return _clean_text(value, 32).lower()


def _clean_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _device_id_matches_client_type(device_id: Any, client_type: Any) -> bool:
    normalized = _clean_text(device_id, 160)
    normalized_client = _clean_client_type(client_type)
    if normalized_client == CLIENT_TYPE_IOS:
        return bool(re.fullmatch(r"djconnect-ios-[A-Za-z0-9]{12}", normalized))
    if normalized_client == CLIENT_TYPE_MACOS:
        return bool(re.fullmatch(r"djconnect-macos-[A-Za-z0-9]{12}", normalized))
    if normalized_client == CLIENT_TYPE_WATCHOS:
        return bool(re.fullmatch(r"djconnect-watchos-[A-Za-z0-9]{12}", normalized))
    return False


def _valid_push_token(value: Any) -> bool:
    token = _clean_text(value, 4096)
    if not token:
        return False
    return not any(char.isspace() or char in "<>" for char in token)


def _clean_environment(value: Any) -> str:
    environment = str(value or "").strip().lower()
    environment = ENVIRONMENT_ALIASES.get(environment, environment)
    return environment if environment in SUPPORTED_ENVIRONMENTS else ""


def _relay_environment(value: Any) -> str:
    environment = _clean_environment(value)
    if environment == "development":
        return "sandbox"
    return environment if environment in RELAY_ENVIRONMENTS else ""


def _response_environment(value: Any) -> str:
    environment = str(value or "").strip().lower()
    if environment == "sandbox":
        return "development"
    return _clean_environment(environment)


def _log_registration_failure(
    runtime: Any,
    payload: dict[str, Any],
    reason: str,
    *,
    cleaned: dict[str, Any] | None = None,
) -> None:
    """Log push registration failures without exposing APNs/proof/token values."""
    cleaned = cleaned or {}
    resolved_client_type = _clean_client_type(
        cleaned.get("client_type") or payload.get("client_type") or payload.get(CONF_CLIENT_TYPE)
    )
    resolved_device_id = _clean_text(
        cleaned.get("device_id") or payload.get("device_id") or payload.get(CONF_DEVICE_ID),
        160,
    )
    resolved_environment = _response_environment(
        cleaned.get("apns_environment") or payload.get("apns_environment") or payload.get("push_environment")
    )
    has_authorization = bool(_clean_text(payload.get("authorization") or payload.get("Authorization"), 4096))
    has_bootstrap_proof = bool(
        _clean_text(
            payload.get(CONF_CENTRAL_API_BOOTSTRAP_PROOF) or payload.get("bootstrap_proof"),
            4096,
        )
    )
    _LOGGER.info(
        "DJConnect push registration failed: client_type=%s device_id=%s "
        "push_environment=%s authorization_present=%s bootstrap_proof_present=%s reason=%s",
        resolved_client_type or "missing",
        resolved_device_id or "missing",
        resolved_environment or "missing",
        has_authorization,
        has_bootstrap_proof,
        _clean_text(reason, 120) or "unknown",
    )


def _runtime_config(runtime: Any) -> dict[str, Any]:
    config = getattr(runtime, "config", None)
    if isinstance(config, dict):
        return config
    entry = getattr(runtime, "entry", None) or getattr(runtime, "config_entry", None)
    data = dict(getattr(entry, "data", {}) or {})
    data.update(dict(getattr(entry, "options", {}) or {}))
    return data
