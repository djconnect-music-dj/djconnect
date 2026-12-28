"""Read-only availability of the production ordinary Live Activity authority."""

import asyncio
import logging

import aiohttp

from .const import DEFAULT_API_BASE_URL
from .direct_rich_context import capture_context
from .direct_rich_wire import IDENTIFIER, RichError, one_header
from .host_wake_api import _loaded
from .host_wake_proxy_wire import decode_json
from .native_live_activity_consent import live_activity_consent_generation
from .native_pair_enrollment import _durable_pair
from .profile_observation import CommittedSourceObservation
from .surface_push_contract import SurfacePushError, require

_AUTHORITY_ROUTE = "/v1/push/host-app-wake/enrollment/readiness"
_DIRECT_ACTIVITY_READINESS = "/v1/push/live-activity/ordinary/readiness"
_MAXIMUM_REPLY = 512
_UNAVAILABLE = "native_live_activity_readiness_unavailable"
_LOGGER = logging.getLogger(__name__)


class _DiagnosticCacheChanged(Exception):
    """Retry a read only after proving the exact recorded pair's cache successor."""


def _readiness_attempt(context):
    # Session availability grants no frame. Pin the original committed source
    # across cached Profile reads only. A write, even of identical values,
    # invalidates it. The separate rich frame still requires its exact snapshot.
    attempt = context.attempt(session_only=True)
    snapshot = attempt.snapshot
    return attempt, CommittedSourceObservation(snapshot, snapshot.owner.source_revision)


