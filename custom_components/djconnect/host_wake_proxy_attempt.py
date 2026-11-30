"""One actual pre-body paired lifetime and its original warm display parent.

This capture is necessary currentness, not native/clock/operator admission.
There are no restored-parent, caller-context or boolean qualification ports.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from fractions import Fraction
from math import floor
import time
from typing import TYPE_CHECKING, Literal
import weakref

from .direct_rich_pair import capture_pair
from .direct_rich_runtime import KEY, DirectRichService, _binding
from . import host_wake_api_wire as api
from .direct_rich_wire import HASH, RichError, canonical, digest, one_header, original_uuid, require
from .host_wake_proxy_wire import decode_json, decoded_base64, request_sha256, validate

if TYPE_CHECKING:
    from .direct_rich_context import DirectRichContext
    from .direct_rich_pair import DirectRichPair
    from .direct_rich_runtime import _Purpose
    from .direct_rich_store import RichOriginal


class HostWakeAttempt:
    """Capture before body awaits; bind body-only coordinates exactly once."""

    def __init__(self, hass, headers):
        self.closed = False
        self.dependents = weakref.WeakSet()
        self.parent = self.context = self.request = None
        self.pair = None
        self.wall = time.time()
        self.mono = self.last_mono = time.monotonic()
        self.last_wall = self.wall
        self.task = asyncio.current_task()
        self.service = hass.data.get("djconnect", {}).get(KEY)
        try:
            require(type(self.service) is DirectRichService, "rich_unavailable", 503)
            require(self.task is not None, "rich_unavailable", 503)
            self.pair = capture_pair(hass, headers,
                device_id=one_header(headers, "X-DJConnect-Device-ID"),
                client_type=one_header(headers, "X-DJConnect-Client-Type"))
            self.pair.on_retire = self.close
            require(self.pair.client_type == "ios", "unauthorized", 401)
            self.check()
            self.task.add_done_callback(self._finished)
        except BaseException:
            self.close()
            raise

    def _finished(self, task):
        if task is self.task:
            self.close()  # Original request custody, even after a helper returned.

    def close(self):
        """Release only this request's pair/graphs, never withdraw its parent."""
        if self.closed:
            return
        self.closed = True
        if self.task is not None:
            self.task.remove_done_callback(self._finished)
        for dependent in tuple(self.dependents):
            dependent.close()
        self.dependents.clear()
        if self.pair is not None:
            self.pair.retire()
        self.pair = self.parent = self.context = self.request = self.task = self.service = None

    def check(self):
        try:
            require(asyncio.current_task() is self.task, "rich_unavailable", 503)
            return self._original_current()
        except BaseException:
            self.close()
            raise

    def storage_current(self, original_task):
        """Owned SQL finalize callback may run in the provider's guard task.

        It must still inspect THIS original inbound task, never adopt the
        provider task as its owner or acquire another deadline/pair/context.
        """
        try:
            require(original_task is self.task, "rich_unavailable", 503)
            return self._original_current()
        except BaseException:
            self.close()
            raise

    def _original_current(self):
        try:
            require(not self.closed and self.task is not None
                and not self.task.cancelling() and not self.task.done(), "rich_unavailable", 503)
            self.service._current()
            require(self.pair.current(), "unauthorized", 401)
            mono, wall = time.monotonic(), time.time()
            require(mono >= self.last_mono and wall >= self.last_wall
                and Fraction(mono) - Fraction(self.mono) < 30
                and Fraction(wall) - Fraction(self.wall) < 30, "rich_unavailable", 503)
            self.last_mono, self.last_wall = mono, wall
            if self.parent is not None:
                require(self.service.purposes.get(self.parent.original.purpose_id) is self.parent
                    and self.parent.context is self.context and self.parent.issued
                    and self.service._purpose_current(self.parent), "rich_not_allowed", 403)
                self.context._inspect()  # SAME original context; no new owner/source.
            return min(30 - (mono - self.mono), 30 - (wall - self.wall))
        except BaseException:
            self.close()  # A later equal-looking pair/service cannot revive this request.
            raise

    def check_body_budget(self):
        try:
            self.check()
            require(Fraction(time.monotonic()) - Fraction(self.mono) < 10
                and Fraction(time.time()) - Fraction(self.wall) < 10, "rich_unavailable", 503)
        except BaseException:
            self.close()
            raise

    def bind_parent(self, operation, payload):
        """Positive path only, after decode and before child SQL/API/latch.

        Negative/history operations must use their separate paired authority;
        this method cannot restore them by acquiring a positive parent.
        """
        self.check_body_budget()
        validate(operation, payload)
        require(self.request is None, "rich_not_allowed", 403)
        require(payload["device_id"] == self.pair.device_id
            and payload["client_type"] == self.pair.client_type, "unauthorized", 401)
        parent = self.service.purposes.get(payload["purpose_id"])
        require(parent is not None and parent.context is not None and parent.issued
            and self.service._purpose_current(parent), "rich_not_allowed", 403)
        context = parent.context
        context._inspect()
        scope, ownership = _binding(self.pair, context.owner, payload["session_id"], payload["surface"])
        original = parent.original
        require(self.service.scopes.get(scope) is parent
            and (original.owner_hash, original.device_hash, original.entry_hash,
                original.pair_hash, original.session_hash, original.surface) == ownership
            and original.operation_id != payload["operation_id"], "rich_not_allowed", 403)
        self.parent, self.context = parent, context
        # Only immutable nonsecret public request coordinates are retained here.
        self.request = tuple(payload[k] for k in ("device_id", "client_type", "session_id",
            "surface", "purpose_id", "operation_id"))
        self.check()
        return parent

    async def wait(self, work):
        """One remaining original budget; no await can refresh the lifetime."""
        remaining = self.check()
        try:
            async with asyncio.timeout(remaining):
                result = await work()
            self.check()
            return result
        except asyncio.CancelledError:
            self.close()
            raise
        except Exception:
            self.close()
            raise RichError("rich_unavailable", 503) from None

