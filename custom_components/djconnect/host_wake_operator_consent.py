"""Protected Core consent callback, with original-task-only disclosure."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import os
from weakref import WeakSet

from aiohttp import web
from cryptography.exceptions import UnsupportedAlgorithm
from homeassistant.components.http import HomeAssistantView

from . import host_wake_operator_consent_wire as wire
from .direct_rich_http import HEADERS
from .direct_rich_runtime import KEY, DirectRichService
from .direct_rich_wire import RichError, canonical, one_header, require
from .host_wake_api import _loaded
from .host_wake_proxy_attempt import HostWakeAttempt, capture_handoff
from .host_wake_proxy_wire import BODY_BYTES
from .native_widget_runtime import _read_config

_CONFIG_ENV = "DJCONNECT_HOST_WAKE_OPERATOR_CONSENT_FILE"
_MAX_OPEN = 32
_MAX_NONCES = 512


@dataclass(repr=False)
class _Challenge:
    value: dict
    digest: str
    receipt: asyncio.Future


@dataclass(eq=False, repr=False)
class _Pending:
    release_current: Callable | None
    event: asyncio.Event = field(default_factory=asyncio.Event)
    challenge: _Challenge | None = None
    authorization_id: str | None = None
    closed: bool = False

    def close(self):
        self.closed = True
        self.release_current = None
        self.event.set()
        if self.challenge is not None and not self.challenge.receipt.done():
            self.challenge.receipt.set_result(None)
        self.challenge = None


class OperatorConsentBroker:
    """Pass only verified request data into the parked original paired task."""

    def __init__(self, service, installation_id, api, core):
        self.service, self.installation_id, self.api, self.core = service, installation_id, api, core
        self.pending = {}
        self.nonces = {}
        self.originals = WeakSet()
        self.latest_wall_ms = wire.utc_ms()
        self.closed = False

    def _active(self):
        self.service._current()
        require(not self.closed and self.core is not None
            and self.service.host_wake_operator_consent is self, "rich_not_allowed", 403)

    def _now(self):
        now = wire.utc_ms()
        if now < self.latest_wall_ms:
            self.close()
            raise RichError("rich_not_allowed", 403)
        self.latest_wall_ms = now
        return now

    def close(self):
        self.closed = True
        self.api = self.core = None
        for pending in self.pending.values():
            pending.close()
        self.pending.clear()
        self.nonces.clear()
        self.originals.clear()

    def _owned_installation(self, attempt):
        self._active()
        attempt.check()
        require(attempt.service is self.service and _loaded(attempt.pair.entry)[2] == self.installation_id,
            "rich_not_allowed", 403)

    async def hold(self, attempt, raw):
        """Park the actual task while the selected custodian reads its original.

        The operator transport cannot start or restore this paired lifetime.
        Completing a read grants no operator authorization and leaves this
        original bounded task available for another fresh signed recheck.
        """
        require(type(attempt) is HostWakeAttempt, "rich_not_allowed", 403)
        self._owned_installation(attempt)
        handoff = capture_handoff(attempt, raw)
        require(len(self.pending) < _MAX_OPEN and handoff.handoff_id not in self.pending
            and attempt.parent not in self.originals, "rich_capacity", 409)
        self.originals.add(attempt.parent)
        original_task = attempt.task
        pending = _Pending(lambda: attempt.storage_current(original_task))
        self.pending[handoff.handoff_id] = pending
        attempt.dependents.add(pending)
        try:
            async with asyncio.timeout(attempt.check()):
                while not pending.closed:
                    await pending.event.wait()
                    pending.event.clear()
                    challenge = pending.challenge
                    if challenge is not None and not challenge.receipt.done():
                        try:
                            result = self._sign(attempt, handoff, raw, pending, challenge)
                        except RichError:
                            result = None
                        if not challenge.receipt.done():
                            challenge.receipt.set_result(result)
                    pending.challenge = None
        except TimeoutError:
            raise RichError("rich_unavailable", 503) from None
        finally:
            attempt.dependents.discard(pending)
            pending.close()
            if self.pending.get(handoff.handoff_id) is pending:
                del self.pending[handoff.handoff_id]

    def _sign(self, attempt, handoff, raw, pending, challenge):
        authorization_id = challenge.value["authorization_id"]
        require(pending.authorization_id is None or pending.authorization_id == authorization_id,
            "rich_not_allowed", 403)
        self._owned_installation(attempt)
        witness = handoff.inspect_current_consent(raw)
        output = wire.response(challenge.value, challenge.digest, witness, self._now(), self.core)
        self._owned_installation(attempt)
        now = self._now()
        require(handoff.inspect_current_consent(raw) == witness and
            now < witness.request_expires_at_ms, "rich_not_allowed", 403)
        wire.request_current(challenge.value, now)
        pending.authorization_id = authorization_id
        return output

    async def reply(self, raw, signature):
        self._active()
        value, request_digest = wire.authenticate(raw, signature, self.installation_id, self.api)
        now = self._now()
        wire.request_current(value, now)
        self.nonces = {nonce: cutoff for nonce, cutoff in self.nonces.items() if cutoff > now}
        nonce = value["nonce"]
        require(nonce not in self.nonces and len(self.nonces) < _MAX_NONCES, "rich_not_allowed", 403)
        # A signed attempt is consumed before lookup or awaiting the owner,
        # even if the request times out or the original is already gone.
        self.nonces[nonce] = value["expires_at_ms"]
        pending = self.pending.get(value["handoff_id"])
        require(pending is not None and not pending.closed and pending.challenge is None,
            "rich_not_allowed", 403)
        challenge = _Challenge(value, request_digest, asyncio.get_running_loop().create_future())
        pending.challenge = challenge
        pending.event.set()
        try:
            async with asyncio.timeout(min(5, (value["expires_at_ms"] - now) / 1000)):
                result = await asyncio.shield(challenge.receipt)
            self._active()
            wire.request_current(value, self._now())
            require(not pending.closed and pending.release_current is not None and result is not None,
                "rich_not_allowed", 403)
            pending.release_current()
            return result
        except TimeoutError:
            raise RichError("rich_not_allowed", 403) from None
        finally:
            if pending.challenge is challenge:
                pending.challenge = None
            if not challenge.receipt.done():
                challenge.receipt.cancel()


async def async_setup_operator_consent(hass):
    """Load independently enrolled keys once in actual owning HA setup."""
    path = os.environ.get(_CONFIG_ENV)
    service = hass.data.get("djconnect", {}).get(KEY)
    if not path or type(service) is not DirectRichService or service.host_wake_operator_consent is not None:
        return

    def load():
        return wire.load_keys(_read_config(path))

    try:
        installation_id, api, core = await hass.async_add_executor_job(load)
    except (OSError, RecursionError, ValueError, UnsupportedAlgorithm):
        return
    if not hass.is_stopping and not service.closed and service.host_wake_operator_consent is None:
        service.host_wake_operator_consent = OperatorConsentBroker(service, installation_id, api, core)


class OperatorConsentView(HomeAssistantView):
    """Inbound HTTPS callback authenticated by the exact operator signer."""

    name = "api:djconnect:host_wake_operator_consent"
    url = wire.PATH
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request):
        service = self.hass.data.get("djconnect", {}).get(KEY)
        try:
            require(type(service) is DirectRichService and service.host_wake_operator_consent is not None)
            require(request.raw_path == self.url and not any(header in request.headers for header in
                ("Origin", "Cookie", "Content-Encoding", "Authorization")))
            signature = one_header(request.headers, wire.REQUEST_SIGNATURE)
            require(one_header(request.headers, "Content-Type").lower() == "application/json")
            length = request.content_length
            require(length is None or 0 < length <= BODY_BYTES)
            raw = bytearray()
            async with asyncio.timeout(5):
                async for chunk in request.content.iter_chunked(1024):
                    raw.extend(chunk)
                    require(len(raw) <= BODY_BYTES)
            body, signed = await service.host_wake_operator_consent.reply(bytes(raw), signature)
            return web.Response(body=body, content_type="application/json",
                headers={**HEADERS, wire.RESPONSE_SIGNATURE: signed})
        except (RichError, TimeoutError, OSError):
            return web.Response(body=canonical({"success": False, "error": "rich_not_allowed"}),
                status=403, content_type="application/json", headers=HEADERS)
