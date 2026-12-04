"""Ordinary paired app-key enrollment. A verified role carries no target or send authority."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from hashlib import sha256
import re
import uuid

from .direct_rich_wire import HASH, IDENTIFIER, original_uuid, safe_integer
from .ha_urls import async_ha_remote_url
from .host_wake_ordinary_wire import (
    paired_https_origin_digest,
    paired_origin_signing_transcript,
    role_signing_transcript,
)
from .host_wake_ordinary_witness import ERROR, OrdinaryHostWakeWitness
from .native_live_activity_consent import live_activity_withdrawn_generation, require_live_activity_withdrawal
from .native_paired_transport import _b64, _sign
from .surface_push_contract import require

_FIELDS = {
    "witness/challenge": {"session_id", "purpose_id", "original_authorize_request_sha256",
        "consent_revision", "transport_operation_id", "platform", "apns_environment"},
    "witness/confirm": {"operation_id", "apple_proof"},
    "role/challenge": {"operation_id", "native_key_id_b64", "host_installation_id"},
    "role/complete": {"operation_id", "neutral_apple_proof", "native_attestation_b64"},
}
OPERATIONS = {action: (fields, 16_384 if action == "role/complete" else 4096)
              for action, fields in _FIELDS.items()}
_DISPLAY_FIELDS = ("session_id", "purpose_id", "original_authorize_request_sha256")
_NATIVE_FIELDS = ("transport_operation_id", "platform", "apns_environment")
_DISPLAY_DIGEST_FIELDS = ("session_binding_sha256", "consent_generation", "original_authorize_request_sha256")
_ROLE_BINDINGS = (*_DISPLAY_DIGEST_FIELDS, "role_core_key_thumbprint")


def _closed(value, expected, extra=()):
    require(type(value) is dict and value.keys() == set(expected) | set(extra)
        and all(type(value[name]) is type(item) and value[name] == item for name, item in expected.items()), ERROR, 503)


@dataclass(repr=False)
class _OriginalRole:
    scope: tuple
    witness: OrdinaryHostWakeWitness
    offer: dict | None = None
    challenge: dict | None = None
    neutral_identity: tuple[str, str] | None = None
    bundle_build: str | None = None
    receipt: dict | None = None
    origin_signed: bool = False


class OrdinaryHostWakeEnrollment:
    """Keep the authenticated original separate from the SDK and upstream replies."""

    def __init__(self, neutral):
        self.neutral = neutral
        self.service = neutral.service
        self.originals = {}
        self.withdrawals = {}

    def _selected(self):
        self.neutral.custody.selected()
        require(self.service._ordinary_host_wake is self and self.service._paired_transport is self.neutral, ERROR, 503)

    def _discard(self, operation):
        original = self.originals.pop(operation, None)
        if original is not None:
            original.witness.close()

    def close(self):
        for operation in tuple(self.originals):
            self._discard(operation)
        for task in self.withdrawals.values():
            task.cancel()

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
            negative = self.neutral._pair(headers)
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

    def _retire_expired(self):
        now, wall = self.service.monotonic(), self.neutral._wall_ms()
        for operation, original in tuple(self.originals.items()):
            witness = original.witness
            if (witness.state == "closed" or now >= witness.deadline or wall >= witness.wall_end
                    or witness.pair is None or not witness.pair.current()):
                self._discard(operation)

    async def perform(self, action, payload, headers):
        self._selected()
        self._retire_expired()
        pair = self.neutral._pair(headers)
        if action == "witness/challenge":
            return await self._begin(pair, payload)
        try:
            operation = payload["operation_id"]
            require(original_uuid(operation), "invalid_request")
            original = self.originals.get(operation)
            phases = {"witness/confirm": "challenged", "role/challenge": "offered", "role/complete": "role_challenged"}
            retained = original.witness.pair if original is not None else None
            require(retained is not None and pair.current() and retained.current()
                and pair.registration is retained.registration and pair.acknowledgement is retained.acknowledgement
                and original.scope == self.neutral._pair_key(pair), ERROR, 403)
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

    async def sign_paired_origin(self, operation, challenge, claimed_original, headers):
        """Private role proof seam for the future authenticated relay challenge owner.

        No public route calls this. The issuer must own and consume the challenge
        and verify the corresponding Apple assertion before accepting an origin.
        """
        self._selected()
        self._retire_expired()
        require(original_uuid(operation) and type(challenge) is dict and type(claimed_original) is dict,
            "invalid_request")
        challenge, claimed_original = dict(challenge), dict(claimed_original)
        role = self.originals.get(operation)
        require(role is not None and role.receipt is not None, ERROR, 403)
        witness, receipt = role.witness, role.receipt
        wall = self.neutral._wall_ms()
        transcript = paired_origin_signing_transcript(challenge, claimed_original, now_ms=wall,
            original_deadline_ms=witness.wall_end)
        deadline = self.service.monotonic() + (challenge["expires_at_ms"] - wall) / 1000
        pair = self.neutral._pair(headers)
        try:
            def guard():
                self._selected()
                retained = witness.pair
                require(self.originals.get(operation) is role and witness.state == "role_verified"
                    and role.receipt is receipt and retained is not None and retained.current() and pair.current()
                    and pair.registration is retained.registration and pair.acknowledgement is retained.acknowledgement
                    and role.scope == self.neutral._pair_key(pair)
                    and self.service.monotonic() < deadline
                    and self.neutral._wall_ms() < challenge["expires_at_ms"], ERROR, 403)
                require(not role.origin_signed, ERROR, 409)

            guard()
            _attempt, neutral, verify, purpose_current, key, spki = await witness._authority(existing_only=True)
            guard()
            config = {**pair.data, **pair.options}
            origin = paired_https_origin_digest(await async_ha_remote_url(pair.hass, config))
            guard()
            _closed(claimed_original, {
                "version": 1,
                "ha_install_id": neutral["ha_install_id"],
                "transport_operation_id": neutral["operation_id"],
                "pairing_generation": neutral["pairing_generation"],
                "role_operation_id": receipt["role_operation_id"],
                "selected_ha_origin_sha256": origin,
                **{name: witness.original[name] for name in _DISPLAY_DIGEST_FIELDS},
            }, ("issued_at_ms", "expires_at_ms"))
            require(claimed_original["expires_at_ms"] <= min(witness.wall_end,
                neutral["evidence_expires_at_ms"], witness.purpose.original.expires_ms, receipt["expires_at_ms"])
                and sha256(spki).hexdigest() == receipt["role_core_key_thumbprint"], ERROR, 403)
            await verify()
            guard()
            require(paired_https_origin_digest(await async_ha_remote_url(pair.hass, config)) == origin, ERROR, 403)
            guard()
            purpose_current()
            signature = _sign(key, transcript)
            guard()
            role.origin_signed = True
            return signature
        finally:
            pair.retire()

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

    @staticmethod
    async def _send(witness, action, body, *, sign=None):
        attempt, _selection, verify, guard, key, spki = await witness._authority(existing_only=True)
        require(witness.original is not None
            and witness.original["role_core_key_thumbprint"] == sha256(spki).hexdigest(), ERROR, 403)
        await verify()
        if sign is not None:
            body["core_signature_b64url"] = _sign(key, sign)
        reply = await witness.neutral.transport.post_host_wake_witness(
            action, body, attempt.credentials.original[1], guard=guard, deadline=witness.deadline)
        await verify()
        require(reply.status == 200 and type(reply.body) is dict, ERROR, 503)
        return dict(reply.body)

    async def _confirm(self, original, payload):
        witness, proof = original.witness, payload["apple_proof"]
        require(type(proof) is dict and type(proof.get("bundle_version")) is str
                and re.fullmatch(r"[1-9][0-9]{0,15}", proof["bundle_version"]), "invalid_request")
        verified = await witness.confirm(proof, retain_for_role=True)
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
        role_id = str(uuid.uuid4())
        body = {"version": 1, "offer_id": original.offer["offer_id"], "role_operation_id": role_id,
            "current_witness": dict(witness.original), "native_key_id_b64": payload["native_key_id_b64"],
            "host_installation_id": payload["host_installation_id"]}
        claim = await self._send(witness, "role/challenge", body)
        _closed(claim, {key: value for key, value in body.items() if key != "current_witness"} | {
            "platform": witness.original["platform"], "apns_environment": witness.original["apns_environment"],
            "host_bundle_id": "dev.djconnect.ios", "signed_bundle_build": original.bundle_build},
            ("signed_environment_receipt_sha256", "nonce", "expires_at_ms"))
        require(type(claim["signed_environment_receipt_sha256"]) is str
            and HASH.fullmatch(claim["signed_environment_receipt_sha256"]), ERROR, 503)
        nonce = claim["nonce"]
        require(type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce), ERROR, 503)
        require(base64.urlsafe_b64encode(base64.urlsafe_b64decode(nonce + "=")).decode().rstrip("=") == nonce,
            ERROR, 503)
        require(safe_integer(claim["expires_at_ms"]) and claim["expires_at_ms"] <= witness.wall_end, ERROR, 503)
        witness._continue_until(claim["expires_at_ms"])
        original.challenge = claim
        witness.state = "role_challenged"
        return {"version": 1, "original": dict(witness.original), "challenge": dict(claim)}

    async def _role_complete(self, original, payload):
        witness, proof, claim = original.witness, payload["neutral_apple_proof"], original.challenge
        witness.state = "completing_role"
        require(type(proof) is dict and proof.keys() == {"key_id_b64", "public_key_spki_b64", "assertion_b64"}
            and (proof["key_id_b64"], proof["public_key_spki_b64"]) == original.neutral_identity, "invalid_request")
        _b64(proof["assertion_b64"], 1, 2048)
        _b64(payload["native_attestation_b64"], 1, 9216)
        response = await self._send(witness, "role/complete", {
            "version": 1, "offer_id": claim["offer_id"], "role_operation_id": claim["role_operation_id"],
            "current_witness": dict(witness.original), "neutral_apple_proof": dict(proof),
            "native_attestation_b64": payload["native_attestation_b64"],
        }, sign=role_signing_transcript(claim, witness.original))
        _closed(response, {"version": 1, "state": "verified", **{key: claim[key] for key in (
            "offer_id", "role_operation_id", "apns_environment", "platform", "host_installation_id",
            "native_key_id_b64", "signed_environment_receipt_sha256")},
            **{name: witness.original[name] for name in _ROLE_BINDINGS}}, ("expires_at_ms",))
        require(safe_integer(response["expires_at_ms"]) and response["expires_at_ms"] <= witness.wall_end, ERROR, 503)
        witness._continue_until(response["expires_at_ms"])
        original.receipt = response
        original.offer = original.challenge = original.neutral_identity = None
        witness.state = "role_verified"
        return dict(original.receipt)