ROLE_OWNER_BINDINGS = (
    "owner_binding", "device_binding", "source_binding", "paired_subject_binding_sha256",
)


def role_owner_bindings(pair: DirectRichPair, original: RichOriginal, context: DirectRichContext) -> dict:
    """Use only the owning pair, Session and source captures."""
    return {
        "owner_binding": original.owner_hash,
        "device_binding": original.device_hash,
        "source_binding": digest(["DJC-DIRECT-RICH-SOURCE-V1", dict(context.source)]),
        "paired_subject_binding_sha256": digest(["DJC-DIRECT-RICH-PAIRED-SUBJECT-V1",
            pair.acknowledgement.instance_id, pair.acknowledgement.auth_generation,
            pair.entry.entry_id, pair.device_id, pair.client_type]),
    }


def role_resolve_request(
    prepare: dict, pair: DirectRichPair, original: RichOriginal, context: DirectRichContext,
) -> dict:
    """Build the existing private role lookup from the owning Core captures."""
    scope = {key: prepare[key] for key in ("platform", "apns_environment", "native_key_id_b64")}
    scope["target"] = dict(prepare["target"])
    scope.update(role_owner_bindings(pair, original, context))
    return api.request("authorization/resolve", {"version": api.VERSION, "scope": scope})


def _parse(raw: bytes) -> tuple[str, dict]:
    value = decode_json(raw)
    require(type(value) is dict and value.keys() == {"contract_version", "handoff_id", "prepare"})
    require(type(value["contract_version"]) is int and value["contract_version"] == 1)
    handoff_id, prepare = value["handoff_id"], validate("prepare", value["prepare"])
    require(original_uuid(handoff_id) and handoff_id != prepare["operation_id"])
    require(prepare["surface"] == "live_activity")
    decoded_base64(prepare["native_key_id_b64"], 32, 32)
    return handoff_id, prepare


@dataclass(frozen=True, slots=True, repr=False)
class SignedHostSelection:
    """Data returned by the independent signed-installation custody owner."""

    host_bundle_id: str
    installation_id: str
    platform: Literal["ios", "ipados"]
    apns_environment: Literal["sandbox", "production"]
    artifact_sha256: str
    signed_environment_receipt_sha256: str


def _signed_host_binding(attempt: HostWakeAttempt, prepare: dict, selector) -> tuple[str, SignedHostSelection]:
    require(callable(selector), "rich_unavailable", 503)
    # Pass original ownership to the independent selector, without the client's candidate fields.
    try:
        value = selector(attempt)
    except Exception:
        raise RichError("rich_unavailable", 503) from None
    attempt.check()
    require(getattr(attempt.service, "host_wake_signed_host_selector", None) is selector
        and type(value) is SignedHostSelection,
        "rich_unavailable", 503)
    coordinates = (value.host_bundle_id, value.installation_id, value.platform, value.apns_environment)
    target = prepare["target"]
    require(coordinates == (target["host_bundle_id"], target["installation_id"], prepare["platform"],
        prepare["apns_environment"]), "rich_not_allowed", 403)
    evidence = value.artifact_sha256, value.signed_environment_receipt_sha256
    require(all(type(item) is str and HASH.fullmatch(item) for item in evidence), "rich_unavailable", 503)
    return digest(["DJC-HOST-WAKE-SIGNED-HOST-V1", *coordinates, *evidence]), value


