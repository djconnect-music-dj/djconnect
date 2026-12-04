"""Publish a durable local OFF for the exact old ActivityKit consent generation."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib

from .live_activity_target_wire import first_target_withdrawal_transcripts, withdrawal_signing_transcript
from .native_live_activity_consent import require_live_activity_withdrawal
from .native_paired_transport import _sign
from .surface_push_contract import require

_UNAVAILABLE = "native_live_activity_withdrawal_unavailable"


@dataclass(frozen=True, repr=False)
class WithdrawalTarget:
    original: dict
    consent: object
    first_challenge: dict | None
    mono_deadline: float | None = None


class ActivityWithdrawal:
    """Negative-only custody for one currently authenticated pairing and OFF."""

    def __init__(self, controller, pair, operation_id, targets):
        self.controller = controller
        self.pair = pair
        self.operation_id = operation_id
        self.targets = targets
        self.wall = controller.neutral._wall_ms()
        self.mono = controller.service.monotonic()
        self.epoch = controller.neutral._epoch

    async def run(self):
        try:
            for target in self.targets:
                try:
                    await self._publish_once(target)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass  # Unknown remote state never creates a replacement proof.
        finally:
            self.pair.retire()

    async def _publish_once(self, target):
        controller, pair = self.controller, self.pair
        neutral = controller.neutral
        original, challenge = target.original, target.first_challenge
        wall_end, deadline = self.wall + 15_000, self.mono + 15
        if challenge is not None:
            wall_end = min(wall_end, challenge["deadline_ms"])
            deadline = min(deadline, target.mono_deadline)

        def guard():
            controller._selected()
            require(self.epoch is neutral._epoch and pair.current()
                and self.mono <= controller.service.monotonic() < deadline
                and self.wall <= neutral._wall_ms() < wall_end, _UNAVAILABLE, 403)
            return True

        async def original_off():
            guard()
            await require_live_activity_withdrawal(pair, target.consent, self.operation_id, service_current=guard)

        await original_off()
        evidence, evidence_expires, pair_current = await neutral.direct_activity_evidence(
            pair, original["transport_operation_id"], original["apns_environment"])
        require(evidence.original["owner_binding"] == original["owner_binding_sha256"]
            and evidence.original["device_binding"] == original["device_binding_sha256"], _UNAVAILABLE, 403)

        async def verify():
            await pair_current()
            require(neutral._wall_ms() < evidence_expires, _UNAVAILABLE, 403)
            await original_off()

        key, _store = await neutral._key(pair, evidence.credentials, verify, existing_only=True,
            activity_pair_binding=evidence.original["pair_binding"])
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        require(hashlib.sha256(spki).hexdigest() == original["role_core_key_thumbprint"]
            and spki != evidence.spki, _UNAVAILABLE, 403)
        credential = evidence.credentials.original[1]
        if challenge is not None:
            role_bytes, pair_bytes = first_target_withdrawal_transcripts(original, challenge,
                now_ms=neutral._wall_ms(), paired_evidence_expires_ms=evidence_expires)
            reply = await neutral.transport.post_activity_target("withdraw-first", {
                "version": 1, "original": original, "challenge_id": challenge["challenge_id"],
                "role_core_public_key_spki_b64": base64.b64encode(spki).decode(),
                "role_core_signature_b64url": _sign(key, role_bytes),
                "neutral_core_signature_b64url": _sign(evidence.key, pair_bytes),
            }, credential, guard=guard, deadline=deadline)
        else:
            request = {
                "version": 1, "transport_operation_id": original["transport_operation_id"],
                "consent_generation": target.consent.operation_id, "operation_id": self.operation_id,
                "issued_at_ms": self.wall, "expires_at_ms": wall_end,
            }
            reply = await neutral.transport.post_activity_end("withdraw", {
                "version": 1, "request": request,
                "role_core_signature_b64url": _sign(key, withdrawal_signing_transcript(request)),
            }, credential, guard=guard, deadline=deadline)
        guard()
        require(reply.status == 200 and type(reply.body) is dict and type(reply.body.get("version")) is int
            and reply.body == {"version": 1, "state": "withdrawn", "consent_generation": target.consent.operation_id},
            _UNAVAILABLE, 503)