async def _authority_readiness(entry, *, platform, apns_environment, current, transport_operation_id=None):
    """Ask the authenticated production authority, without a key or enrollment operation."""
    selected = _loaded(entry)
    origin, credential, installation = selected
    require(origin == DEFAULT_API_BASE_URL, _UNAVAILABLE, 503)
    route = _AUTHORITY_ROUTE
    params = {"platform": platform, "apns_environment": apns_environment}
    expected = {"contract_version": 1, "ready": True, "installation_id": installation, **params}
    version_key = "contract_version"
    if transport_operation_id is not None:
        route = _DIRECT_ACTIVITY_READINESS
        params["transport_operation_id"] = transport_operation_id
        version_key = "version"
        del expected["contract_version"]
        expected.update(version=1, token_role="live_activity_update", terminal_end_only=True)

    def guard():
        require(current() and _loaded(entry) == selected, _UNAVAILABLE, 503)

    guard()
    lane = "live_activity_target" if transport_operation_id is not None else "host_wake"
    phase = "transport"
    relay_status = None
    try:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False
        ) as transport:
            async with transport.get(
                origin + route,
                params=params,
                headers={"Authorization": "Bearer " + credential, "Cache-Control": "no-store",
                         "Accept-Encoding": "identity"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                relay_status = response.status
                phase = "owner_readback"
                guard()
                phase = "relay_headers"
                media = response.headers.getall("Content-Type", [])
                cache = response.headers.getall("Cache-Control", [])
                require(
                    response.status == 200 and len(media) == 1
                    and media[0].lower().replace(" ", "") in {"application/json", "application/json;charset=utf-8"}
                    and cache == ["no-store"] and "Content-Encoding" not in response.headers,
                    _UNAVAILABLE, 503,
                )
                phase = "relay_body"
                raw = bytearray()
                async for chunk in response.content.iter_chunked(_MAXIMUM_REPLY):
                    guard()
                    raw.extend(chunk)
                    require(len(raw) <= _MAXIMUM_REPLY, _UNAVAILABLE, 503)
                guard()
        phase = "relay_contract"
        value = decode_json(bytes(raw))
        require(
            type(value) is dict and value == expected and type(value[version_key]) is int
            and value["ready"] is True and (transport_operation_id is None or value["terminal_end_only"] is True),
            _UNAVAILABLE, 503,
        )
        phase = "owner_readback"
        guard()
        return selected
    except (aiohttp.ClientError, RichError, SurfacePushError, TimeoutError) as error:
        _LOGGER.debug(
            "Native push readiness failed lane=%s phase=%s relay_http_status=%s error_type=%s",
            lane, phase, relay_status, type(error).__name__,
        )
        require(False, _UNAVAILABLE, 503)


async def read_live_activity_readiness(hass, headers, *, session_id, platform, apns_environment, service_current,
        neutral=None, transport_operation_id=None, consent_revision=None):
    require(
        type(session_id) is str and IDENTIFIER.fullmatch(session_id)
        and type(platform) is str and platform in {"ios", "ipados"}
        and type(apns_environment) is str and apns_environment in {"sandbox", "production"},
        "invalid_request",
    )
    if neutral is not None:
        require(type(transport_operation_id) is str and IDENTIFIER.fullmatch(transport_operation_id)
            and type(consent_revision) is int and consent_revision > 0, "invalid_request")
    client_type = one_header(headers, "X-DJConnect-Client-Type")
    require(client_type == "ios", "native_live_activity_platform_unsupported", 403)
    context = capture_context(
        hass, headers, device_id=one_header(headers, "X-DJConnect-Device-ID"),
        client_type=client_type, session_id=session_id, activity=True, session_only=True,
    )
    try:
        attempt, profile_snapshot = _readiness_attempt(context)
        pair = context.pair
        task = asyncio.current_task()

        def current():
            return (task is not None and not task.cancelling() and service_current()
                    and attempt.session_current(source=profile_snapshot))

        pair_device = pair.device_id
        original_profile = profile_snapshot
        active = attempt.active
        owner_source = (context.relation, context.source, context.provider_generation)
        provider, provider_entry = context.provider, context.provider_entry
        provider_options, provider_data = context.provider_options, context.provider_data
        provider_is_receiver = context.provider_entry is pair.entry

        def recapture():
            nonlocal context, attempt, profile_snapshot
            require(original_profile.current(), _UNAVAILABLE, 503)
            successor = capture_context(hass, headers, device_id=pair_device, client_type=client_type,
                                        session_id=session_id, activity=True, session_only=True)
            try:
                next_attempt, next_profile = _readiness_attempt(successor)
                require(next_attempt.active is active
                        and (successor.relation, successor.source, successor.provider_generation) == owner_source
                        and successor.provider is provider and successor.provider_entry is provider_entry
                        and successor.provider_options is provider_options
                        and (successor.provider_data is provider_data or provider_is_receiver), _UNAVAILABLE, 503)
            except BaseException:
                successor.retire()
                raise
            context.retire()
            context, attempt, profile_snapshot = successor, next_attempt, next_profile
            return successor.pair

        async def recheck_durable():
            successor = recapture()
            successor.activity_cache_continuity = True
            require(current(), _UNAVAILABLE, 503)
            await _durable_pair(successor)
            return successor

        require(current(), _UNAVAILABLE, 503)
        registration = pair.registration
        try:
            await _durable_pair(pair)
        except SurfacePushError as error:
            # Status polling can replace only the diagnostic cache while the
            # local config is being read. Recheck the same committed binding
            # once, before reading consent or contacting Relay.
            if (error.code not in {"native_install_credential_unavailable", "native_pair_changed"}
                    or registration.runtime.surface_pair_registration is registration
                    or not registration.current_widget_pair()):
                raise
            pair = await recheck_durable()

        def authority_current():
            if (registration is not None and registration.runtime.surface_pair_registration is not registration
                    and pair.registration is not None and pair.registration.current_widget_pair()):
                raise _DiagnosticCacheChanged
            return current()

        registration = pair.registration
        try:
            original = await live_activity_consent_generation(pair, service_current=authority_current)
        except _DiagnosticCacheChanged:
            # The failed read granted no authority. Recheck the committed consent
            # on the proven cache-only successor before any Relay readiness read.
            pair = await recheck_durable()
            original = await live_activity_consent_generation(pair, service_current=current)
        if neutral is not None:
            require(original.revision == consent_revision, "native_live_activity_consent_required", 403)

        for remaining in (1, 0):
            if neutral is not None:
                resolved = await neutral.custody.credential_for_status_read(pair, recapture)
                pair = context.pair
            # Only this request's read handle survives recorded diagnostic
            # writes during evidence, the final journal read and consent checks.
            # Consent generation, durable pair, owner and expiry stay pinned.
            pair.activity_cache_continuity = True
            require(current(), _UNAVAILABLE, 503)
            if neutral is not None:
                await live_activity_consent_generation(pair, service_current=current, expected=original)
                _, evidence_expires, neutral_current = await neutral.direct_activity_evidence(
                    pair, transport_operation_id, apns_environment, resolved=resolved)
                await neutral_current()
            registration = pair.runtime.surface_pair_registration
            try:
                selected = await _authority_readiness(
                    pair.entry, platform=platform, apns_environment=apns_environment, current=authority_current,
                    transport_operation_id=transport_operation_id,
                )
                require(authority_current(), _UNAVAILABLE, 503)
            except _DiagnosticCacheChanged:
                require(remaining > 0, _UNAVAILABLE, 503)
                pair = await recheck_durable()
                await live_activity_consent_generation(pair, service_current=current, expected=original)
                continue
            break
        if neutral is not None:
            await neutral_current()
        await _durable_pair(pair)
        await live_activity_consent_generation(pair, service_current=current, expected=original)
        require(current() and _loaded(pair.entry) == selected, _UNAVAILABLE, 503)
        result = {
            "contract_version": 1, "ready": True, "session_id": session_id,
            "platform": platform, "apns_environment": apns_environment,
        }
        if neutral is not None:
            require(neutral._wall_ms() < evidence_expires, _UNAVAILABLE, 503)
            result.update(installation_id=selected[2], consent_revision=consent_revision,
                token_role="live_activity_update", terminal_end_only=True)
        return result
    finally:
        context.retire()
