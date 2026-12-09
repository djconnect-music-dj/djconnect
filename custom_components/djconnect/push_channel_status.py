"""One exact pair's local, non-authorizing view of the five Apple push channels."""
from __future__ import annotations

import re

from .direct_rich_pair import capture_widget_pair
from .direct_rich_wire import RichError, one_header
from .domain.device.models import DevicePairingState
from .domain.errors import ResolverError
from .domain.storage import STORE_KEY
from .native_live_activity_consent import _current_choice as read_live_activity_choice
from .native_pair_enrollment import _durable_pair
from .native_widget_consent import read_widget_consent_in_transaction
from .surface_push_contract import SurfacePushError, require
from .watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentOwner

_PLATFORMS = {
    "ask_dj": frozenset({"ios", "macos"}),
    "moments": frozenset({"ios", "macos"}),
    "widgetkit": frozenset({"ios", "macos"}),
    "live_activity": frozenset({"ios"}),
    "watch_smart_stack": frozenset({"watchos"}),
}


def _current_owner(pair):
    """No client-supplied profile, installation, session or fallback routing."""
    if not pair.current():
        return None
    store = pair.domain.get(STORE_KEY)
    if store is None:
        return None
    device = store.household.devices.get(pair.device_id)
    if (device is None or device.client_type != pair.client_type
            or device.pairing_state != DevicePairingState.PAIRED
            or not re.fullmatch(r"[a-f0-9]{32}", device.binding_generation or "")):
        return None
    try:
        profile = store.resolver().resolve_bound_device(pair.device_id)
    except ResolverError:
        return None
    if profile.profile_id != device.linked_profile_id:
        return None
    return (store, store.authority_revision, device.binding_generation, profile.profile_id)


def _missing_choice(choice, consent, evidence):
    enabled, revision = choice
    if not revision:
        return "unknown", consent
    if not enabled:
        return "consent_off", consent
    return "unknown", evidence


def _channels(client, widget, activity, watch_moments=None):
    result = []
    for channel, platforms in _PLATFORMS.items():
        if channel == "moments" and client == "watchos" and watch_moments is not None:
            state, missing = watch_moments
        elif client not in platforms:
            state, missing = "unsupported", "native_platform"
        elif channel in ("ask_dj", "moments"):
            # A staged choice or cached APNs registration is not the current
            # relay consent/effect receipt. A local GET does not query it.
            state, missing = "unknown", "alert_consent_receipt"
        elif channel == "widgetkit":
            state, missing = _missing_choice(widget, "widget_consent", "widget_registration")
        elif channel == "live_activity":
            state, missing = _missing_choice(activity, "live_activity_consent", "live_activity_target")
        else:
            state, missing = _missing_choice(widget, "widget_consent", "watch_widget_grant")
        result.append({"channel": channel, "state": state, "first_missing_evidence": missing})
    return result


async def read_push_channel_status(hass, headers):
    """Read existing exact pairing/choices; never enroll, refresh, send or probe."""
    try:
        device = one_header(headers, "X-DJConnect-Device-ID")
        client = one_header(headers, "X-DJConnect-Client-Type")
        require(client in ("ios", "macos", "watchos"), "unauthorized", 401)
        pair = capture_widget_pair(hass, headers, device_id=device, client_type=client)
    except RichError as error:
        # A failed bearer/device lookup returns no information about that pair.
        if error.status in (400, 401):
            raise SurfacePushError("unauthorized", 401) from None
        raise SurfacePushError("push_status_unavailable", 403) from None

    try:
        owner = _current_owner(pair)
        require(owner is not None, "push_status_unavailable", 403)
        await _durable_pair(pair)
        require(_current_owner(pair) == owner, "push_status_unavailable", 403)

        def read(tx):
            widget = read_widget_consent_in_transaction(tx, pair)
            # Non-ActivityKit clients never even look up an Activity choice.
            activity = read_live_activity_choice(tx, pair)[:2] if client == "ios" else (False, 0)
            return (widget.enabled, widget.revision), activity

        widget, activity = await pair.persistence.async_in_transaction(read)
        require(_current_owner(pair) == owner, "push_status_unavailable", 403)
        watch = pair.domain.get(WATCH_MOMENT_OWNER)
        watch_moments = watch.read_status(pair) if client == "watchos" and type(watch) is WatchMomentOwner else None
        return {"contract_version": 1, "channels": _channels(client, widget, activity, watch_moments)}
    finally:
        pair.retire()  # Scrub only this ephemeral request capture, never the paired registration.
