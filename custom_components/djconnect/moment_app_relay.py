"""Core owner of bounded live Moment submissions and their original proof."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import time
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client_retirement import is_retired_runtime
from .const import CONF_API_BASE_URL, CONF_DJCONNECT_INSTALL_TOKEN, CONF_HA_INSTALL_ID, DEFAULT_API_BASE_URL, DOMAIN
from .domain.storage import STORE_KEY
from .native_pair_enrollment import KEY, NativePairEnrollment
from .push import app_moment_recipient_binding
from .push_alert_recovery import schedule_committed_alert
from .push_evidence import PushChannel, PushOutcome, PushRoute, log_push_evidence, ordinary_alert_route
from .request_auth import runtime_device_id
from .surface_push_contract import SurfacePushError
from .surface_push_relay import MAX_RESPONSE_BYTES, strict_response
from .watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentOwner, _dispatch_outcome

_MAX_ACTIVE = 32
_MAX_QUEUED = 128
_LOGGER = logging.getLogger(__name__)


def _event_hash(event):
    return hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _enrollment(authority, runtime, transport):
    origin, installation, bearer = transport
    return authority.current_enrollment(
        runtime.entry.entry_id, installation, origin, hashlib.sha256(bearer.encode()).hexdigest(),
    )


def _transport(runtime):
    entry = runtime.entry
    conf = {**entry.data, **entry.options}
    bearer = conf.get(CONF_DJCONNECT_INSTALL_TOKEN)
    install = conf.get(CONF_HA_INSTALL_ID)
    origin = conf.get(CONF_API_BASE_URL, DEFAULT_API_BASE_URL)
    if (not isinstance(bearer, str) or not re.fullmatch(r"djci_[A-Za-z0-9_-]{43}", bearer)
            or not isinstance(install, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", install)
            or not isinstance(origin, str) or not origin.isascii() or re.search(r"\s", origin)):
        return None
    try:
        url = urlsplit(origin)
    except ValueError:
        return None
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment):
        return None
    return origin.rstrip("/"), install, bearer


@dataclass(frozen=True, repr=False)
class _Pending:
    publication: object
    event: dict
    enrollment: object
    runtime: object
    device: str
    platform: str
    transport: tuple[str, str, str]
    verify_original: object


async def _moment_outcome(response, publication, transport_end):
    """Correlate the HTTP status with the shared Moment receipt before retrying."""
    unknown = (PushOutcome.UNKNOWN, None, None)
    if getattr(response, "status", None) not in (200, 202) or response.content_type != "application/json":
        return unknown
    raw = bytearray()
    async for chunk in response.content.iter_chunked(4096):
        if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
            return unknown
        raw.extend(chunk)
    try:
        receipt = strict_response(bytes(raw))
    except SurfacePushError:
        return unknown
    outcome, status, retry = _dispatch_outcome(receipt, publication, transport_end)
    if retry is not None and response.status == 202:
        return outcome, status, (retry, receipt["transport_expires_at_ms"])
    if retry is None and response.status == 200:
        return outcome, status, None
    return unknown


class AppMomentRelay:
    """Select the normal paired sender or an existing independently enrolled sender."""

    def __init__(self, hass):
        self.hass = hass
        self.pending = {}
        self._ordinary_pending = set()
        self._watch_pending = set()
        self._send_slots = asyncio.Semaphore(_MAX_ACTIVE)

    def _schedule(self, coroutine, route, release):
        """Keep bounded fan-out queued while earlier recipients are sending."""
        async def send():
            try:
                async with self._send_slots:
                    await coroutine
            finally:
                coroutine.close()
                release()

        background = getattr(self.hass, "async_create_background_task", None)
        if schedule_committed_alert(
            send(),
            getattr(self.hass, "async_create_task", None),
            (lambda work: background(work, "djconnect-moment-push")) if callable(background) else None,
        ):
            return
        coroutine.close()
        release()
        log_push_evidence(_LOGGER, PushChannel.MOMENTS, route, PushOutcome.WITHHELD)

    def publish(self, publication, verify_original):
        domain = self.hass.data.get(DOMAIN, {})
        authority = domain.get("app_moment_producer_authority")
        service = domain.get(KEY)
        storage = domain.get(STORE_KEY)
        watch = domain.get(WATCH_MOMENT_OWNER)
        mobile = authority is not None or type(service) is NativePairEnrollment
        if storage is None or (not mobile and type(watch) is not WatchMomentOwner):
            return
        for device in storage.household.devices.values():
            mobile_full = len(self.pending) + len(self._ordinary_pending) >= _MAX_QUEUED
            watch_available = type(watch) is WatchMomentOwner and len(self._watch_pending) < _MAX_QUEUED
            if device.linked_profile_id != publication.owner_profile_id:
                continue
            if device.client_type == "watchos":
                if not watch_available:
                    if type(watch) is WatchMomentOwner:
                        log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.WATCH_MOMENT_OWNED, PushOutcome.WITHHELD)
                    continue
            elif not mobile or device.client_type not in ("ios", "macos"):
                continue
            elif mobile_full:
                log_push_evidence(_LOGGER, PushChannel.MOMENTS, ordinary_alert_route(device.client_type), PushOutcome.WITHHELD)
                continue
            # Profile broadcasts have a known paired device ID. A runtime still
            # waiting on a setup code is only a match for inbound pairing.
            runtimes = [runtime for entry_id, runtime in domain.items()
                        if getattr(getattr(runtime, "entry", None), "entry_id", None) == entry_id
                        and not is_retired_runtime(runtime) and runtime_device_id(runtime) == device.device_id]
            if len(runtimes) == 1:
                runtime = runtimes[0]
                if device.client_type == "watchos":
                    work = (publication.event_id, device.device_id)
                    if work not in self._watch_pending:
                        self._watch_pending.add(work)
                        task = self._choose_watch_sender(watch, runtime, device.device_id, publication, verify_original)
                        self._schedule(task, PushRoute.WATCH_MOMENT_OWNED,
                                       lambda key=work: self._watch_pending.discard(key))
                elif type(service) is NativePairEnrollment:
                    work = (publication.event_id, device.device_id)
                    if work not in self._ordinary_pending:
                        self._ordinary_pending.add(work)
                        task = self._choose_alert_sender(publication, verify_original, authority, runtime, device, service)
                        self._schedule(task, ordinary_alert_route(device.client_type),
                                       lambda key=work: self._ordinary_pending.discard(key))
                elif authority is not None and device.client_type == "ios":
                    self._enqueue(publication, verify_original, authority, runtime, device)

    async def _choose_watch_sender(self, watch, runtime, device, publication, verify_original):
        def current():
            domain = self.hass.data.get(DOMAIN, {})
            return domain.get("app_moment_relay") is self and domain.get(WATCH_MOMENT_OWNER) is watch

        async def verify():
            return current() and await verify_original() is True and current()

        if current() and time.time_ns() // 1_000_000 < publication.expires_at_ms:
            result, provider_status = await watch.send_once(runtime, device, publication, verify)
        else:
            result, provider_status = PushOutcome.WITHHELD, None
        log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.WATCH_MOMENT_OWNED, result, provider_status)

    async def _choose_alert_sender(self, publication, verify_original, authority, runtime, device, service):
        client_type = device.client_type
        route = ordinary_alert_route(client_type)

        def current():
            domain = self.hass.data.get(DOMAIN, {})
            return domain.get("app_moment_relay") is self and domain.get(KEY) is service

        async def verify():
            return current() and await verify_original() is True and current()

        try:
            if (not current() or time.time_ns() // 1_000_000 >= publication.expires_at_ms
                    or getattr(service, "_ordinary_alert_consent", None) is None):
                log_push_evidence(_LOGGER, PushChannel.MOMENTS, route, PushOutcome.WITHHELD)
                return
            claimed = await service._ordinary_alert_consent.has_channel_claim(runtime, device.device_id, "dj_moments_v1")
            if not await verify():
                log_push_evidence(_LOGGER, PushChannel.MOMENTS, route, PushOutcome.WITHHELD)
                return
            if claimed:
                await service._paired_transport.restore_committed_alert_recipient(runtime, device.device_id, client_type)
                receipt = await service._portable_moments.send_once(
                    runtime, device.device_id, publication, verify, client_type=client_type,
                )
                log_push_evidence(_LOGGER, PushChannel.MOMENTS, route,
                                  receipt["state"], receipt["provider_status"])
            elif client_type == "ios" and authority is not None:
                self._enqueue(publication, verify_original, authority, runtime, device)
            else:
                log_push_evidence(_LOGGER, PushChannel.MOMENTS, route, PushOutcome.WITHHELD)
        except (SurfacePushError, OSError):
            # A claimed event never re-enters the older sender after uncertainty.
            log_push_evidence(_LOGGER, PushChannel.MOMENTS, route,
                              PushOutcome.UNKNOWN)
            return

    def _enqueue(self, publication, verify_original, authority, runtime, device):
        binding = app_moment_recipient_binding(self.hass, runtime, device.device_id, device.client_type,
                                              owner_profile_id=publication.owner_profile_id)
        transport = _transport(runtime)
        if binding is None or transport is None:
            log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.RELAY_IOS, PushOutcome.WITHHELD)
            return
        enrollment = _enrollment(authority, runtime, transport)
        if enrollment is None:
            log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.RELAY_IOS, PushOutcome.WITHHELD)
            return
        event = publication.envelope(ha_install_id=transport[1], ha_user_hash=binding, device_id=device.device_id)
        digest = _event_hash(event)
        if digest in self.pending:
            log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.RELAY_IOS, PushOutcome.WITHHELD)
            return
        pending = _Pending(publication, event, enrollment, runtime, device.device_id,
                           device.client_type, transport, verify_original)
        self.pending[digest] = pending
        self._schedule(self._send(digest, pending, authority), PushRoute.RELAY_IOS,
                       lambda: self.pending.pop(digest, None))

    def _recipient_is_current(self, digest, pending, authority):
        domain = self.hass.data.get(DOMAIN, {})
        return (self.pending.get(digest) is pending
                and domain.get("app_moment_relay") is self
                and domain.get("app_moment_producer_authority") is authority
                and _transport(pending.runtime) == pending.transport
                and _enrollment(authority, pending.runtime, pending.transport) is pending.enrollment
                and app_moment_recipient_binding(
                    self.hass, pending.runtime, pending.device, pending.platform,
                    owner_profile_id=pending.publication.owner_profile_id,
                ) == pending.event["ha_user_hash"])

    async def _send(self, digest, pending, authority):
        try:
            origin, _install, bearer = pending.transport
            loop = asyncio.get_running_loop()
            timeout_at = loop.time() + 25
            transport_end = pending.publication.expires_at_ms
            outcome, status = PushOutcome.WITHHELD, None
            for attempt in range(3):
                if (not self._recipient_is_current(digest, pending, authority)
                        or not await pending.verify_original()
                        or not self._recipient_is_current(digest, pending, authority)):
                    break
                remaining = min((transport_end - time.time_ns() // 1_000_000) / 1000, timeout_at - loop.time())
                if remaining <= 0:
                    break
                async with async_get_clientsession(self.hass).post(
                    origin + "/v1/push/moments/" + pending.platform, json=pending.event,
                    headers={"Authorization": "Bearer " + bearer}, allow_redirects=False,
                    timeout=ClientTimeout(total=remaining),
                ) as response:
                    outcome, status, retry = await _moment_outcome(response, pending.publication, transport_end)
                if retry is None or attempt == 2:
                    break
                retry_at, transport_end = retry
                delay = max(0, retry_at - time.time_ns() // 1_000_000) / 1000
                if loop.time() + delay >= timeout_at or not self._recipient_is_current(digest, pending, authority):
                    break
                await asyncio.sleep(delay)
                if time.time_ns() // 1_000_000 < retry_at:
                    break
            log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.RELAY_IOS, outcome, status)
        except (ClientError, OSError, TimeoutError):
            log_push_evidence(_LOGGER, PushChannel.MOMENTS, PushRoute.RELAY_IOS, PushOutcome.UNKNOWN)

    async def sign_original(self, authority, enrollment, event, challenge, action, deadline_ms):
        """Called by the enrolled authority on the original Core process."""
        digest = _event_hash(event)
        pending = self.pending.get(digest)
        if (pending is None or enrollment is not pending.enrollment
                or pending.event != event or not self._recipient_is_current(digest, pending, authority)):
            raise PermissionError("Moment publication unavailable")

        async def verify():
            return (self._recipient_is_current(digest, pending, authority)
                    and await pending.verify_original()
                    and self._recipient_is_current(digest, pending, authority))

        return await pending.publication.sign_core_challenge(
            audience=enrollment.audience, challenge=challenge, action=action, deadline_ms=deadline_ms,
            ha_install_id=event["ha_install_id"], ha_user_hash=event["ha_user_hash"], device_id=event["device_id"],
            verify_current=verify, sign=enrollment.sign,
        )