def _intent_hash(handoff_id: str, prepare_hash: str, scope_hash: str, generation: str, host: str) -> str:
    return digest(["DJC-HOST-WAKE-PRE-PREPARE-INTENT-V1", handoff_id, prepare_hash, scope_hash, generation, host])


@dataclass(frozen=True, slots=True, repr=False)
class HostWakeConsentWitness:
    """Owning-Core data, usable only from a fresh fenced handoff inspection."""

    original: RichOriginal
    original_generation: str
    display_profile: str
    request_expires_at_ms: int
    handoff_id: str
    prepare_request_sha256: str
    role_scope_sha256: str
    intent_sha256: str
    signed_host: SignedHostSelection
    role_lookup: bytes


@dataclass(frozen=True, slots=True, repr=False)
class HostWakeHandoff:
    """Opaque correlation data with weak references to the original live owners."""

    handoff_id: str
    prepare_request_sha256: str
    role_scope_sha256: str
    intent_sha256: str
    signed_host_sha256: str
    _attempt: weakref.ReferenceType[HostWakeAttempt]
    _pair: weakref.ReferenceType[DirectRichPair]
    _parent: weakref.ReferenceType[_Purpose]
    _context: weakref.ReferenceType[DirectRichContext]
    _selector: weakref.ReferenceType

    def inspect(self, raw: bytes) -> bytes:
        """Recheck the same original request and return canonical role input data."""
        return self.inspect_current_consent(raw).role_lookup

    def inspect_current_consent(self, raw: bytes) -> HostWakeConsentWitness:
        """Read only the current original pair and parent from the owning task.

        The protected operator must re-read this witness at each effect. It
        carries neither an operator authorization nor a replacement lifetime.
        """
        attempt = self._attempt()
        require(attempt is not None, "rich_unavailable", 503)
        attempt.check()
        require(attempt.pair is self._pair() and attempt.parent is self._parent()
            and attempt.context is self._context(), "rich_not_allowed", 403)
        # Re-read the original body so the retained correlation never stores an SDK key identifier.
        handoff_id, prepare = _parse(raw)
        prepare_hash = request_sha256("prepare", prepare)
        require(handoff_id == self.handoff_id and prepare_hash == self.prepare_request_sha256,
            "rich_not_allowed", 403)
        selector = self._selector()
        require(selector is not None and getattr(attempt.service, "host_wake_signed_host_selector", None) is selector,
            "rich_unavailable", 503)
        signed_host, selection = _signed_host_binding(attempt, prepare, selector)
        parent = attempt.parent
        sent = role_resolve_request(prepare, attempt.pair, parent.original, attempt.context)
        scope_hash = digest(sent["scope"])
        require(signed_host == self.signed_host_sha256 and scope_hash == self.role_scope_sha256
            and self.intent_sha256 == _intent_hash(handoff_id, prepare_hash, scope_hash,
            parent.generation, signed_host), "rich_not_allowed", 403)
        role_lookup = canonical(sent)
        request_expires_at_ms = min(parent.original.expires_ms,
            floor((Fraction(attempt.wall) + 30) * 1000))
        attempt.check()
        require(Fraction(attempt.last_wall) * 1000 < request_expires_at_ms, "rich_unavailable", 503)
        return HostWakeConsentWitness(parent.original, parent.generation, parent.profile,
            request_expires_at_ms, handoff_id, prepare_hash, scope_hash,
            self.intent_sha256, selection, role_lookup)


def capture_handoff(attempt: HostWakeAttempt, raw: bytes) -> HostWakeHandoff:
    """Bind typed intent data without reserving a child or contacting the API."""
    require(type(attempt) is HostWakeAttempt, "rich_unavailable", 503)
    attempt.check_body_budget()
    handoff_id, prepare = _parse(raw)
    parent = attempt.bind_parent("prepare", prepare)
    selector = getattr(attempt.service, "host_wake_signed_host_selector", None)
    signed_host, _ = _signed_host_binding(attempt, prepare, selector)
    try:
        owner = weakref.ref(selector)
    except TypeError:
        raise RichError("rich_unavailable", 503) from None
    sent = role_resolve_request(prepare, attempt.pair, parent.original, attempt.context)
    prepare_hash, scope_hash = request_sha256("prepare", prepare), digest(sent["scope"])
    attempt.check()
    return HostWakeHandoff(handoff_id, prepare_hash, scope_hash,
        _intent_hash(handoff_id, prepare_hash, scope_hash, parent.generation, signed_host), signed_host,
        weakref.ref(attempt), weakref.ref(attempt.pair), weakref.ref(parent), weakref.ref(attempt.context), owner)
