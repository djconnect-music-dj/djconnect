"""Exact Core-to-private Watch enrollment adapter, absent from stock setup."""
from abc import ABC, abstractmethod
import asyncio
import re

from .direct_rich_wire import canonical, digest
from .watch_moment_first_key import ROLE, WatchMomentNativeAdmission, WatchMomentNativeAuthority, _nonce
from .watch_moment_owner import WatchMomentScope, _now_ms
from .watch_moment_pre_key_scope import WatchMomentPreKeyPin, WatchMomentPreKeySource

_AUDIENCE = "djconnect-watch-moment-private-actor-v1"
_DOMAIN = "DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1"
_MAX_WIRE = 16_384
_PROOF_KEYS = {"version", "operation_id", "key_id_b64", "attestation_b64"}
_STATUS_KEYS = {"version", "scope", "operation_id", "consent_generation", "first_key_transcript_sha256", "apple_key_sha256"}
_DIGEST = re.compile(r"[a-f0-9]{64}")


class WatchMomentProtectedEnrollmentPeer(ABC):
    """Protected operator-owned service, never an app URL, install bearer, or test signer."""

    @abstractmethod
    def current_admission(self, scope):
        """Locally verified current one-Watch evidence; no I/O."""

    @abstractmethod
    def issuer_is_current(self, pin, admission):
        """Trusted pre-key authority retained for this exact admission; no I/O."""

    @abstractmethod
    async def exchange(self, *, audience, role, action, request_sha256, body, admission, guard):
        """Submit once to the authenticated named private RPC with fresh body-bound proof.

        The operator's machine/admission adapter picks the fixed service, never
        from input. It owns timeout, no redirects and authenticate-at-dispatch;
        guard runs before the first send and after any awaited verification.
        Never log body/credential, infer success, or retry ambiguous operations.
        Return bounded parsed DATA only, not a local approval or SDK action.
        """


class WatchMomentEnrollmentPort(WatchMomentNativeAuthority, WatchMomentPreKeySource):
    def __init__(self, peer):
        if not isinstance(peer, WatchMomentProtectedEnrollmentPeer):
            raise TypeError("protected_watch_enrollment_peer_required")
        self._peer = peer

    def current_admission(self, scope):
        if type(scope) is not WatchMomentScope or scope.apns_environment not in {"sandbox", "production"}:
            return None
        current = self._peer.current_admission(scope)
        if type(current) is WatchMomentNativeAdmission and current.valid_for(scope, _now_ms()):
            return current
        return None

    def issuer_is_current(self, pin, admission):
        return (type(pin) is WatchMomentPreKeyPin and pin.installation == admission.scope.installation
                and pin.expires_at_ms > _now_ms()
                and self.current_admission(admission.scope) == admission
                and self._peer.issuer_is_current(pin, admission) is True)

    async def _exchange(self, action, body, admission, guard):
        def current():
            guard()
            if self.current_admission(admission.scope) != admission:
                raise PermissionError("watch_enrollment_admission_not_current")

        current()
        wire = canonical(body)
        if not 0 < len(wire) <= _MAX_WIRE:
            return None
        sha256 = digest([_DOMAIN, _AUDIENCE, ROLE, action, body])
        async with asyncio.timeout(8):
            current()
            reply = await self._peer.exchange(audience=_AUDIENCE, role=ROLE, action=action,
                                             request_sha256=sha256, body=wire, admission=admission, guard=current)
            current()
        return reply if type(reply) is dict else None

    async def challenge(self, admission, guard):
        return await self._exchange("native_challenge", None, admission, guard)

    async def register(self, admission, proof, guard):
        if type(proof) is not dict or set(proof) != _PROOF_KEYS or type(proof["version"]) is not int or proof["version"] != 1:
            return None
        return await self._exchange("native_register", proof, admission, guard)

    async def status(self, admission, query, guard):
        if (type(query) is not dict or set(query) != _STATUS_KEYS or type(query["version"]) is not int
                or query["version"] != 1 or query["scope"] != ROLE or query["consent_generation"] != admission.consent_generation
                or any(type(query[k]) is not str or _DIGEST.fullmatch(query[k]) is None
                       for k in ("first_key_transcript_sha256", "apple_key_sha256"))):
            return None
        return await self._exchange("native_status", query, admission, guard)

    async def read_scope_seal(self, admission, nonce, guard):
        if not _nonce(nonce):
            return None
        return await self._exchange("pre_key_scope", nonce, admission, guard)
