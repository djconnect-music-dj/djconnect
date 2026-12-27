"""Ordinary paired app-key enrollment. A verified role carries no target or send authority."""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
import re
import uuid

from .direct_rich_wire import HASH, IDENTIFIER, PURPOSE_MS, canonical, original_uuid, safe_integer
from .ha_urls import async_ha_remote_url
from .host_wake_api_wire import NATIVE
from .host_wake_child_store import MAX_CHILDREN
from .host_wake_ordinary_target_wire import OrdinaryHostWakeTarget
from .host_wake_ordinary_wire import (
    paired_https_origin_digest,
    paired_origin_signing_transcript,
    role_signing_transcript,
)
from .host_wake_ordinary_witness import ERROR, OrdinaryHostWakeWitness
from .host_wake_proxy_attempt import role_owner_bindings
from .host_wake_proxy_wire import decoded_base64
from .native_live_activity_consent import live_activity_withdrawn_generation, require_live_activity_withdrawal
from .native_paired_transport import _b64, _sign
from .surface_push_contract import require

_FIELDS = {
    "witness/challenge": {"session_id", "purpose_id", "original_authorize_request_sha256",
        "consent_revision", "transport_operation_id", "platform", "apns_environment"},
    "witness/confirm": {"operation_id", "apple_proof"},
    "role/challenge": {"operation_id", "native_key_id_b64", "host_installation_id"},
    "role/complete": {"operation_id", "neutral_apple_proof"},
    "witness/renew/challenge": {"operation_id"},
    "witness/renew/confirm": {"operation_id", "apple_proof"},
    "origin/challenge": {"operation_id"},
    "origin/confirm": {"operation_id", "apple_proof"},
    "target/challenge": {"operation_id", "native_token_sha256"},
    "target/confirm": {"operation_id", "apns_token_b64", "native_assertion_b64"},
}
OPERATIONS = {action: (fields, 16_384 if action in {"role/complete", "target/confirm"} else 4096)
              for action, fields in _FIELDS.items()}
OPTIONAL_FIELDS = {
    "role/challenge": {"resume", "selected_ha_origin_sha256"},
    "role/complete": {"native_attestation_b64", "native_assertion_b64"},
    "target/challenge": {"retain_session"},
}
_DISPLAY_FIELDS = ("session_id", "purpose_id", "original_authorize_request_sha256")
_NATIVE_FIELDS = ("transport_operation_id", "platform", "apns_environment")
_DISPLAY_DIGEST_FIELDS = ("session_binding_sha256", "consent_generation", "original_authorize_request_sha256")
_ROLE_BINDINGS = (*_DISPLAY_DIGEST_FIELDS, "role_core_key_thumbprint")
_RENEW_PHASES = {"witness/renew/challenge", "witness/renew/confirm"}
_ORIGIN_PHASES = {"origin/challenge", "origin/confirm"}
_TARGET_PHASES = {"target/challenge", "target/confirm"}
_TARGET_POLICIES = ("identity_policy_sha256", "deployment_policy_sha256")


def _closed(value, expected, extra=()):
    require(type(value) is dict and value.keys() == set(expected) | set(extra)
        and all(type(value[name]) is type(item) and value[name] == item for name, item in expected.items()), ERROR, 503)


@dataclass(repr=False)
class _OriginalRole:
    scope: tuple
    witness: OrdinaryHostWakeWitness
    first_role: bool | None = None
    resume_origin: str | None = None
    offer: dict | None = None
    challenge: dict | None = None
    neutral_identity: tuple[str, str] | None = None
    bundle_build: str | None = None
    receipt: dict | None = None
    successor: OrdinaryHostWakeWitness | None = None
    origin_started: bool = False
    origin_challenge: _OriginChallenge | None = None
    origin_receipt: dict | None = None
    target: _TargetAttempt | None = None


@dataclass(frozen=True, repr=False)
class _OriginChallenge:
    original: dict
    challenge: dict
    deadline: float


@dataclass(frozen=True, repr=False)
class _OriginAuthority:
    claims: dict
    expires_at_ms: int
    token: str
    role_key: object
    verify: Callable[[], Awaitable[None]]
    guard: Callable[[], bool]


