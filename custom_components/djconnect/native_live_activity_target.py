"""Ordinary paired enrollment of the update token for one existing Activity."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import logging
import re
import uuid

from .direct_rich_runtime import KEY as RICH_KEY
from .direct_rich_wire import HASH, canonical, digest, original_uuid
from .host_wake_proxy_wire import decode_json
from .live_activity_target_wire import ROLE, UPDATE_SCOPES, signing_transcripts, validate_original, validate_target
from .native_live_activity_consent import live_activity_consent_generation
from .native_paired_transport import _b64, _sign
from .surface_push_contract import require

_LOGGER = logging.getLogger(__name__)
ERROR = "native_live_activity_target_unavailable"
CHALLENGE_FIELDS = {"session_id", "purpose_id", "original_authorize_request_sha256",
    "consent_revision", "transport_operation_id", "activity_id", "presentation_id", "presentation_generation",
    "apns_environment", "platform", "attributes_utf8_b64u", "native_token_sha256",
    "expected_registration_operation_id"}
CONFIRM_FIELDS = {"challenge_id", "apple_proof", "apns_token"}
_DISPLAY = ("purpose_id", "session_id", "original_authorize_request_sha256")
_TARGET = ("transport_operation_id", "activity_id", "presentation_id", "presentation_generation",
    "apns_environment", "platform", "native_token_sha256", "expected_registration_operation_id")
_MAX_PENDING = 64


def _attributes(encoded, presentation):
    require(type(encoded) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,684}", encoded), "invalid_request")
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except ValueError:
        require(False, "invalid_request")
    require(len(raw) <= 512 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == encoded
        and decode_json(raw) == {"presentationID": presentation}, "invalid_request")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, repr=False)
class _Pending:
    scope: tuple
    display: dict
    original: dict
    challenge: dict
    attributes: str
    consent: object
    deadline: float


class NativeLiveActivityTarget:
    def __init__(self, neutral):
        self.neutral = neutral
        self.service = neutral.service
        self.pending = {}
        self.preparing = set()
        self.confirming = {}
        self.confirmed = {}
        self.ending = set()
        self.withdrawals = set()

    def close(self):
        self.pending.clear()
        self.confirming.clear()
        for target in (*self.confirmed.values(), *self.ending):
            target.close()
        self.confirmed.clear()
        self.ending.clear()
        for task in self.withdrawals:
            task.cancel()

    def withdraw_pair_consent(self, pair, off_receipt):
        """Close older local effects and forward only this committed OFF."""
        from .native_live_activity_withdrawal import ActivityWithdrawal, WithdrawalTarget

        scope = self.neutral._pair_key(pair)
        prior_revision = off_receipt["revision"] - 1
        rich = pair.hass.data.get("djconnect", {}).get(RICH_KEY)
        if rich is not None:
            rich.retire_recovered_activity_choice(pair, prior_revision)
        candidates = {}

        def remember(original, consent, first_challenge=None, deadline=None):
            if consent.revision == prior_revision:
                identity = (original["transport_operation_id"], consent.operation_id)
                previous = candidates.get(identity)
                if (previous is None or first_challenge is None
                        or (previous.first_challenge is not None and deadline > previous.mono_deadline)):
                    candidates[identity] = WithdrawalTarget(original, consent, first_challenge, deadline)

        for target in (*self.confirmed.values(), *self.ending):
            if not target.retired and target.pair_scope == scope and target.consent.revision <= prior_revision:
                remember(target.original, target.consent)
                target.close()
        for holds in (self.pending, self.confirming):
            for key, pending in tuple(holds.items()):
                if pending.scope != scope or pending.consent.revision > prior_revision:
                    continue
                del holds[key]  # A repeated OFF cannot recreate a withdrawn original.
                if (self.service.monotonic() < pending.deadline
                        and self.neutral._wall_ms() < pending.challenge["deadline_ms"]):
                    remember(pending.original, pending.consent,
                        pending.challenge if pending.challenge["first_role"] else None, pending.deadline)
        if not candidates:
            return False

        negative = ActivityWithdrawal(self, pair, off_receipt["operation_id"], tuple(candidates.values()))
        work = negative.run()
        try:
            task = pair.hass.async_create_task(work)
        except Exception:
            work.close()
            return False
        self.withdrawals.add(task)

        def finished(owned):
            self.withdrawals.discard(owned)
            pair.retire()

        task.add_done_callback(finished)
        return True

    def _selected(self):
        self.neutral.custody.selected()
        require(self.service._live_activity_target is self and self.service._paired_transport is self.neutral,
                ERROR, 503)

    def _purpose(self, pair, display, operation):
        self._selected()
        rich = pair.hass.data.get("djconnect", {}).get(RICH_KEY)
        require(rich is not None, ERROR, 503)
        return rich.direct_activity_target_purpose(pair, operation_id=operation, **display)

    async def _authorities(self, pair, purpose, display, operation, target, consent, deadline, wall_end, *, existing_only):
        epoch = self.neutral._epoch

        def guard():
            require(self.neutral._epoch is epoch and self.service.monotonic() < deadline
                and self.neutral._wall_ms() < wall_end and self._purpose(pair, display, operation) is purpose,
                    ERROR, 403)
            return True

        guard()
        attempt, evidence_expires, neutral_current = await self.neutral.direct_activity_evidence(
            pair, target["transport_operation_id"], target["apns_environment"])

        async def verify():
            guard()
            await neutral_current()
            require(self.neutral._wall_ms() < evidence_expires, ERROR, 403)
            await live_activity_consent_generation(pair, service_current=guard, expected=consent)

        key, _store = await self.neutral._key(pair, attempt.credentials, verify, existing_only=existing_only,
            activity_pair_binding=attempt.original["pair_binding"])
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        require(spki != attempt.spki, ERROR, 403)
        return attempt, evidence_expires, verify, guard, key, spki

    async def retire_predecessor(self, pair, predecessor, recovery, *, current, retire_local):
        """Fence delivery for the durable original without changing consent."""
        from .live_activity_target_wire import END_PATH

        self._selected()
        epoch = self.neutral._epoch
        deadline = self.service.monotonic() + 12
        issued = self.neutral._wall_ms()

        def guard():
            require(current() and pair.current() and self.neutral._epoch is epoch
                    and self.service.monotonic() < deadline, ERROR, 403)
            self._selected()
            return True

        choice = await live_activity_consent_generation(pair, service_current=guard)
        require((choice.revision, choice.operation_id) == (recovery["consent_revision"], recovery["consent_generation"]), ERROR, 403)
        attempt, evidence_expires, pair_current = await self.neutral.direct_activity_evidence(
            pair, recovery["transport_operation_id"], recovery["apns_environment"])
        await pair_current()
        guard()
        require(self.neutral._wall_ms() < evidence_expires, ERROR, 403)
        retire_local()
        scope = self.neutral._pair_key(pair)
        for target in (*self.confirmed.values(), *self.ending):
            if target.pair_scope == scope and target.original["original_authorize_request_sha256"] == predecessor.request_hash:
                target.close()
        for holds in (self.pending, self.confirming):
            for key, pending in tuple(holds.items()):
                if pending.scope == scope and pending.original["original_authorize_request_sha256"] == predecessor.request_hash:
                    del holds[key]
        request = {"version": 1, "transport_operation_id": recovery["transport_operation_id"],
                   "consent_generation": choice.operation_id, "session_binding_sha256": predecessor.session_hash,
                   "predecessor_authorize_request_sha256": predecessor.request_hash,
                   "operation_id": predecessor.purpose_id, "issued_at_ms": issued,
                   "expires_at_ms": min(issued + 12_000, evidence_expires)}
        action = "retire-predecessor"
        transcript = canonical(["DJC-ORDINARY-ACTIVITY-RETIRE-PREDECESSOR-V1", "POST", END_PATH + "/" + action,
                                request])
        reply = await self.neutral.transport.post_activity_end(action, {"version": 1, "request": request,
            "neutral_core_signature_b64url": _sign(attempt.key, transcript)}, attempt.credentials.original[1],
            guard=guard, deadline=deadline)
        await pair_current()
        await live_activity_consent_generation(pair, service_current=guard, expected=choice)
        require(reply.status == 200 and reply.body == {"version": 1, "state": "predecessor_retired",
            "operation_id": predecessor.purpose_id, "predecessor_authorize_request_sha256": predecessor.request_hash}, ERROR, 503)
        return choice

    async def challenge(self, payload, headers):
        self._selected()
        now = self.service.monotonic()
        wall_end = self.neutral._wall_ms() + 15_000
        self.pending = {key: value for key, value in self.pending.items() if now < value.deadline}
        require(type(payload["consent_revision"]) is int
            and all(type(payload[key]) is str for key in _DISPLAY)
            and original_uuid(payload["purpose_id"]) and HASH.fullmatch(payload["original_authorize_request_sha256"]),
            "invalid_request")
        target = {key: payload[key] for key in _TARGET}
        validate_target(target)
        if "update_scope" in payload:
            require(payload["update_scope"] in UPDATE_SCOPES, "invalid_request")
            target["update_scope"] = payload["update_scope"]
        attributes = _attributes(payload["attributes_utf8_b64u"], payload["presentation_id"])
        pair = self.neutral._activity_pair(headers)
        pair.activity_cache_continuity = True
        marker = None
        try:
            require("update_scope" not in target or pair.client_type == "ios", ERROR, 403)
            scope = self.neutral._pair_key(pair)
            activity = (scope, payload["activity_id"])
            self.confirmed = {key: value for key, value in self.confirmed.items() if not value.retired}
            existing = int(activity in self.confirmed)
            previous = self.confirmed.get(activity)
            if previous is not None:
                require(previous.original.get("update_scope") == target.get("update_scope"), ERROR, 409)
            require(len(self.confirmed) + len(self.pending) + len(self.preparing) - existing < _MAX_PENDING
                and activity not in self.preparing
                and not any(value.scope == scope and value.original["activity_id"] == payload["activity_id"]
                    for value in self.pending.values()), ERROR, 409)
            self.preparing.add(activity)
            marker = activity
            operation = str(uuid.uuid4())
            display = {key: payload[key] for key in _DISPLAY}
            purpose = self._purpose(pair, display, operation)
            require(purpose.recovery_target is None or purpose.recovery_target == (
                target["activity_id"], target["presentation_id"], target["presentation_generation"]), ERROR, 403)
            consent = await live_activity_consent_generation(pair,
                service_current=lambda: self._purpose(pair, display, operation) is purpose)
            require(consent.revision == payload["consent_revision"], ERROR, 403)
            deadline = now + 15
            attempt, evidence_expires, verify, guard, _key, spki = await self._authorities(
                pair, purpose, display, operation, target, consent, deadline, wall_end, existing_only=False)
            wall = self.neutral._wall_ms()
            display_end = purpose.original.expires_ms
            original = validate_original({**target, "version": 1, "token_role": ROLE,
                "operation_id": operation, "role_core_key_thumbprint": hashlib.sha256(spki).hexdigest(),
                "owner_binding_sha256": attempt.original["owner_binding"],
                "device_binding_sha256": attempt.original["device_binding"],
                "source_binding_sha256": digest(["DJC-DIRECT-RICH-SOURCE-V1", dict(purpose.context.source)]),
                "session_binding_sha256": purpose.original.session_hash,
                "consent_generation": consent.operation_id, "original_authorize_request_sha256": purpose.original.request_hash,
                "attributes_utf8_sha256": attributes, "issued_at_ms": wall,
                "expires_at_ms": min(display_end, evidence_expires, wall_end,
                    wall + int((deadline - self.service.monotonic()) * 1000)),
                "original_activity_expires_at_ms": display_end}, wall)
            reply = await self.neutral.transport.post_activity_target("challenge", original,
                attempt.credentials.original[1], guard=guard, deadline=deadline)
            require(reply.status == 200, ERROR, 503)
            await verify()
            wall = self.neutral._wall_ms()
            signing_transcripts(original, reply.body, now_ms=wall, paired_evidence_expires_ms=evidence_expires)
            deadline = min(deadline, self.service.monotonic() + (reply.body["deadline_ms"] - wall) / 1000)
            challenge_id = reply.body["challenge_id"]
            require(challenge_id not in self.pending, ERROR, 503)
            pending = _Pending(scope, display, original, dict(reply.body), payload["attributes_utf8_b64u"],
                consent, deadline)
            self.pending[challenge_id] = pending
            return {"contract_version": 1, "original": dict(original), "challenge": dict(reply.body)}
        finally:
            self.preparing.discard(marker)
            pair.retire()

    def _subscribe_updates(self, target, activity, purpose, registered_ms, attempt=0):
        """Repair only a local subscription. Never replay a registration or source event."""
        from .native_live_activity_update import ExistingActivityUpdates
        if attempt:
            target.subscription_retry = None
            if (self.confirmed.get(activity) is not target or target.retired
                    or target.updates is not None or not purpose.context):
                return
            try:
                target.current()
                if (self._purpose(target.pair, target.display, target.original["operation_id"]) is not purpose
                        or purpose.context.broadcast is not target.broadcast):
                    return
            except Exception:
                return
        try:
            target.updates = ExistingActivityUpdates(target, activity, purpose, registered_ms=registered_ms)
        except Exception:
            # A confirmed end target remains valid even when update delivery is
            # unavailable. Keep at most one callback until the original expiry.
            if not attempt:
                _LOGGER.warning("Live Activity update subscription unavailable phase=subscribe")
            loop = asyncio.get_running_loop()
            args = (target, activity, purpose, registered_ms, attempt + 1)
            if not attempt:
                target.subscription_retry = loop.call_soon(self._subscribe_updates, *args)
            else:
                delay = min(60, 2 ** min(attempt - 1, 6))
                if self.service.monotonic() + delay < target.clock_end:
                    target.subscription_retry = loop.call_later(delay, self._subscribe_updates, *args)

    async def confirm(self, payload, headers):
        self._selected()
        challenge_id, token, proof = (payload[key] for key in ("challenge_id", "apns_token", "apple_proof"))
        require(original_uuid(challenge_id) and type(token) is str and re.fullmatch(r"(?:[a-f0-9]{2}){16,2048}", token)
            and type(proof) is dict and proof.keys() == {"key_id_b64", "public_key_spki_b64", "assertion_b64", "bundle_version"}
            and type(proof["bundle_version"]) is str and re.fullmatch(r"[0-9]{1,18}", proof["bundle_version"]), "invalid_request")
        _b64(proof["key_id_b64"], 32, 32)
        _b64(proof["public_key_spki_b64"], 91, 91)
        _b64(proof["assertion_b64"], 1, 2048)
        pair = self.neutral._activity_pair(headers)
        pair.activity_cache_continuity = True
        marker = None
        retained = False
        try:
            pending = self.pending.get(challenge_id)
            require(pending is not None and pending.scope == self.neutral._pair_key(pair)
                and self.service.monotonic() < pending.deadline, ERROR, 403)
            original = pending.original
            require(hashlib.sha256(bytes.fromhex(token)).hexdigest() == original["native_token_sha256"], ERROR, 403)
            activity = (pending.scope, original["activity_id"])
            require(activity not in self.preparing, ERROR, 409)
            self.preparing.add(activity)
            marker = activity
            del self.pending[challenge_id]  # No replay after unknown upstream result.
            self.confirming[activity] = pending  # Immutable negative witness; no token or Apple proof.
            operation = original["operation_id"]
            purpose = self._purpose(pair, pending.display, operation)
            attempt, evidence_expires, verify, guard, key, spki = await self._authorities(
                pair, purpose, pending.display, operation, original, pending.consent, pending.deadline,
                pending.challenge["deadline_ms"], existing_only=True)
            role_bytes, first_role_bytes = signing_transcripts(original, pending.challenge,
                now_ms=self.neutral._wall_ms(), paired_evidence_expires_ms=evidence_expires)
            require(hashlib.sha256(spki).hexdigest() == original["role_core_key_thumbprint"], ERROR, 403)
            signed = {"version": 1, "original": original, "challenge_id": challenge_id,
                "role_core_public_key_spki_b64": base64.b64encode(spki).decode(),
                "role_core_signature_b64url": _sign(key, role_bytes), "apple_proof": proof,
                "attributes_utf8_b64u": pending.attributes, "apns_token": token}
            if first_role_bytes is not None:
                signed["neutral_core_signature_b64url"] = _sign(attempt.key, first_role_bytes)
            reply = await self.neutral.transport.post_activity_target("confirm", signed,
                attempt.credentials.original[1], guard=guard, deadline=pending.deadline)
            await verify()
            expected = {key: original[key] for key in ("activity_id", "presentation_id",
                "presentation_generation", "consent_generation", "apns_environment")}
            if "update_scope" in original:
                expected["update_scope"] = original["update_scope"]
            expected.update(version=1, state="registered", token_role=ROLE,
                registration_operation_id=operation, expires_at_ms=original["original_activity_expires_at_ms"])
            require(reply.status == 200 and type(reply.body) is dict and type(reply.body.get("version")) is int
                and reply.body == expected, ERROR, 503)
            from .native_live_activity_terminal import ConfirmedActivityTarget
            context = purpose.context
            target = ConfirmedActivityTarget(self, pair, pending.scope, pending.display, original, pending.consent,
                context.manager, context.broadcast, context.owner, purpose.mono_end)
            previous = self.confirmed.get(activity)
            if previous is not None:
                previous.close()
            pair.on_retire = target.close
            target.expiration = asyncio.get_running_loop().call_later(
                float(purpose.mono_end - self.service.monotonic()), target.close)
            self.confirmed[activity] = target
            if original.get("update_scope") in UPDATE_SCOPES:
                self._subscribe_updates(target, activity, purpose, self.neutral._wall_ms())
            retained = True
            return expected
        finally:
            self.confirming.pop(marker, None)
            self.preparing.discard(marker)
            if not retained:
                pair.retire()
