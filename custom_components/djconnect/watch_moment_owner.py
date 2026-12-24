"""Private Core composition for genuine native Watch DJ Moments.

Nothing installs this authority. Its named private owner is responsible for a
restore-fenced Watch first key, paired recipient/ordinary APNs registration,
and durable consent/claims. No bearer, Widget grant, or iPhone app crosses
this port. A missing authority never selects a legacy sender.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
import re
import time

from .const import DOMAIN
from .direct_rich_pair import capture_committed_watch_moment_pair
from .direct_rich_wire import RichError
from .domain import ProfilePrivacyMode
from .domain.device.models import DevicePairingState
from .domain.errors import ResolverError
from .domain.storage import STORE_KEY
from .native_pair_enrollment import _durable_pair
from .profile_privacy import resolve_profile_privacy_policy
from .push import _registration_id, _status_for
from .push_evidence import PushOutcome, confirmed_push_outcome
from .surface_push_contract import SurfacePushError
from .watch_preference_client import (
    EnrolledWatchReceiver,
    WatchPreferenceIntent,
    _request as _preference_request,
    read_watch_preference,
    update_watch_preference,
)

WATCH_MOMENT_OWNER = "watch_moment_owner"
WATCH_PUBLICATION_AUDIENCE = "djconnect-watch-moment-publication-v1"
_WIRE_VERSION = "djc-watch-moment/1"
_DIGEST = re.compile(r"[a-f0-9]{64}")
_PROFILE_BINDING = re.compile(r"[a-f0-9]{32}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_ID = re.compile(r"[A-Za-z0-9._~-]{1,160}")
_MAX_INT = (1 << 53) - 1
_PREFERENCE_RECEIPT_MISSING = "alert_consent_receipt"


def _now_ms():
    return time.time_ns() // 1_000_000


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


@dataclass(frozen=True, repr=False)
class WatchMomentScope:
    """Token-free exact Core identity compared by the qualified owner."""

    installation: str
    device: str
    pair_binding: str
    pair_generation: str
    profile_binding: str
    registration: str
    apns_environment: str

    def preference_coordinate(self):
        # A token/realm rotation must not reopen an existing OFF or pending choice.
        return (self.device, self.installation, self.pair_binding, self.pair_generation, self.profile_binding)


def _valid_receiver(receiver, installation):
    return (
        type(receiver) is EnrolledWatchReceiver and receiver.installation == installation
        and all(_matches(_ID, value) for value in (receiver.receiver, receiver.incarnation))
        and type(receiver.audience) is str and re.fullmatch(r"[!-~]{1,160}", receiver.audience) is not None
        and type(receiver.epoch) is int and 0 < receiver.epoch <= _MAX_INT
        and _matches(_DIGEST, receiver.key_fingerprint)
    )


@dataclass(frozen=True, repr=False)
class WatchPreferenceEnrollment:
    """Restore-owned lifecycle authority, also valid before the first choice."""

    scope: WatchMomentScope
    receiver: EnrolledWatchReceiver
    revision: int
    sealed: bool
    expires_at_ms: int

    def valid_for(self, scope, now_ms, *, require_unsealed=True):
        return (
            type(self.scope) is WatchMomentScope
            and self.scope.preference_coordinate() == scope.preference_coordinate()
            and _valid_receiver(self.receiver, scope.installation)
            and type(self.revision) is int and 0 <= self.revision < _MAX_INT
            and type(self.sealed) is bool and (not require_unsealed or not self.sealed)
            and type(self.expires_at_ms) is int and now_ms < self.expires_at_ms <= _MAX_INT
        )


@dataclass(frozen=True, repr=False)
class WatchMomentEvidence:
    """Qualified, current Watch-only proof, not data accepted from a client."""

    scope: WatchMomentScope
    receiver: EnrolledWatchReceiver
    owner_hash: str
    registration_token_sha256: str
    native_release_sha256: str
    first_key_sha256: str
    preference_revision: int
    preference_operation: str
    preference_body_sha256: str
    consent_committed_at_ms: int
    enabled: bool
    sealed: bool
    expires_at_ms: int

    def valid_for(self, scope, now_ms):
        receiver = self.receiver
        return (
            self.scope == scope
            and _registration_id(scope.registration) is not None
            and scope.apns_environment in ("sandbox", "production")
            and _valid_receiver(receiver, scope.installation)
            and _matches(_ID, self.preference_operation)
            and all(_matches(_DIGEST, value) for value in (
                self.owner_hash, self.registration_token_sha256,
                self.native_release_sha256, self.first_key_sha256, self.preference_body_sha256,
            ))
            and type(self.preference_revision) is int and 0 < self.preference_revision < _MAX_INT
            and type(self.consent_committed_at_ms) is int and 0 < self.consent_committed_at_ms <= now_ms
            and type(self.enabled) is bool and type(self.sealed) is bool
            and type(self.expires_at_ms) is int and now_ms < self.expires_at_ms <= _MAX_INT
        )


class WatchMomentAuthority(ABC):
    """Private port. No production transport, credentials or automatic fallback.

    Evidence lookup is local and read-only; it must return None on restore,
    owner/key/registration invalidation, or absent verified consent. Intents may
    not return true until durably fenced. Claims survive replacement/restart
    until event expiry; false/ambiguous claims are never dispatched.
    """

    @abstractmethod
    def current_evidence(self, scope: WatchMomentScope) -> WatchMomentEvidence | None:
        """Read the exact attested receiver and actor-confirmed preference."""

    @abstractmethod
    def preference_enrollment(self, scope: WatchMomentScope) -> WatchPreferenceEnrollment | None:
        """Read separate exact lifecycle enrollment; no alert grant prerequisite."""

    @abstractmethod
    async def claim_once(self, preference_coordinate, event_id, expires_at_ms) -> bool:
        """Reserve the event per original pair, even across token/realm rotation."""

    @abstractmethod
    async def challenge(self, event) -> dict:
        """Use the private owner service, never a public or legacy path."""

    @abstractmethod
    async def dispatch(self, command) -> dict:
        """Send a single command to the same named private owner."""

    @abstractmethod
    async def sign_publication(self, receiver, transcript) -> bytes:
        """Sign with the enrolled original Core key, not an ordinary bearer."""

    @abstractmethod
    async def stage_preference(self, scope, enrollment, intent) -> bool:
        """Durable local intent; pending OFF must survive even without current evidence."""

    @abstractmethod
    def preference_is_current(self, enrollment, intent) -> bool:
        """Read the exact staged intent even when delivery evidence is fenced."""

    @abstractmethod
    async def sign_preference(self, receiver, frame) -> bytes:
        """Sign only the approved Watch lifecycle frame."""

    @abstractmethod
    async def post_preference(self, receiver, body, signature) -> dict:
        """Use the separate exact protected lifecycle preference transport."""


def _scope(pair):
    if not pair.current() or pair.client_type != "watchos":
        return None
    store = pair.domain.get(STORE_KEY)
    if store is None:
        return None
    device = store.household.devices.get(pair.device_id)
    if (device is None or device.client_type != "watchos"
            or device.pairing_state != DevicePairingState.PAIRED
            or not _matches(_PROFILE_BINDING, device.binding_generation)):
        return None
    try:
        profile = store.resolver().resolve_bound_device(pair.device_id)
    except ResolverError:
        return None
    if (profile.profile_id != device.linked_profile_id
            or resolve_profile_privacy_policy(profile).mode != ProfilePrivacyMode.NORMAL):
        return None
    status = _status_for(pair.runtime, pair.device_id, "watchos")
    registration = _registration_id(status.get("registration_id"))
    environment = status.get("push_environment")
    realm = {"development": "sandbox", "sandbox": "sandbox", "production": "production"}.get(
        environment if type(environment) is str else None,
    )
    installation = pair.coordinates[3]
    if not _matches(_ID, installation):
        return None
    if status.get("push_registered") is not True or registration is None or realm is None:
        registration, realm = "", ""
    scope = WatchMomentScope(installation, pair.device_id, pair.registration.binding,
                             pair.acknowledgement.auth_generation, device.binding_generation, registration, realm)
    # The current in-process refs are part of the fence, not authority/wire fields.
    return scope, profile.profile_id, store, store.authority_revision, status or None


def _challenge_reply(reply, event, now_ms):
    if type(reply) is not dict or set(reply) != {"version", "audience", "challenge", "deadline_ms", "event_sha256"}:
        return None
    challenge, deadline = reply["challenge"], reply["deadline_ms"]
    digest = hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if (reply["version"] != _WIRE_VERSION or reply["audience"] != WATCH_PUBLICATION_AUDIENCE
            or reply["event_sha256"] != digest or not _matches(_CHALLENGE, challenge)
            or type(deadline) is not int or not now_ms < deadline <= min(event["expires_at_ms"], now_ms + 5000)):
        return None
    raw = base64.urlsafe_b64decode(challenge + "=")
    if len(raw) != 32 or base64.urlsafe_b64encode(raw).decode().rstrip("=") != challenge:
        return None
    return challenge, deadline


class WatchPreferenceConflict(PermissionError):
    """The known current signed choice is a different revision."""


class WatchMomentOwner:
    """Keep revocation/uncertainty out of the ordinary mobile or Widget lanes."""

    def __init__(self, hass, authority: WatchMomentAuthority, *, prepare=None):
        if not isinstance(authority, WatchMomentAuthority):
            raise TypeError("qualified Watch Moments authority required")
        self.hass = hass
        self.authority = authority
        self.prepare = prepare
        self._preference_fences = {}
        self._inflight_dispatch = {}

    def _installed(self):
        return not self.hass.is_stopping and self.hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is self

    def _pair_is_current(self, pair, captured):
        if not self._installed() or captured is None:
            return False
        current = _scope(pair)
        if (current is None or current[:2] != captured[:2] or current[2] is not captured[2]
                or current[3] != captured[3] or current[4] is not captured[4]):
            return False
        return True

    def _evidence(self, pair, captured):
        if not self._pair_is_current(pair, captured):
            return None
        scope = captured[0]
        record = self.authority.current_evidence(scope)
        if type(record) is WatchMomentEvidence and record.valid_for(scope, _now_ms()):
            return record
        return None

    def _readiness(self, record):
        if record is None or record.sealed:
            return "unknown", _PREFERENCE_RECEIPT_MISSING
        if not self._matches_preference_fence(
            record.scope, record.preference_revision, record.preference_operation, record.preference_body_sha256, record.enabled,
        ):
            return "unknown", _PREFERENCE_RECEIPT_MISSING
        if not record.enabled:
            return "consent_off", _PREFERENCE_RECEIPT_MISSING
        return "eligible", None

    def _matches_preference_fence(self, scope, revision, operation, body_sha256, enabled):
        coordinate, pending, fingerprint = self._preference_fences.get(scope.device, (None, None, None))
        return coordinate != scope.preference_coordinate() or pending is None or (
            revision == pending.expected_version + 1 and operation == pending.operation
            and body_sha256 == fingerprint and enabled is pending.enabled
        )

    def permits_native_admission(self, pair, captured, *, receiver, revision, operation, preference_sha256):
        """First-key transport needs current signed ON, but not a first-key receipt."""
        if not self._pair_is_current(pair, captured):
            return False
        scope = captured[0]
        enrollment = self.authority.preference_enrollment(scope)
        return (
            type(enrollment) is WatchPreferenceEnrollment and enrollment.valid_for(scope, _now_ms())
            and revision > 0 and enrollment.revision == revision and enrollment.receiver == receiver
            and self._matches_preference_fence(scope, revision, operation, preference_sha256, True)
        )

    def read_status(self, pair):
        """Only report positive readiness from verified current actor evidence."""
        try:
            return self._readiness(self._evidence(pair, _scope(pair)))
        except (OSError, PermissionError, ValueError):
            return "unknown", _PREFERENCE_RECEIPT_MISSING

    def _readback_allowed(self, scope, receipt):
        coordinate, intent, _ = self._preference_fences.get(scope.device, (None, None, None))
        # The signed private read ACK does not include the original body
        # digest. It can reconcile a choice, but must never authorize a push.
        return coordinate != scope.preference_coordinate() or intent is None or (
            receipt.revision == intent.expected_version + 1 and receipt.operation == intent.operation
            and receipt.enabled is intent.enabled
        )

    async def read_preference(self, pair):
        captured = _scope(pair)
        if not self._pair_is_current(pair, captured):
            raise PermissionError("Watch preference unavailable")
        scope = captured[0]
        starting = self.authority.preference_enrollment(scope)
        if type(starting) is not WatchPreferenceEnrollment or not starting.valid_for(
            scope, _now_ms(), require_unsealed=False,
        ):
            raise PermissionError("Watch preference unavailable")
        receiver = starting.receiver

        def guard(value):
            if value is not receiver or not self._pair_is_current(pair, captured):
                raise PermissionError("Watch preference changed")
            latest = self.authority.preference_enrollment(scope)
            if (type(latest) is not WatchPreferenceEnrollment or latest.receiver != receiver
                    or not latest.valid_for(scope, _now_ms(), require_unsealed=False)):
                raise PermissionError("Watch preference changed")

        await _durable_pair(pair)
        guard(receiver)
        receipt = await read_watch_preference(
            receiver, require_current=guard,
            sign_frame=lambda frame: self.authority.sign_preference(receiver, frame),
            post_signed=lambda body, signature: self.authority.post_preference(receiver, body, signature),
        )
        await _durable_pair(pair)
        guard(receiver)
        if receipt is None or receipt.revision < starting.revision or not self._readback_allowed(scope, receipt):
            return None
        return receipt

    def begin_preference(self, pair, intent: WatchPreferenceIntent):
        """Fence synchronously before the caller can wait on persistence or relay.

        An unconfirmed ON can never re-open a previous OFF. No public consumer
        registers this port; a future one must own an authenticated Watch pair.
        """
        captured = _scope(pair)
        if (not self._pair_is_current(pair, captured) or type(intent) is not WatchPreferenceIntent
                or type(intent.enabled) is not bool or not _matches(_ID, intent.operation)
                or type(intent.expiry) is not int or not 0 < intent.expiry - time.time() <= 30
                or type(intent.expected_version) is not int or not 0 <= intent.expected_version < _MAX_INT):
            raise PermissionError("Watch preference unavailable")
        scope = captured[0]
        coordinate = scope.preference_coordinate()
        # OFF must veto local readiness/effects before asking even the
        # synchronous authority adapter for a snapshot: it too can be down.
        prev_scope, previous, _ = self._preference_fences.get(scope.device, (None, None, None))
        if prev_scope != coordinate:
            previous = None
        if intent.enabled and previous is not None and (
            previous.expected_version > intent.expected_version
            or (previous.expected_version == intent.expected_version and not previous.enabled)
        ):
            raise PermissionError("Watch preference superseded")

        def fence(fingerprint):
            self._preference_fences[scope.device] = (coordinate, intent, fingerprint)
            for binding, tasks in self._inflight_dispatch.items():
                if binding.preference_coordinate() == coordinate:
                    for task in tasks:
                        task.cancel()

        if not intent.enabled:
            fence(None)
        try:
            candidate = self.authority.preference_enrollment(scope)
        except (OSError, ValueError):
            candidate = None
        enrolled = type(candidate) is WatchPreferenceEnrollment and candidate.valid_for(scope, _now_ms())
        stale = enrolled and intent.expected_version != candidate.revision
        can_submit = enrolled and not stale
        if intent.enabled and stale:
            raise WatchPreferenceConflict("Watch preference changed")
        if intent.enabled and not can_submit:
            raise PermissionError("Watch preference unavailable")
        enrollment = candidate if can_submit else None
        if can_submit:
            fence(hashlib.sha256(_preference_request(enrollment.receiver, intent)[0]).hexdigest())

        def guard(receiver, current_intent):
            current_scope, current, _ = self._preference_fences.get(scope.device, (None, None, None))
            if (current_scope != coordinate or current is not intent or current_intent is not intent
                    or receiver is not enrollment.receiver or not enrollment.valid_for(scope, _now_ms())
                    or not self._pair_is_current(pair, captured)
                    or self.authority.preference_is_current(enrollment, intent) is not True):
                raise PermissionError("Watch preference changed")

        async def submit():
            try:
                await _durable_pair(pair)
                if not self._pair_is_current(pair, captured) or self._preference_fences.get(
                    scope.device, (None, None, None),
                )[1] is not intent:
                    return "discarded"
                if await self.authority.stage_preference(scope, enrollment, intent) is not True:
                    return "unknown"
                if not can_submit:
                    return "superseded" if stale else "unknown"
                guard(enrollment.receiver, intent)
                return await update_watch_preference(
                    enrollment.receiver, intent, require_current=guard,
                    sign_frame=lambda frame: self.authority.sign_preference(enrollment.receiver, frame),
                    post_signed=lambda body, signature: self.authority.post_preference(enrollment.receiver, body, signature),
                )
            except PermissionError:
                return "discarded"
            except (OSError, SurfacePushError):
                return "unknown"

        return submit()

    async def send_once(self, runtime, device, publication, verify_original):
        """Offer a real committed Moment once; no retries/fallback on uncertainty."""
        if not self._installed():
            return PushOutcome.WITHHELD, None
        try:
            pair = capture_committed_watch_moment_pair(self.hass, runtime, device)
        except (RichError, AttributeError):
            return PushOutcome.WITHHELD, None
        try:
            if self.prepare:
                await self.prepare(pair)
            captured = _scope(pair)
            evidence = self._evidence(pair, captured)
            if (self._readiness(evidence) != ("eligible", None)
                    or captured[1] != publication.owner_profile_id
                    or publication.created_at_ms < evidence.consent_committed_at_ms):
                return PushOutcome.WITHHELD, None

            def same_recipient():
                current = self._evidence(pair, captured)
                return current == evidence and self._readiness(current) == ("eligible", None)

            async def verify(*, recover_cache_write=False):
                nonlocal pair
                if not same_recipient():
                    return False
                registration = pair.registration
                try:
                    await _durable_pair(pair)
                except SurfacePushError:
                    # Only resume before spending the claim, on a proven diagnostic-cache
                    # successor. Recheck the durable Watch pair and the original evidence.
                    if (not recover_cache_write or not pair.retired
                            or getattr(runtime, "surface_pair_registration", None) is registration
                            or not registration.current_widget_pair()):
                        raise
                    pair = capture_committed_watch_moment_pair(self.hass, runtime, device)
                    if not same_recipient():
                        return False
                    await _durable_pair(pair)
                return same_recipient() and await verify_original() is True and same_recipient()

            remaining_ms = publication.expires_at_ms - _now_ms()
            if not 0 < remaining_ms <= 300_000:
                return PushOutcome.WITHHELD, None
            timeout_at = asyncio.get_running_loop().time() + min(remaining_ms / 1000, 25)
            async with asyncio.timeout_at(timeout_at):
                if not await verify(recover_cache_write=True):
                    return PushOutcome.WITHHELD, None
                event = publication.envelope(ha_install_id=evidence.scope.installation,
                                             ha_user_hash=evidence.owner_hash, device_id=evidence.scope.device)
                # Spend the local event claim before asking for a challenge. The
                # actor separately enforces a durable one-shot before APNs.
                claimed = await self.authority.claim_once(
                    evidence.scope.preference_coordinate(), publication.event_id, publication.expires_at_ms,
                )
                if claimed is not True or not await verify():
                    return PushOutcome.WITHHELD, None

                async def sign(transcript):
                    return await self.authority.sign_publication(evidence.receiver, transcript)

                # One durable claim for the entire operation. Only an explicit
                # temporary provider rejection can authorize a fresh challenge.
                # A short proof limits sender entry, not APNs retention.
                spent = set()
                transport_end = publication.expires_at_ms
                for attempt in range(3):
                    offered = _challenge_reply(await self.authority.challenge(event.copy()), event, _now_ms())
                    if offered is None or offered[0] in spent or not same_recipient():
                        return PushOutcome.WITHHELD, None
                    challenge, deadline = offered
                    spent.add(challenge)

                    signature = await publication.sign_core_challenge(
                        audience=WATCH_PUBLICATION_AUDIENCE, challenge=challenge, action="send", deadline_ms=deadline,
                        ha_install_id=evidence.scope.installation, ha_user_hash=evidence.owner_hash,
                        device_id=evidence.scope.device, verify_current=verify, sign=sign,
                    )
                    if not same_recipient() or _now_ms() >= min(deadline, transport_end):
                        return PushOutcome.WITHHELD, None

                    async def dispatch():
                        if not await verify() or _now_ms() >= min(deadline, transport_end):
                            return None
                        return await self.authority.dispatch({
                            "event": event.copy(), "challenge": challenge,
                            "signature": base64.urlsafe_b64encode(signature).decode().rstrip("="),
                        })

                    task = asyncio.create_task(dispatch())
                    active = self._inflight_dispatch.setdefault(evidence.scope, set())
                    active.add(task)
                    try:
                        receipt = await task
                    except asyncio.CancelledError:
                        if not same_recipient() and not asyncio.current_task().cancelling():
                            return PushOutcome.UNKNOWN, None  # The actor might already have consumed it.
                        raise
                    finally:
                        active.discard(task)
                        if not active:
                            self._inflight_dispatch.pop(evidence.scope, None)
                    outcome, status, retry_at = _dispatch_outcome(receipt, publication, transport_end)
                    if retry_at is None or attempt == 2:
                        return outcome, status
                    transport_end = receipt["transport_expires_at_ms"]
                    end = min(transport_end, evidence.expires_at_ms)
                    delay = max(0, retry_at - _now_ms()) / 1000
                    if (retry_at >= end or asyncio.get_running_loop().time() + delay >= timeout_at
                            or not same_recipient()):
                        return outcome, status
                    await asyncio.sleep(delay)
                    # No refresh, re-pair, extended lease or second local claim.
                    if not retry_at <= _now_ms() < end or not await verify():
                        return outcome, status
        except (OSError, RichError, SurfacePushError, ValueError):
            return PushOutcome.UNKNOWN, None
        finally:
            pair.retire()


def _dispatch_outcome(receipt, publication, transport_end):
    # Provider acceptance is not a Watch display receipt. APNs retention
    # cannot outlive this original event or a previously shorter receipt.
    if (type(receipt) is not dict or set(receipt) != {
            "version", "event_id", "state", "provider_status", "transport_expires_at_ms", "retry_at_ms",
        } or receipt["version"] != _WIRE_VERSION or receipt["event_id"] != publication.event_id
            or type(receipt["transport_expires_at_ms"]) is not int
            or not publication.created_at_ms < receipt["transport_expires_at_ms"] <= transport_end):
        return PushOutcome.UNKNOWN, None, None
    status, retry = receipt["provider_status"], receipt["retry_at_ms"]
    if retry is not None:
        if (receipt["state"] == "retryable" and type(status) is int and (status == 429 or 500 <= status <= 599)
                and type(retry) is int and publication.created_at_ms <= retry < receipt["transport_expires_at_ms"]):
            return PushOutcome.PROVIDER_REJECTED, status, retry
        return PushOutcome.UNKNOWN, None, None
    result = confirmed_push_outcome(receipt["state"], status)
    return (result, status, None) if result is not None else (PushOutcome.UNKNOWN, None, None)