@dataclass(repr=False)
class _TargetAttempt:
    operation_id: str
    purpose_expires_at_ms: int
    binding: OrdinaryHostWakeTarget | None = None
    challenge: dict | None = None
    deadline: float | None = None
    state: str = "preparing"
    receipt: dict | None = None
    wake: object = None
    expired_proofs: frozenset[str] | None = None

    def require_successor(self, role, binding, now):
        require(self.state == "expired" and self.wake is None and self.expired_proofs is not None
            and self.binding.retain_session and binding.retain_session
            and self.receipt["transport_expires_at_ms"] <= now < self.purpose_expires_at_ms
            and role.first_role is False and role.resume_origin is not None
            and self.binding.role_operation_id == binding.role_operation_id
            and self.expired_proofs.isdisjoint(_proof_ids(role)), ERROR, 409)
        old, fresh = self.binding.challenge_request(), binding.challenge_request()
        original, successor = old["native_original"], fresh["native_original"]
        # Compare the complete immutable native and paired coordinates. Only
        # the registration operation and fresh issue/challenge windows move.
        require(successor["operation_id"] != self.operation_id
            and successor == {**original, "operation_id": successor["operation_id"],
                "original_wake_issued_at_ms": successor["original_wake_issued_at_ms"]}
            and fresh["current_witness"] == {**old["current_witness"],
                **{k: fresh["current_witness"][k] for k in ("operation_id", "issued_at_ms", "expires_at_ms")}},
            ERROR, 409)


def _proof_ids(role):
    return frozenset((role.witness.operation, role.successor.operation,
        role.receipt["offer_id"], role.origin_receipt["challenge_id"]))


