"""Protected Core consent callback, with original-task-only disclosure."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import os
from weakref import WeakKeyDictionary, WeakSet

import aiohttp
from aiohttp import web
from cryptography.exceptions import UnsupportedAlgorithm
from homeassistant.components.http import HomeAssistantView

from . import host_wake_api_wire as api
from . import host_wake_operator_consent_wire as wire
from . import host_wake_target_wire as target
from .direct_rich_http import HEADERS
from .direct_rich_runtime import KEY, DirectRichService
from .direct_rich_wire import RichError, canonical, digest, one_header, require
from .host_wake_api import HostWakeApiChannel, _loaded
from .host_wake_proxy_attempt import HostWakeAttempt, _signed_host_binding, capture_handoff
from .host_wake_proxy_wire import BODY_BYTES, decode_json, request_sha256
from .native_widget_runtime import _read_config

_CONFIG_ENV = "DJCONNECT_HOST_WAKE_OPERATOR_CONSENT_FILE"
_MAX_OPEN = 32
_MAX_NONCES = 512
_PROBE_DELAYS = (0.25, 0.75, 1.5, 3, 6)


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


@dataclass(repr=False)
class _Dispatch:
    scope: tuple
    current: Callable
    deadline: int
    used: bool = False


class OperatorConsentBroker:
    """Pass only verified request data into the parked original paired task."""

    def __init__(self, service, installation_id, api, core, intake_origin=None):
        self.service, self.installation_id, self.api, self.core = service, installation_id, api, core
        self.intake_origin = intake_origin
        self.pending = {}
        self.dispatches = {}
        self.nonces = {}
        self.originals = WeakSet()
        self.ready = WeakKeyDictionary()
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
        self.dispatches.clear()
        self.nonces.clear()
        # Marked originals must stay closed to ordinary prepare even if
        # only this broker is retired while their display purposes survive.
        self.ready.clear()

    def _owned_installation(self, attempt):
        self._active()
        attempt.check()
        require(attempt.service is self.service and _loaded(attempt.pair.entry)[2] == self.installation_id,
            "rich_not_allowed", 403)

    async def hold(self, attempt, raw, *, notify=False):
        """Park the actual task while the selected custodian reads its original.

        The operator transport cannot start or restore this paired lifetime.
        Completing a read grants no operator authorization and leaves this
        original bounded task available for another fresh signed recheck.
        """
        require(type(attempt) is HostWakeAttempt, "rich_not_allowed", 403)
        self._owned_installation(attempt)
        require(not notify or self.intake_origin is not None, "rich_unavailable", 503)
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
                if notify:
                    witness = handoff.inspect_current_consent(raw)
                    pending.authorization_id = await self._notify(attempt, witness)
                    require(handoff.inspect_current_consent(raw) == witness, "rich_unavailable", 503)
                return await self._park(attempt, handoff, raw, pending, notify=notify)
        except TimeoutError:
            raise RichError("rich_unavailable", 503) from None
        finally:
            attempt.dependents.discard(pending)
            pending.close()
            if self.pending.get(handoff.handoff_id) is pending:
                del self.pending[handoff.handoff_id]

    async def _park(self, attempt, handoff, raw, pending, *, notify):
        loop = asyncio.get_running_loop()
        remaining = iter(_PROBE_DELAYS)
        next_probe = None
        while not pending.closed:
            try:
                async with asyncio.timeout_at(next_probe):
                    await pending.event.wait()
            except TimeoutError:
                witness = handoff.inspect_current_consent(raw)
                if await self._resolved(attempt, witness, pending.authorization_id):
                    require(handoff.inspect_current_consent(raw) == witness, "rich_unavailable", 503)
                    self.ready[attempt.parent] = (handoff, pending.authorization_id)
                    return self._reply_state(handoff, "role_ready")
                delay = next(remaining, None)
                if delay is None:
                    return self._reply_state(handoff, "pending")
                next_probe = loop.time() + delay
                continue
            pending.event.clear()
            challenge = pending.challenge
            if challenge is not None and not challenge.receipt.done():
                try:
                    result = self._sign(attempt, handoff, raw, pending, challenge)
                except RichError:
                    result = None
                if not challenge.receipt.done():
                    challenge.receipt.set_result(result)
                if result and notify and next_probe is None:
                    next_probe = loop.time() + next(remaining)
            pending.challenge = None
        raise RichError("rich_unavailable", 503)

    @staticmethod
    def _reply_state(handoff, state):
        return canonical({"contract_version": 1, "handoff_id": handoff.handoff_id,
            "prepare_request_sha256": handoff.prepare_request_sha256, "state": state})

    async def _notify(self, attempt, witness):
        sent, raw, signature = wire.intent(witness, self.installation_id, self._now(), self.core)
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False, auto_decompress=False) as session:
            self._owned_installation(attempt)
            async with session.post(self.intake_origin + wire.INTAKE_PATH, data=raw,
                    headers={"Content-Type": "application/json", "Accept-Encoding": "identity",
                             wire.RESPONSE_SIGNATURE: signature},
                    allow_redirects=False, timeout=aiohttp.ClientTimeout(total=min(attempt.check(), 5))) as reply:
                self._owned_installation(attempt)
                require(reply.status == 202 and one_header(reply.headers, "Content-Type").lower() in
                    {"application/json", "application/json; charset=utf-8"}
                    and "Content-Encoding" not in reply.headers, "rich_unavailable", 503)
                signed = one_header(reply.headers, wire.REQUEST_SIGNATURE)
                received = bytearray()
                async for chunk in reply.content.iter_chunked(1024):
                    self._owned_installation(attempt)
                    received.extend(chunk)
                    require(len(received) <= BODY_BYTES, "rich_unavailable", 503)
                return wire.verify_ack(bytes(received), signed, sent, sha256(raw).hexdigest(),
                    self._now(), self.api)

    async def _resolved(self, attempt, witness, authorization_id):
        # The existing central API checks an independently live role and native
        # policy/key. A queued notification or our own signed receipt cannot.
        channel = HostWakeApiChannel(attempt)
        async with asyncio.timeout(min(attempt.check(), 2)):
            status, received = await channel.post("authorization/resolve", witness.role_lookup)
        self._owned_installation(attempt)
        value = decode_json(received)
        if status != 200:
            error = api.error(status, value)
            require(status == 503 and error["error"] == "host_wake_authorization_unavailable",
                "rich_unavailable", 503)
            return False
        role = api.resolved(value, decode_json(witness.role_lookup))
        now = self._now()
        require(role["authorization_id"] == authorization_id and
            role["original_authorization_issued_at_ms"] <= now < role["original_authorization_expires_at_ms"],
            "rich_not_allowed", 403)
        return True

    def preparation_authorization(self, attempt, payload):
        """Hold-managed parents only permit the exact independently ready prepare."""
        if attempt.parent not in self.originals:
            return None
        self._owned_installation(attempt)
        ready = self.ready.get(attempt.parent)
        require(ready is not None, "rich_not_allowed", 403)
        handoff, authorization_id = ready
        require(handoff.prepare_request_sha256 == request_sha256("prepare", payload),
            "rich_not_allowed", 403)
        selected = handoff._selector()
        require(selected is not None and selected is self.service.host_wake_signed_host_selector,
            "rich_not_allowed", 403)
        signed_host, _ = _signed_host_binding(attempt, payload, selected)
        require(signed_host == handoff.signed_host_sha256, "rich_not_allowed", 403)
        return authorization_id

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

    def _claim_nonce(self, value, now):
        self.nonces = {nonce: cutoff for nonce, cutoff in self.nonces.items() if cutoff > now}
        nonce = value["nonce"]
        require(nonce not in self.nonces and len(self.nonces) < _MAX_NONCES, "rich_not_allowed", 403)
        self.nonces[nonce] = value["expires_at_ms"]

    @contextmanager
    def hold_dispatch(self, attempt, child, sent):
        """Keep the already claimed Broadcast operation available during its API call."""
        from .host_wake_events import _BroadcastAttempt

        require(type(attempt) is _BroadcastAttempt and child is attempt.watch.child,
            "rich_not_allowed", 403)
        self._owned_installation(attempt)
        operation = sent["operation_id"]
        require(operation == attempt.event.operation and child.pending is attempt.task
            and sent["purpose_id"] == child._private_purpose and len(self.dispatches) < _MAX_OPEN
            and operation not in self.dispatches, "rich_not_allowed", 403)
        original, role, task = child._original, child._role, attempt.task
        original_hash, request_hash = digest(original), target.request_hash("wake", sent)

        def current():
            self._active()
            require(child.pending is task and child._original is original and child._role is role
                and attempt.pair is not None and _loaded(attempt.pair.entry)[2] == self.installation_id,
                "rich_not_allowed", 403)
            checked_at = self._now()
            remaining = attempt.storage_current(task)
            child.storage_current()
            return checked_at + int(remaining * 1000)

        pending = _Dispatch((role["authorization_id"], original["core_purpose_id"],
            original_hash, operation, request_hash), current,
            min(original["original_wake_expires_at_ms"], original["original_display_expires_at_ms"]))
        current()
        self.dispatches[operation] = pending
        try:
            yield
        finally:
            if self.dispatches.get(operation) is pending:
                del self.dispatches[operation]

    async def dispatch_reply(self, raw, signature):
        self._active()
        value, request_digest = wire.authenticate_dispatch(raw, signature, self.installation_id, self.api)
        now = self._now()
        wire.dispatch_current(value, now)
        self._claim_nonce(value, now)
        pending = self.dispatches.get(value["operation_id"])
        require(pending is not None and not pending.used and
            tuple(value[name] for name in wire._DISPATCH_SCOPE) == pending.scope, "rich_not_allowed", 403)
        pending.used = True
        cutoff = min(value["expires_at_ms"], pending.deadline, pending.current())
        signed = wire.dispatch_response(value, request_digest, self._now(), cutoff, self.core)
        require(self._now() < min(cutoff, pending.current()), "rich_not_allowed", 403)
        return signed

    async def reply(self, raw, signature):
        self._active()
        value, request_digest = wire.authenticate(raw, signature, self.installation_id, self.api)
        now = self._now()
        wire.request_current(value, now)
        # A signed attempt is consumed before lookup or awaiting the owner,
        # even if the request times out or the original is already gone.
        self._claim_nonce(value, now)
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
        installation_id, api, core, intake_origin = await hass.async_add_executor_job(load)
    except (OSError, RecursionError, ValueError, UnsupportedAlgorithm):
        return
    if not hass.is_stopping and not service.closed and service.host_wake_operator_consent is None:
        service.host_wake_operator_consent = OperatorConsentBroker(service, installation_id, api, core, intake_origin)


class OperatorConsentView(HomeAssistantView):
    """Inbound HTTPS callback authenticated by the exact operator signer."""

    name = "api:djconnect:host_wake_operator_consent"
    url = wire.PATH
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def _reply(self, broker, raw, signature):
        return await broker.reply(raw, signature)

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
            body, signed = await self._reply(service.host_wake_operator_consent, bytes(raw), signature)
            return web.Response(body=body, content_type="application/json",
                headers={**HEADERS, wire.RESPONSE_SIGNATURE: signed})
        except (RichError, TimeoutError, OSError):
            return web.Response(body=canonical({"success": False, "error": "rich_not_allowed"}),
                status=403, content_type="application/json", headers=HEADERS)


class OperatorDispatchConsentView(OperatorConsentView):
    name = "api:djconnect:host_wake_operator_dispatch_consent"
    url = wire.DISPATCH_PATH

    async def _reply(self, broker, raw, signature):
        return await broker.dispatch_reply(raw, signature)
