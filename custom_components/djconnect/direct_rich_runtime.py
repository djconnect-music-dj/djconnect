"""Actual warm, original Direct rich purpose owner on platform persistence.

Purpose secrets live only in this owning setup lifetime. SQLite metadata is
once/history, never a positive restoration or credential recovery mechanism.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from fractions import Fraction
import hmac
import secrets
import time
import uuid
import weakref

from .direct_rich_activity_clock import original_offsets
from .direct_rich_context import capture_context
from .direct_rich_frame import final_current, project, utc_ms
from .direct_rich_output import valid
from .direct_rich_pair import bind_recovered_activity, capture_activity_pair, capture_pair
from .direct_rich_store import RichOriginal, RichPurposeJournal, owner_hash, session_hash, successor_scope
from .direct_rich_wire import (
    ACTIVITY_PROFILE, ACTIVITY_VERSION, PROFILE, PURPOSE_MS, RichError, canonical, credential, digest, require,
)

KEY = "direct_rich_service"
MAX_PURPOSES = 32


@dataclass(eq=False, repr=False)
class _Purpose:
    original: RichOriginal
    generation: str
    context: object
    wall_start: float
    mono_start: float
    mono_end: Fraction
    profile: str = PROFILE
    read_secret: str = ""
    asset_secret: str = ""
    pending: object = None
    closed: bool = False
    issued: bool = False
    recovery_target: tuple | None = None
    recovery_choice: object = None
    dependents: object = field(default_factory=weakref.WeakSet)

    def retire(self):
        if self.closed:
            return
        self.closed = True
        self.read_secret = self.asset_secret = ""
        for dependent in tuple(self.dependents):
            dependent.close()  # Original child fence BEFORE context/task cleanup.
        self.dependents.clear()
        context, self.context = self.context, None
        pending, self.pending = self.pending, None
        if context is not None:
            context.retire()
        if pending is not None and not pending.done():
            pending.cancel()


def _pair_identity(pair, session_id, surface):
    ack = pair.acknowledgement
    original_pair = [ack.instance_id, ack.auth_generation]
    return (digest(["DJC-DIRECT-RICH-DEVICE-V1", pair.device_id]),
        digest(["DJC-DIRECT-RICH-ENTRY-V1", pair.entry.entry_id]),
        digest(["DJC-DIRECT-RICH-PAIR-V1", *original_pair]), session_hash(session_id), surface)


def _binding(pair, owner, session_id, surface):
    ack = pair.acknowledgement
    original_pair = [ack.instance_id, ack.auth_generation]
    scope = digest(["DJC-DIRECT-RICH-PURPOSE-V1", *original_pair,
        pair.entry.entry_id, owner, session_id, surface])
    ownership = (owner_hash(owner), *_pair_identity(pair, session_id, surface))
    return scope, ownership


def _management_pair(hass, headers, payload):
    capture = capture_activity_pair if payload["surface"] == "live_activity" else capture_pair
    return capture(hass, headers, device_id=payload["device_id"], client_type=payload["client_type"])


def _management(hass, headers, payload):
    """Original paired owner lookup without an ACTIVE Session/source demand."""
    from .profile_observation import capture_committed
    pair = _management_pair(hass, headers, payload)
    try:
        snapshot = capture_committed(hass)
        require(snapshot is not None and snapshot.current(), "rich_unavailable", 503)
        device = snapshot.household.devices.get(payload["device_id"])
        require(device is not None and device.client_type == payload["client_type"]
            and str(device.pairing_state) == "paired"
            and device.linked_profile_id in snapshot.household.profiles, "rich_not_allowed", 403)
        scope, ownership = _binding(pair, device.linked_profile_id, payload["session_id"], payload["surface"])
        return pair, snapshot, scope, ownership
    except BaseException as error:
        pair.retire()
        if isinstance(error, Exception) and not isinstance(error, RichError):
            raise RichError("rich_unavailable", 503) from None
        raise


class DirectRichService:
    def __init__(self, hass, persistence):
        self.hass = hass
        self.domain = hass.data["djconnect"]
        self.journal = RichPurposeJournal(persistence)
        self.purposes = {}
        self.scopes = {}
        self.recovering = set()
        self.closed = False
        # Actual local owner/currentness, not operator/native permission. The
        # independent API validates its own UTC/SQL policy at every effect.
        self.host_wake_original_attestor = self._attest_host_wake_original
        self.host_wake_signed_host_owner = None
        self.host_wake_signed_host_selector = None
        self.host_wake_operator_consent = None
        from .host_wake_child_runtime import HostWakeChildren
        self.host_wake_children = HostWakeChildren(self)

    def _attest_host_wake_original(self, child):
        """Inspect the real original owner without a public/default permit.

        The original pair/Session/source and raw local ceilings are checked
        here. No cross-clock rate, operator role or native result is inferred;
        those server permissions require their actual private API decisions.
        """
        self._current()
        registry, parent, context = child.registry, child.parent, child.context
        require(not child.closed and registry is self.host_wake_children
            and registry.service is self and not registry.closed
            and parent is self.purposes.get(child.reservation.parent.purpose_id)
            and parent.original is child.reservation.parent
            and parent.generation == child.reservation.generation
            and parent.context is context and parent.issued,
            "rich_not_allowed", 403)
        require(self._purpose_current(parent) and context.pair.current(), "rich_not_allowed", 403)
        context._inspect()
        child._check_clocks()
        require(not child.closed and child.registry is registry and child.parent is parent
            and child.context is context, "rich_not_allowed", 403)

    def close(self):
        self.closed = True
        if self.host_wake_operator_consent is not None:
            self.host_wake_operator_consent.close()
        if self.host_wake_signed_host_owner is not None:
            self.host_wake_signed_host_owner.close()
        self.host_wake_children.close()
        for purpose in self.purposes.values():
            purpose.retire()

    def _current(self):
        try:
            require(not self.closed and not self.hass.is_stopping
                and self.hass.data.get("djconnect") is self.domain
                and self.domain.get(KEY) is self, "rich_unavailable", 503)
            self.journal._storage()
        except RichError:
            self.close()
            raise

    def _purpose_current(self, purpose):
        self._current()
        now, wall = time.monotonic(), time.time()
        if (purpose.closed or not purpose.mono_start <= now
                or Fraction(now) >= purpose.mono_end
                or not purpose.wall_start <= wall
                or Fraction(wall) * 1000 >= purpose.original.expires_ms):
            purpose.retire()
            return False
        return True

    def paired_display_purpose(self, pair, *, purpose_id, session_id, surface, operation_id):
        """Select only the still-current, already issued purpose of this pair."""
        self._current()
        require(pair.current(), "rich_not_allowed", 403)
        purpose = self.purposes.get(purpose_id)
        require(purpose is not None and purpose.context is not None and purpose.issued
            and self._purpose_current(purpose), "rich_not_allowed", 403)
        context = purpose.context
        # A device status write can occur before enrollment or any update.
        # Check the issued purpose's own unchanged ACK and lineage too. Never
        # mark its shared pair or any Direct frame read as cache-tolerant.
        retained = (purpose.profile == ACTIVITY_PROFILE and surface == "live_activity"
            and pair.activity_cache_continuity and pair.acknowledgement is context.pair.acknowledgement)
        context._inspect(retained_activity=retained)
        scope, ownership = _binding(pair, context.owner, session_id, surface)
        original = purpose.original
        require(self.scopes.get(scope) is purpose
            and (original.owner_hash, original.device_hash, original.entry_hash,
                original.pair_hash, original.session_hash, original.surface) == ownership
            and original.operation_id != operation_id, "rich_not_allowed", 403)
        return purpose

    def direct_activity_target_purpose(self, pair, *, purpose_id, session_id, operation_id,
            original_authorize_request_sha256):
        """Reuse only an admitted original Activity display and its expiry."""
        purpose = self.paired_display_purpose(pair, purpose_id=purpose_id, session_id=session_id,
            surface="live_activity", operation_id=operation_id)
        require(purpose.profile == ACTIVITY_PROFILE
            and purpose.original.request_hash == original_authorize_request_sha256,
            "rich_not_allowed", 403)
        return purpose

    @staticmethod
    def _response(purpose, request, frame):
        original = purpose.original
        return {"success": True, "contract_version": 1, "profile_id": PROFILE,
            "operation_id": original.operation_id, "request_sha256": digest(request),
            "purpose_id": original.purpose_id, "surface": original.surface, "state": "active",
            "purpose_issued_at_ms": original.issued_ms, "purpose_expires_at_ms": original.expires_ms,
            "frame": frame}

    @staticmethod
    def _encode_frame(purpose, attempt, result, kind):
        require(valid(kind, result), "rich_frame_unavailable", 503)
        if purpose.profile == ACTIVITY_PROFILE:
            result.update(contract_version=ACTIVITY_VERSION, profile_id=ACTIVITY_PROFILE,
                activity_clock=original_offsets(purpose, attempt, result["frame"]))
        encoded = canonical(result)
        require(len(encoded) <= 16384, "rich_frame_unavailable", 503)
        return encoded

    def _negative_fence(self, payload, headers, *, exact_operation):
        """Genuine original pair may always close its known RAM scope first.

        A queued cosmetic Profile write can defer metadata lookup, but cannot
        defer this original device/entry/pair/Session/surface negative intent.
        No caller supplies owner identity or creates a replacement authority.
        """
        pair = _management_pair(self.hass, headers, payload)
        try:
            identity = _pair_identity(pair, payload["session_id"], payload["surface"])
            for purpose in self.purposes.values():
                original = purpose.original
                if ((original.device_hash, original.entry_hash, original.pair_hash,
                        original.session_hash, original.surface) == identity
                        and (not exact_operation or original.operation_id == payload["operation_id"])):
                    purpose.retire()
        finally:
            pair.retire()

    def retire_recovered_activity_choice(self, pair, through_revision):
        """The committed OFF also closes the successor's read credentials."""
        for purpose in tuple(self.purposes.values()):
            choice = purpose.recovery_choice
            if choice is None or purpose.closed or choice.revision > through_revision:
                continue
            original = purpose.context.pair
            if (original.device_id == pair.device_id and original.entry.entry_id == pair.entry.entry_id
                    and original.acknowledgement is pair.acknowledgement):
                purpose.retire()

    async def _fence_activity_predecessor(self, context, attempt, family_scope, ownership, operation_id, recovery):
        from .surface_push_contract import SurfacePushError

        def current():
            self._current()
            return attempt.current()

        predecessor = await self.journal.activity_predecessor(family_scope, ownership, operation_id, current=current)
        earlier = self.scopes.get(family_scope)
        require(earlier is None or earlier.closed or (earlier.original == predecessor and earlier.issued),
                "rich_purpose_consumed", 409)
        if earlier is not None and earlier.recovery_target is not None:
            require(recovery["activity_id"] != earlier.recovery_target[0], "rich_purpose_consumed", 409)
        service = self.domain.get("native_pair_enrollment")
        controller = getattr(service, "_live_activity_target", None)
        require(controller is not None, "rich_unavailable", 503)
        try:
            choice = await controller.retire_predecessor(context.pair, predecessor, recovery, current=current,
                retire_local=earlier.retire if earlier is not None else lambda: None)
        except SurfacePushError as error:
            status = 403 if error.status == 403 else 503
            raise RichError("rich_not_allowed" if status == 403 else "rich_frame_unavailable", status) from None
        require(current(), "rich_frame_unavailable", 503)
        return predecessor, choice

    async def authorize(self, payload, headers, captured, *, as_bytes=False):
        self._current()
        enabled = payload["enabled"] and payload["os_snapshot_cache"] and (
            payload["surface"] != "live_activity" or payload["locked_display"])
        recovery = payload.get("recovery")
        if not enabled:
            require(recovery is None)
            self._negative_fence(payload, headers, exact_operation=False)
            pair, snapshot, scope, ownership = _management(self.hass, headers, payload)
            try:
                existing = self.scopes.get(scope)
                if existing is not None:
                    existing.retire()  # No await before local secret/cancellation fence.
                try:
                    await self.journal.history(None, ownership, scope_hash=scope,
                        current=lambda: pair.current() and snapshot.current(), withdraw=True)
                except RichError as error:
                    if error.code != "rich_history_unknown":
                        raise
            finally:
                pair.retire()
            raise RichError("rich_not_allowed", 403)
        profile = payload.get("profile_id", PROFILE)
        require(profile == PROFILE or (profile == ACTIVITY_PROFILE and payload["surface"] == "live_activity"))
        wall, mono = captured
        context = capture_context(self.hass, headers, device_id=payload["device_id"],
            client_type=payload["client_type"], session_id=payload["session_id"],
            activity=profile == ACTIVITY_PROFILE and payload["surface"] == "live_activity")
        recovered = context.pair.registration.widget_only

        async def verify_choice():
            from .surface_push_contract import SurfacePushError

            require(not context.retired, "rich_not_allowed", 403)
            try:
                await bind_recovered_activity(context.pair, service_current=lambda: (
                    not self.closed and self.domain.get(KEY) is self))
            except SurfacePushError as error:
                raise RichError("rich_not_allowed", error.status) from None

        if recovered:
            # Missing consent must never consume the one display grant for this Session.
            try:
                await verify_choice()
                self._current()
            except BaseException:
                context.retire()
                raise
        attempt = context.attempt()
        family_scope, ownership = _binding(context.pair, context.owner, context.session_id, payload["surface"])
        purpose = predecessor = choice = None
        owns_recovery = False
        try:
            require(family_scope not in self.recovering, "rich_purpose_consumed", 409)
            require(len(self.purposes) < MAX_PURPOSES, "rich_capacity", 409)
            if recovery is None:
                require(family_scope not in self.scopes, "rich_purpose_consumed", 409)
                scope = family_scope
            else:
                require(profile == ACTIVITY_PROFILE and payload["surface"] == "live_activity")
                self.recovering.add(family_scope)
                owns_recovery = True
                predecessor, choice = await self._fence_activity_predecessor(
                    context, attempt, family_scope, ownership, payload["operation_id"], recovery)
                scope = successor_scope(family_scope, predecessor.purpose_id)

            original = RichOriginal(scope, payload["operation_id"], str(uuid.uuid4()), *ownership,
                digest(payload), utc_ms(wall, upper=True),
                int((Fraction(wall) * 1000 + PURPOSE_MS).__floor__()))
            purpose = _Purpose(original, str(uuid.uuid4()), context, wall, mono,
                Fraction(mono) + Fraction(PURPOSE_MS, 1000), profile=profile, pending=asyncio.current_task())
            if recovery is not None:
                purpose.recovery_target = (recovery["activity_id"], recovery["presentation_id"],
                                           recovery["presentation_generation"])
                purpose.recovery_choice = choice
            self.purposes[original.purpose_id] = purpose
            self.scopes[family_scope] = purpose
            context.on_retire = purpose.retire
            if recovered:
                context.pair.on_retire = context.retire

            def current():
                return self._purpose_current(purpose) and attempt.current()

            require(current(), "rich_frame_unavailable", 503)
            reservation = {"predecessor": predecessor, "family_scope": family_scope} if predecessor is not None else {}
            await self.journal.reserve(original, session_id=context.session_id, owner_id=context.owner, current=current, **reservation)
            require(current(), "rich_frame_unavailable", 503)
            await self.journal.issued(original, session_id=context.session_id, owner_id=context.owner, current=current)
            if recovered:
                await verify_choice()
            if choice is not None:
                from .native_live_activity_consent import live_activity_consent_generation
                from .surface_push_contract import SurfacePushError

                try:
                    await live_activity_consent_generation(context.pair, service_current=current, expected=choice)
                except SurfacePushError as error:
                    raise RichError("rich_not_allowed", error.status) from None
            require(current(), "rich_frame_unavailable", 503)
            frame, _ = project(attempt, purpose_id=original.purpose_id,
                generation=purpose.generation, expires_ms=original.expires_ms)
            purpose.read_secret = "djcrichread_" + secrets.token_urlsafe(32)
            purpose.asset_secret = "djcrichasset_" + secrets.token_urlsafe(32)
            result = self._response(purpose, payload, frame)
            result.update(read_credential=purpose.read_secret, asset_credential=purpose.asset_secret)
            encoded = self._encode_frame(purpose, attempt, result, "authorize_response")
            require(current() and final_current(attempt, frame), "rich_frame_unavailable", 503)
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            purpose.issued, purpose.pending = True, None
            return encoded if as_bytes else result
        except BaseException:
            if purpose is None:
                context.retire()
            else:
                # A lost response never restores the exact original secrets.
                purpose.pending = None
                purpose.retire()
            raise
        finally:
            if owns_recovery:
                self.recovering.discard(family_scope)
            attempt.retire()

    def read(self, payload, headers, *, asset=False, as_bytes=False):
        self._current()
        require(not any(name in headers for name in ("X-DJConnect-Device-ID", "X-DJConnect-Client-Type")))
        secret = credential(headers, "asset" if asset else "read")
        purpose = self.purposes.get(payload["purpose_id"])
        expected = purpose.asset_secret if purpose is not None and asset else purpose.read_secret if purpose else ""
        require(bool(expected) and hmac.compare_digest(secret, expected)
            and payload.get("profile_id", PROFILE) == purpose.profile, "unauthorized", 401)
        require(self._purpose_current(purpose) and purpose.issued, "rich_not_allowed", 403)
        attempt = purpose.context.attempt()
        try:
            frame, assets = project(attempt, purpose_id=purpose.original.purpose_id,
                generation=purpose.generation, expires_ms=purpose.original.expires_ms)
            if asset:
                require(payload["frame_id"] == frame["frame_id"], "rich_frame_changed", 409)
                require(payload["asset_id"] in assets, "rich_asset_unavailable", 404)
                if purpose.profile == ACTIVITY_PROFILE:
                    original_offsets(purpose, attempt, frame)
                result = assets[payload["asset_id"]]
            else:
                result = self._response(purpose, payload, frame)
                encoded = self._encode_frame(purpose, attempt, result, "read_response")
            require(self._purpose_current(purpose) and final_current(attempt, frame), "rich_frame_unavailable", 503)
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            return encoded if as_bytes and not asset else result
        finally:
            attempt.retire()

    async def manage(self, payload, headers, *, withdraw=False, as_bytes=False):
        self._current()
        if withdraw:
            self._negative_fence(payload, headers, exact_operation=True)
        pair, snapshot, scope, ownership = _management(self.hass, headers, payload)
        try:
            purpose = self.scopes.get(scope)
            if withdraw and purpose is not None and purpose.original.operation_id == payload["operation_id"]:
                purpose.retire()
            original, phase = await self.journal.history(payload["operation_id"], ownership,
                current=lambda: pair.current() and snapshot.current(), withdraw=withdraw)
            state = "withdrawn" if phase == "withdrawn" else "expired" if utc_ms(time.time()) >= original.expires_ms else (
                "active" if purpose is not None and purpose.original == original and purpose.issued
                and self._purpose_current(purpose) and not purpose.closed else "unknown")
            require(pair.current() and snapshot.current(), "rich_unavailable", 503)
            result = {"success": True, "contract_version": 1, "profile_id": PROFILE,
                "operation_id": original.operation_id, "purpose_id": original.purpose_id,
                "surface": original.surface, "state": state,
                "purpose_issued_at_ms": original.issued_ms, "purpose_expires_at_ms": original.expires_ms}
            require(valid("manage_response", result), "rich_unavailable", 503)
            encoded = canonical(result)
            require(pair.current() and snapshot.current(), "rich_unavailable", 503)
            return encoded if as_bytes else result
        finally:
            pair.retire()


def setup_service(hass):
    """Integration setup only. Reads never create or replace an owner lifetime."""
    from .persistence import PERSISTENCE_SERVICE_KEY
    domain = hass.data["djconnect"]
    existing = domain.get(KEY)
    if existing is None:
        domain[KEY] = DirectRichService(hass, domain[PERSISTENCE_SERVICE_KEY])