class OrdinaryHostWakeEnrollment:
    """Keep the authenticated original separate from the SDK and upstream replies."""

    def __init__(self, neutral):
        self.neutral = neutral
        self.service = neutral.service
        self.originals = {}
        self.withdrawals = {}
        self.targets = {}

    def _selected(self):
        self.neutral.custody.selected()
        require(self.service._ordinary_host_wake is self and self.service._paired_transport is self.neutral, ERROR, 503)

    def _discard(self, operation):
        original = self.originals.pop(operation, None)
        if original is not None:
            original.origin_challenge = original.neutral_identity = None
            original.origin_receipt = None
            if original.target is not None:
                original.target.challenge = None
                if original.target.wake is not None:
                    original.target.wake.close()
                    original.target.wake = None
                if original.target.state in ("preparing", "prepared", "confirming"):
                    original.target.state = "retired"
            if original.successor is not None:
                original.successor.close()
            original.witness.close()

    def close(self):
        for operation in tuple(self.originals):
            self._discard(operation)
        for task in self.withdrawals.values():
            task.cancel()
        self.targets.clear()

    def withdraw_pair_consent(self, pair, off_receipt, headers):
        scope = self.neutral._pair_key(pair)
        revision = off_receipt["revision"]
        for operation, original in tuple(self.originals.items()):
            consent = original.witness.consent
            if original.scope == scope and (consent is None or consent.revision < revision):
                self._discard(operation)
        off_operation = off_receipt.get("operation_id")
        identity = (scope, off_operation)
        if revision <= 1 or not original_uuid(off_operation) or identity in self.withdrawals:
            return
        # ActivityKit may retain the request pair for its own negative route.
        # This independent task owns only its authenticated capture.
        negative = None
        try:
            negative = self.neutral._activity_pair(headers)
            require(negative.registration is pair.registration and negative.acknowledgement is pair.acknowledgement,
                ERROR, 403)
            work = self._publish_withdrawal(negative, off_operation, revision)
            try:
                task = negative.hass.async_create_task(work)
            except Exception:
                work.close()
                raise
        except Exception:
            if negative is not None:
                negative.retire()
            return
        self.withdrawals[identity] = task

        def finish(_task):
            self.withdrawals.pop(identity, None)
            negative.retire()

        task.add_done_callback(finish)

    async def _publish_withdrawal(self, pair, operation_id, revision):
        neutral = self.neutral
        epoch = neutral._epoch
        deadline = self.service.monotonic() + 15

        def guard():
            self._selected()
            require(neutral._epoch is epoch and pair.current() and self.service.monotonic() < deadline,
                ERROR, 403)
            return True

        try:
            async with asyncio.timeout(15):
                consent = await live_activity_withdrawn_generation(pair, operation_id=operation_id,
                    revision=revision, service_current=guard)
                attempt, expires_at_ms, pair_current = await neutral.registered_ios_withdrawal_evidence(pair)
                await pair_current()
                await require_live_activity_withdrawal(pair, consent, operation_id, service_current=guard)
                require(neutral._wall_ms() < expires_at_ms, ERROR, 403)
                reply = await neutral.transport.post_host_wake_witness("withdraw", {
                    "version": 1, "transport_operation_id": attempt.original["operation_id"],
                    "consent_generation": consent.operation_id,
                }, attempt.credentials.original[1], guard=guard, deadline=deadline)
                guard()
                require(reply.status == 200, ERROR, 503)
                _closed(reply.body, {"version": 1, "state": "withdrawn"})
        except Exception:
            # Local OFF remains committed even if the relay does not acknowledge it.
            return

    def _expire_transport(self, operation, wake):
        # Only the natural lease timeout may release a registered target. A
        # prior close (withdrawal, provider rejection, lost owner) cancels it.
        if wake.closed:
            return
        role = self.originals.get(operation)
        target = wake.target
        wall = self.neutral._wall_ms()
        if (role is wake.role and role.target is target and target.wake is wake
                and target.state == "registered" and wake.retained_session
                and target.receipt["transport_expires_at_ms"] == wake.wall_end
                and self.service.monotonic() >= wake.deadline and wake.wall_end <= wall < target.purpose_expires_at_ms
                and self.targets.get(wake.original["core_purpose_id"]) is target):
            target.expired_proofs = _proof_ids(role)
            target.state = "expired"
        wake.close()
        if role is wake.role:
            self._discard(operation)

    def _retire_expired(self):
        now, wall = self.service.monotonic(), self.neutral._wall_ms()
        for operation, original in tuple(self.originals.items()):
            witness = original.witness
            wake = original.target.wake if original.target is not None else None
            if wake is not None and wake.retained_session and not wake.closed:
                if now >= wake.deadline and wall >= wake.wall_end:
                    wake.expire_transport()
                continue  # The registered lease owns its own expiry and revocation fence.
            if (witness.state == "closed" or now >= witness.deadline or wall >= witness.wall_end
                    or witness.pair is None or not witness.pair.current()):
                self._discard(operation)
        for purpose_id, target in tuple(self.targets.items()):
            if wall >= target.purpose_expires_at_ms:
                del self.targets[purpose_id]

    async def perform(self, action, payload, headers):
        self._selected()
        self._retire_expired()
        pair = self.neutral._activity_pair(headers)
        if action == "witness/challenge":
            return await self._begin(pair, payload)
        try:
            operation = payload["operation_id"]
            require(original_uuid(operation), "invalid_request")
            original = self.originals.get(operation)
            phases = {"witness/confirm": "challenged", "role/challenge": "offered", "role/complete": "role_challenged"}
            require(original is not None and original.witness.retains_pair(pair)
                and original.scope == self.neutral._pair_key(pair), ERROR, 403)
            if action in _RENEW_PHASES:
                require(original.witness.state == "role_verified", ERROR, 409)
                if action == "witness/renew/challenge":
                    return await self._successor_challenge(original, headers)
                return await self._successor_confirm(original, payload["apple_proof"])
            if action in _ORIGIN_PHASES:
                require(original.witness.state == "role_verified" and original.successor is not None
                    and original.successor.state == "verified", ERROR, 409)
                if action == "origin/challenge":
                    return await self._origin_challenge(original, pair)
                return await self._origin_confirm(original, pair, payload["apple_proof"])
            if action in _TARGET_PHASES:
                require(original.witness.state == "role_verified" and original.successor is not None
                    and original.successor.state == "verified" and original.origin_receipt is not None, ERROR, 409)
                if action == "target/challenge":
                    retain_session = payload.get("retain_session", False)
                    require(type(retain_session) is bool, "invalid_request")
                    return await self._target_challenge(original, pair, payload["native_token_sha256"], retain_session)
                return await self._target_confirm(original, pair, payload)
            require(original.witness.state == phases[action], ERROR, 409)
            try:
                callback = {"witness/confirm": self._confirm, "role/challenge": self._role_challenge,
                            "role/complete": self._role_complete}[action]
                return await callback(original, payload)
            except BaseException:
                self._discard(operation)
                raise
        finally:
            pair.retire()

    async def _successor_challenge(self, role, headers):
        first = role.witness
        require(role.successor is None and not role.origin_started and role.receipt is not None
            and role.neutral_identity is not None and first.consent is not None, ERROR, 409)
        pair = self.neutral._activity_pair(headers)
        try:
            successor = OrdinaryHostWakeWitness(self.neutral, pair, display=first.display, **first.native)
            role.successor = successor
            pair.on_retire = lambda: self._discard(first.operation)
            return await successor.offer(consent_revision=first.consent.revision, predecessor=first)
        except BaseException:
            pair.retire()
            raise

    async def _successor_confirm(self, role, proof):
        successor = role.successor
        require(successor is not None and successor.state == "challenged", ERROR, 409)
        require(type(proof) is dict and proof.keys() == {
                "key_id_b64", "public_key_spki_b64", "assertion_b64", "bundle_version"}
            and (proof["key_id_b64"], proof["public_key_spki_b64"]) == role.neutral_identity
            and proof["bundle_version"] == role.bundle_build, "invalid_request")
        result = await successor.confirm(proof, retain_for_role=True)
        require(self.originals.get(role.witness.operation) is role
            and role.successor is successor and successor.state == "verified", ERROR, 403)
        return result

    @staticmethod
    async def _origin_digest(pair):
        return paired_https_origin_digest(await async_ha_remote_url(pair.hass, {**pair.data, **pair.options}))

    async def _origin_authority(self, role, pair, *, deadline, wall_end, registered_wake=None):
        first, witness, receipt = role.witness, role.successor, role.receipt
        require(witness is not None and receipt is not None, ERROR, 403)

        def guard():
            self._selected()
            require(self.originals.get(first.operation) is role and first.state == "role_verified"
                and role.successor is witness and witness.state == "verified" and role.receipt is receipt
                and witness.retains_pair(pair)
                and role.scope == self.neutral._pair_key(pair) and self.service.monotonic() < deadline
                and self.neutral._wall_ms() < wall_end, ERROR, 403)
            if registered_wake is None:
                require(witness._display_current() is witness.purpose, ERROR, 403)
            else:
                registered_wake._current()
            return True

        guard()
        attempt, neutral, verify, _purpose_current, key, spki = await witness._authority(existing_only=True,
            target_current=guard if registered_wake is not None else None)
        guard()
        origin = await self._origin_digest(pair)
        guard()
        require(role.resume_origin is None or origin == role.resume_origin, ERROR, 403)
        require(sha256(spki).hexdigest() == receipt["role_core_key_thumbprint"], ERROR, 403)
        return _OriginAuthority(claims={"version": 1, "ha_install_id": neutral["ha_install_id"],
            "transport_operation_id": neutral["operation_id"], "pairing_generation": neutral["pairing_generation"],
            "role_operation_id": receipt["role_operation_id"], "selected_ha_origin_sha256": origin,
            **{name: witness.original[name] for name in _DISPLAY_DIGEST_FIELDS}},
            expires_at_ms=min(neutral["evidence_expires_at_ms"], witness.purpose.original.expires_ms,
                wall_end if registered_wake is not None else min(witness.wall_end, receipt["expires_at_ms"])),
            token=attempt.credentials.original[1], role_key=key, verify=verify, guard=guard)

    def _capture_origin_challenge(self, role, original, challenge):
        witness = role.successor
        require(witness is not None, ERROR, 403)
        wall = self.neutral._wall_ms()
        paired_origin_signing_transcript(challenge, original, now_ms=wall, original_deadline_ms=witness.wall_end)
        return _OriginChallenge(dict(original), dict(challenge), min(witness.deadline,
            self.service.monotonic() + (challenge["expires_at_ms"] - wall) / 1000))

    async def _recheck_origin(self, pair, authority):
        await authority.verify()
        authority.guard()
        require(await self._origin_digest(pair) == authority.claims["selected_ha_origin_sha256"], ERROR, 403)
        authority.guard()

    async def _sign_origin(self, role, pair, captured):
        authority = await self._origin_authority(role, pair, deadline=captured.deadline,
            wall_end=captured.challenge["expires_at_ms"])
        _closed(captured.original, authority.claims, ("issued_at_ms", "expires_at_ms"))
        await self._recheck_origin(pair, authority)
        transcript = paired_origin_signing_transcript(captured.challenge, captured.original,
            now_ms=self.neutral._wall_ms(), original_deadline_ms=authority.expires_at_ms)
        signature = _sign(authority.role_key, transcript)
        authority.guard()
        return signature, authority

    async def _origin_challenge(self, role, pair):
        witness = role.successor
        require(witness is not None, ERROR, 403)
        require(not role.origin_started, ERROR, 409)
        role.origin_started = True
        authority = await self._origin_authority(role, pair, deadline=witness.deadline, wall_end=witness.wall_end)
        wall = self.neutral._wall_ms()
        require(wall < authority.expires_at_ms, ERROR, 403)
        original = {**authority.claims, "issued_at_ms": wall, "expires_at_ms": authority.expires_at_ms}
        await self._recheck_origin(pair, authority)
        reply = await self.neutral.transport.post_host_wake_witness("origin/challenge", {"version": 1,
            "original": original, "current_witness": dict(witness.original)}, authority.token,
            guard=authority.guard, deadline=witness.deadline)
        authority.guard()
        require(reply.status == 200 and type(reply.body) is dict, ERROR, 503)
        captured = self._capture_origin_challenge(role, original, reply.body)
        await self._recheck_origin(pair, authority)
        require(self.service.monotonic() < captured.deadline
            and self.neutral._wall_ms() < captured.challenge["expires_at_ms"], ERROR, 403)
        role.origin_challenge = captured
        return {"version": 1, "original": dict(captured.original), "challenge": dict(captured.challenge)}

    async def _origin_confirm(self, role, pair, proof):
        captured = role.origin_challenge
        witness = role.successor
        require(captured is not None and witness is not None, ERROR, 409)
        require(type(proof) is dict and proof.keys() == {"key_id_b64", "public_key_spki_b64", "assertion_b64"}
            and (proof["key_id_b64"], proof["public_key_spki_b64"]) == role.neutral_identity, "invalid_request")
        _b64(proof["assertion_b64"], 1, 2048)
        role.origin_challenge = None
        role.neutral_identity = None
        signature, authority = await self._sign_origin(role, pair, captured)
        reply = await self.neutral.transport.post_host_wake_witness("origin/confirm", {
            "version": 1, "original": captured.original, "current_witness": dict(witness.original),
            "challenge": captured.challenge, "core_signature_b64url": signature, "apple_proof": proof,
        }, authority.token, guard=authority.guard, deadline=captured.deadline)
        await self._recheck_origin(pair, authority)
        require(reply.status == 200, ERROR, 503)
        _closed(reply.body, {"version": 1, "state": "verified", "challenge_id": captured.challenge["challenge_id"],
            "selected_ha_origin_sha256": captured.original["selected_ha_origin_sha256"],
            "expires_at_ms": captured.original["expires_at_ms"]})
        role.origin_receipt = dict(reply.body)
        return dict(reply.body)

    async def _target_policy(self, role, pair, authority):
        witness, origin = role.successor, role.origin_receipt
        require(witness is not None and origin is not None
            and authority.claims["selected_ha_origin_sha256"] == origin["selected_ha_origin_sha256"], ERROR, 403)
        retained = {"version": 1, "role_operation_id": role.receipt["role_operation_id"],
            "origin_challenge_id": origin["challenge_id"], "selected_ha_origin_sha256": origin["selected_ha_origin_sha256"]}
        current_witness = dict(witness.original)
        await self._recheck_origin(pair, authority)
        reply = await self.neutral.transport.post_host_wake_target("policy", {**retained, "current_witness": current_witness},
            authority.token, guard=authority.guard, deadline=witness.deadline)
        await self._recheck_origin(pair, authority)
        require(reply.status == 200, ERROR, 503)
        _closed(reply.body, {**retained, "state": "qualified",
            "current_witness_sha256": sha256(canonical(current_witness)).hexdigest()}, (*_TARGET_POLICIES, "expires_at_ms"))
        require(all(type(reply.body[name]) is str and HASH.fullmatch(reply.body[name]) for name in _TARGET_POLICIES)
            and safe_integer(reply.body["expires_at_ms"]) and self.neutral._wall_ms() < reply.body["expires_at_ms"]
            <= min(authority.expires_at_ms, origin["expires_at_ms"]), ERROR, 503)
        return reply.body

    async def _target_challenge(self, role, pair, token_hash, retain_session=False):
        require(type(token_hash) is str and HASH.fullmatch(token_hash), "invalid_request")
        witness, origin = role.successor, role.origin_receipt
        require(witness is not None and origin is not None, ERROR, 409)
        purpose = witness._display_current()
        parent = purpose.original
        wall = self.neutral._wall_ms()
        require(purpose is witness.purpose and parent.issued_ms <= wall < min(parent.expires_ms,
            origin["expires_at_ms"]), ERROR, 403)
        previous = self.targets.get(parent.purpose_id)
        require(role.target is None and (len(self.targets) < MAX_CHILDREN if previous is None
            else previous.state == "expired" and retain_session), ERROR, 409)
        attempt = _TargetAttempt(str(uuid.uuid4()), parent.expires_ms)
        self.targets[parent.purpose_id] = role.target = attempt
        try:
            authority = await self._origin_authority(role, pair, deadline=witness.deadline,
                wall_end=min(witness.wall_end, origin["expires_at_ms"]))
            policy = await self._target_policy(role, pair, authority)
            receipt = role.receipt
            original = {**role_owner_bindings(pair, parent, purpose.context),
                **{name: policy[name] for name in _TARGET_POLICIES},
                "version": NATIVE, "core_purpose_id": parent.purpose_id, "operation_id": attempt.operation_id,
                "generation": purpose.generation, "revision": 1, "token_role": "host_app_wake",
                "target": {"host_bundle_id": "dev.djconnect.ios", "installation_id": receipt["host_installation_id"]},
                "selected_ha_origin_sha256": origin["selected_ha_origin_sha256"], "native_token_sha256": token_hash,
                **{name: receipt[name] for name in ("platform", "apns_environment", "native_key_id_b64")},
                "original_wake_issued_at_ms": wall, "original_wake_expires_at_ms": min(parent.expires_ms, wall + PURPOSE_MS),
                "original_display_expires_at_ms": parent.expires_ms}
            binding = OrdinaryHostWakeTarget.bind(original, role=receipt, role_witness=role.witness.original,
                current_witness=witness.original, purpose_id=parent.purpose_id, display_expires_at_ms=parent.expires_ms,
                now_ms=self.neutral._wall_ms(), retain_session=retain_session)
            if previous is not None:
                previous.require_successor(role, binding, self.neutral._wall_ms())
        except BaseException:
            # Policy is read-only. Retain the latch only once the relay may have issued a target challenge.
            if self.targets.get(parent.purpose_id) is attempt:
                if previous is None:
                    del self.targets[parent.purpose_id]
                else:
                    self.targets[parent.purpose_id] = previous
            if role.target is attempt:
                role.target = None
            raise

        def guard():
            authority.guard()
            require(self.neutral._wall_ms() < policy["expires_at_ms"], ERROR, 403)
            return True

        request = binding.challenge_request()
        reply = await self.neutral.transport.post_host_wake_target("challenge", request, authority.token,
            guard=guard, deadline=witness.deadline)
        await self._recheck_origin(pair, authority)
        guard()
        require(reply.status == 200 and type(reply.body) is dict, ERROR, 503)
        now = self.neutral._wall_ms()
        binding.signing_transcript(reply.body, now_ms=now)
        require(reply.body["expires_at_ms"] <= min(policy["expires_at_ms"], origin["expires_at_ms"]), ERROR, 503)
        attempt.binding, attempt.challenge = binding, dict(reply.body)
        attempt.deadline = min(witness.deadline, self.service.monotonic() + (reply.body["expires_at_ms"] - now) / 1000)
        attempt.state = "prepared"
        return {**request, "challenge": dict(attempt.challenge)}

    async def _target_confirm(self, role, pair, payload):
        attempt = role.target
        require(attempt is not None and attempt.state == "prepared" and attempt.binding is not None
            and attempt.challenge is not None and attempt.deadline is not None, ERROR, 409)
        command = attempt.binding.register_command(decoded_base64(payload["apns_token_b64"], 16, 2048))
        _b64(payload["native_assertion_b64"], 1, 2048)
        challenge = attempt.challenge
        attempt.state, attempt.challenge = "confirming", None
        try:
            authority = await self._origin_authority(role, pair, deadline=attempt.deadline,
                wall_end=challenge["expires_at_ms"])
            require(role.origin_receipt is not None and authority.claims["selected_ha_origin_sha256"]
                == role.origin_receipt["selected_ha_origin_sha256"], ERROR, 403)
            await self._recheck_origin(pair, authority)
            transcript = attempt.binding.signing_transcript(challenge, now_ms=self.neutral._wall_ms())
            request = {**attempt.binding.challenge_request(), "challenge_id": challenge["challenge_id"],
                "command": command, "core_signature_b64url": _sign(authority.role_key, transcript),
                "native_assertion_b64": payload["native_assertion_b64"]}
            authority.guard()
        except BaseException:
            attempt.state = "retired"
            raise

        attempt.state = "unknown"
        reply = await self.neutral.transport.post_host_wake_target("confirm", request, authority.token,
            guard=authority.guard, deadline=attempt.deadline)
        await self._recheck_origin(pair, authority)
        receipt = attempt.binding.registered_receipt(reply.status, reply.body, reply.target_request_sha256, command,
            lease_expires_at_ms=challenge.get("lease_expires_at_ms"))
        attempt.state, attempt.receipt = "registered", receipt
        from .host_wake_ordinary_events import OrdinaryLiveActivityWake
        attempt.wake = OrdinaryLiveActivityWake(self, role, attempt)
        return dict(receipt)

    async def _begin(self, pair, payload):
        witness = None
        try:
            display = {name: payload[name] for name in _DISPLAY_FIELDS}
            require(type(display["session_id"]) is str and IDENTIFIER.fullmatch(display["session_id"])
                and original_uuid(display["purpose_id"]) and type(display["original_authorize_request_sha256"]) is str
                and HASH.fullmatch(display["original_authorize_request_sha256"]), "invalid_request")
            require(pair.client_type == "ios" and type(payload["transport_operation_id"]) is str
                and IDENTIFIER.fullmatch(payload["transport_operation_id"])
                and payload["platform"] in ("ios", "ipados")
                and payload["apns_environment"] in ("sandbox", "production"), "invalid_request")
            scope = self.neutral._pair_key(pair)
            require(len(self.originals) < 64 and not any(item.scope == scope for item in self.originals.values()), ERROR, 409)
            witness = OrdinaryHostWakeWitness(self.neutral, pair, display=display,
                **{name: payload[name] for name in _NATIVE_FIELDS})
            self.originals[witness.operation] = _OriginalRole(scope, witness)
            pair.on_retire = lambda: self._discard(witness.operation)
            return await witness.offer(consent_revision=payload["consent_revision"])
        except BaseException:
            if witness is not None:
                self._discard(witness.operation)
            else:
                pair.retire()
            raise

    async def _send(self, witness, action, body, *, sign=None, resume_origin=None):
        attempt, _selection, verify, guard, key, spki = await witness._authority(existing_only=True)
        require(witness.original is not None
            and witness.original["role_core_key_thumbprint"] == sha256(spki).hexdigest(), ERROR, 403)
        await verify()
        if resume_origin is not None:
            require(await self._origin_digest(witness.pair) == resume_origin, ERROR, 403)
            guard()
        if sign is not None:
            body["core_signature_b64url"] = _sign(key, sign)
        reply = await witness.neutral.transport.post_host_wake_witness(
            action, body, attempt.credentials.original[1], guard=guard, deadline=witness.deadline)
        await verify()
        if resume_origin is not None:
            require(await self._origin_digest(witness.pair) == resume_origin, ERROR, 403)
            guard()
        require(reply.status == 200 and type(reply.body) is dict, ERROR, 503)
        return dict(reply.body)

    async def _confirm(self, original, payload):
        witness, proof = original.witness, payload["apple_proof"]
        require(type(proof) is dict and type(proof.get("bundle_version")) is str
                and re.fullmatch(r"[1-9][0-9]{0,15}", proof["bundle_version"]), "invalid_request")
        first_role = witness.challenge["first_role"]
        verified = await witness.confirm(proof, retain_for_role=True)
        original.first_role = first_role
        witness.state = "offering_role"
        offer = await self._send(witness, "offer", dict(witness.original))
        _closed(offer, {"version": 1, "state": "offered", "expires_at_ms": verified["expires_at_ms"]}, ("offer_id",))
        require(original_uuid(offer["offer_id"]), ERROR, 503)
        original.neutral_identity = (proof["key_id_b64"], proof["public_key_spki_b64"])
        original.bundle_build, original.offer = proof["bundle_version"], offer
        witness.state = "offered"
        return {**verified, "offer": dict(offer)}

    async def _role_challenge(self, original, payload):
        witness = original.witness
        witness.state = "preparing_role"
        _b64(payload["native_key_id_b64"], 32, 32)
        require(payload["native_key_id_b64"] != original.neutral_identity[0]
            and type(payload["host_installation_id"]) is str and IDENTIFIER.fullmatch(payload["host_installation_id"]),
            "invalid_request")
        body = {"version": 1, "offer_id": original.offer["offer_id"],
            "current_witness": dict(witness.original), "native_key_id_b64": payload["native_key_id_b64"],
            "host_installation_id": payload["host_installation_id"]}
        resume_origin = None
        if payload.keys() != _FIELDS["role/challenge"]:
            resume_origin = payload.get("selected_ha_origin_sha256")
            require(payload.get("resume") is True and type(resume_origin) is str and HASH.fullmatch(resume_origin),
                "invalid_request")
            require(original.first_role is False, ERROR, 403)
            # Only Relay can select the already verified native role for this key.
            body.update(resume=True, selected_ha_origin_sha256=resume_origin)
        else:
            require(original.first_role is True, ERROR, 403)
            body["role_operation_id"] = str(uuid.uuid4())
        claim = await self._send(witness, "role/challenge", body, resume_origin=resume_origin)
        _closed(claim, {key: value for key, value in body.items() if key != "current_witness"} | {
            "platform": witness.original["platform"], "apns_environment": witness.original["apns_environment"],
            "host_bundle_id": "dev.djconnect.ios", "signed_bundle_build": original.bundle_build},
            ("signed_environment_receipt_sha256", "nonce", "expires_at_ms", "role_operation_id"))
        require(original_uuid(claim["role_operation_id"]), ERROR, 503)
        require(type(claim["signed_environment_receipt_sha256"]) is str
            and HASH.fullmatch(claim["signed_environment_receipt_sha256"]), ERROR, 503)
        nonce = claim["nonce"]
        require(type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce), ERROR, 503)
        require(base64.urlsafe_b64encode(base64.urlsafe_b64decode(nonce + "=")).decode().rstrip("=") == nonce,
            ERROR, 503)
        require(safe_integer(claim["expires_at_ms"]) and claim["expires_at_ms"] <= witness.wall_end, ERROR, 503)
        witness._continue_until(claim["expires_at_ms"])
        original.resume_origin = resume_origin
        original.challenge = claim
        witness.state = "role_challenged"
        return {"version": 1, "original": dict(witness.original), "challenge": dict(claim)}

    async def _role_complete(self, original, payload):
        witness, proof, claim = original.witness, payload["neutral_apple_proof"], original.challenge
        witness.state = "completing_role"
        require(type(proof) is dict and proof.keys() == {"key_id_b64", "public_key_spki_b64", "assertion_b64"}
            and (proof["key_id_b64"], proof["public_key_spki_b64"]) == original.neutral_identity, "invalid_request")
        _b64(proof["assertion_b64"], 1, 2048)
        # Select proof type from the accepted challenge, never the incoming proof.
        resuming = original.resume_origin is not None
        proof_field = "native_assertion_b64" if resuming else "native_attestation_b64"
        require(payload.keys() == _FIELDS["role/complete"] | {proof_field}, "invalid_request")
        _b64(payload[proof_field], 1, 2048 if resuming else 9216)
        response = await self._send(witness, "role/complete", {
            "version": 1, "offer_id": claim["offer_id"], "role_operation_id": claim["role_operation_id"],
            "current_witness": dict(witness.original), "neutral_apple_proof": dict(proof),
            proof_field: payload[proof_field],
        }, sign=role_signing_transcript(claim, witness.original), resume_origin=original.resume_origin)
        _closed(response, {"version": 1, "state": "verified", **{key: claim[key] for key in (
            "offer_id", "role_operation_id", "apns_environment", "platform", "host_installation_id",
            "native_key_id_b64", "signed_environment_receipt_sha256")},
            **{name: witness.original[name] for name in _ROLE_BINDINGS}}, ("expires_at_ms",))
        require(safe_integer(response["expires_at_ms"]) and response["expires_at_ms"] <= witness.wall_end, ERROR, 503)
        witness._continue_until(response["expires_at_ms"])
        original.receipt = response
        original.offer = original.challenge = None
        witness.state = "role_verified"
        return dict(original.receipt)
