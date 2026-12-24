"""Use the genuine paired owner for the independent UIKit Host Wake witness."""
from __future__ import annotations

import base64
import hashlib
import uuid

from .direct_rich_runtime import KEY
from .direct_rich_wire import safe_integer
from .host_wake_ordinary_wire import signing_transcripts, validate_original
from .native_live_activity_consent import live_activity_consent_generation
from .native_paired_transport import _b64, _sign
from .surface_push_contract import require

ERROR = "host_wake_ordinary_witness_unavailable"


class OrdinaryHostWakeWitness:
    """A bounded consent proof. A successful response carries no target or send grant."""

    def __init__(self, neutral, pair, *, display, transport_operation_id, platform, apns_environment):
        self.neutral, self.pair, self.display = neutral, pair, dict(display)
        # A dedicated iOS Activity witness owns this handle. Its original
        # Direct Rich context and unrelated request handles remain strict.
        pair.activity_cache_continuity = True
        self.service = neutral.service
        self.epoch = neutral._epoch
        self.native = {"transport_operation_id": transport_operation_id,
            "platform": platform, "apns_environment": apns_environment}
        self.wall, self.mono = neutral._wall_ms(), self.service.monotonic()
        self.deadline, self.wall_end = self.mono + 15, self.wall + 15_000
        self._deadline_limit = self.deadline
        self.operation = str(uuid.uuid4())
        self.original = self.challenge = self.consent = self.purpose = None
        self.state = "open"

    def retains_pair(self, pair):
        retained = self.pair
        # Each handle must independently reach the exact current recorded
        # PairRegistration. A matching ACK alone cannot bridge an owner change.
        return (retained is not None and retained.current() and pair.current()
            and retained.acknowledgement is pair.acknowledgement
            and retained.runtime is pair.runtime
            and (retained.registration is pair.registration
                or (retained.registration.current_widget_pair() and pair.registration.current_widget_pair())))

    def close(self):
        self.state = "closed"
        self.original = self.challenge = self.consent = self.purpose = None
        pair, self.pair = self.pair, None
        if pair is not None:
            pair.retire()

    def _display_current(self):
        require(self.mono <= self.service.monotonic() < self.deadline
            and self.wall <= self.neutral._wall_ms() < self.wall_end, ERROR, 403)
        return self._retained_display_current()

    def _retained_display_current(self):
        self.neutral.custody.selected()
        rich = self.service.hass.data.get("djconnect", {}).get(KEY)
        require(rich is not None and self.neutral._epoch is self.epoch
            and self.service._paired_transport is self.neutral and self.state != "closed", ERROR, 403)
        return rich.direct_activity_target_purpose(self.pair, operation_id=self.operation, **self.display)

    async def _authority(self, *, existing_only, target_current=None):
        def guard():
            if target_current is None:
                require(self._display_current() is self.purpose, ERROR, 403)
            else:
                target_current()
            return True

        guard()
        attempt, expires, neutral_current = await self.neutral.registered_ios_evidence(
            self.pair, self.native["transport_operation_id"], self.native["apns_environment"])

        async def verify():
            await neutral_current()
            require(self.neutral._wall_ms() < expires, ERROR, 403)
            await live_activity_consent_generation(self.pair, service_current=guard, expected=self.consent)

        role_key, _store = await self.neutral._key(self.pair, attempt.credentials, verify, existing_only=existing_only,
            host_wake_pair_binding=attempt.original["pair_binding"])
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        spki = role_key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        require(spki != attempt.spki, ERROR, 403)
        selection = {**attempt.original, "install_credential_id": attempt.credentials.credential_id,
            "ha_install_id": attempt.credentials.original[2], "evidence_expires_at_ms": expires}
        return attempt, selection, verify, guard, role_key, spki

    async def offer(self, *, consent_revision, predecessor=None):
        require(self.state == "open" and type(consent_revision) is int and consent_revision > 0, ERROR, 403)
        self.state = "offering"
        try:
            self.purpose = self._display_current()
            previous_consent = role_thumbprint = None
            if predecessor is not None:
                require(predecessor.neutral is self.neutral and predecessor.state == "role_verified"
                    and predecessor.consent is not None and type(predecessor.original) is dict
                    and predecessor.retains_pair(self.pair)
                    and predecessor._display_current() is self.purpose and predecessor.purpose is self.purpose
                    and predecessor.operation != self.operation and predecessor.native == self.native, ERROR, 403)
                previous_consent = predecessor.consent
                role_thumbprint = predecessor.original["role_core_key_thumbprint"]
                self._deadline_limit = self.deadline = min(self.deadline, predecessor.deadline)
                self.wall_end = min(self.wall_end, predecessor.wall_end)
            self.consent = await live_activity_consent_generation(self.pair,
                service_current=lambda: self._display_current() is self.purpose, expected=previous_consent)
            require(self.consent.revision == consent_revision, ERROR, 403)
            attempt, selection, verify, guard, _key, spki = await self._authority(existing_only=predecessor is not None)
            thumbprint = hashlib.sha256(spki).hexdigest()
            require(role_thumbprint is None or thumbprint == role_thumbprint, ERROR, 403)
            self.wall_end = min(self.wall_end, self.purpose.original.expires_ms, selection["evidence_expires_at_ms"])
            original = validate_original({**self.native, "version": 1, "operation_id": self.operation,
                "consent_generation": self.consent.operation_id, "session_binding_sha256": self.purpose.original.session_hash,
                "original_authorize_request_sha256": self.purpose.original.request_hash,
                "role_core_key_thumbprint": thumbprint,
                "issued_at_ms": self.wall, "expires_at_ms": self.wall_end}, self.neutral._wall_ms())
            reply = await self.neutral.transport.post_host_wake_witness("challenge",
                original, attempt.credentials.original[1], guard=guard, deadline=self.deadline)
            require(reply.status == 200, ERROR, 503)
            await verify()
            now = self.neutral._wall_ms()
            signing_transcripts(original, reply.body, selection, now_ms=now)
            if predecessor is not None:
                require(reply.body["first_role"] is False, ERROR, 403)
            self.wall_end = reply.body["expires_at_ms"]
            self.deadline = min(self.deadline, self.service.monotonic() + (self.wall_end - now) / 1000)
            self.original, self.challenge = original, dict(reply.body)
            self.state = "challenged"
            return {"version": 1, "original": dict(original), "challenge": dict(reply.body)}
        except BaseException:
            self.close()
            raise

    async def confirm(self, proof, *, retain_for_role=False):
        require(self.state == "challenged", ERROR, 409)
        self.state = "consumed"
        try:
            require(type(proof) is dict and proof.keys() == {"key_id_b64", "public_key_spki_b64", "assertion_b64",
                "bundle_version"} and type(proof["bundle_version"]) is str, "invalid_request")
            _b64(proof["key_id_b64"], 32, 32)
            _b64(proof["public_key_spki_b64"], 91, 91)
            _b64(proof["assertion_b64"], 1, 2048)
            attempt, selection, verify, guard, role_key, spki = await self._authority(existing_only=True)
            require(hashlib.sha256(spki).hexdigest() == self.original["role_core_key_thumbprint"], ERROR, 403)
            statement, first = signing_transcripts(
                self.original, self.challenge, selection, now_ms=self.neutral._wall_ms())
            signed = {"version": 1, "transport_operation_id": self.original["transport_operation_id"],
                "operation_id": self.operation, "role_core_public_key_spki_b64": base64.b64encode(spki).decode(),
                "core_signature_b64url": _sign(role_key, statement), "apple_proof": proof}
            if first is not None:
                signed["neutral_core_signature_b64url"] = _sign(attempt.key, first)
            reply = await self.neutral.transport.post_host_wake_witness("confirm", signed,
                attempt.credentials.original[1], guard=guard, deadline=self.deadline)
            await verify()
            result = reply.body
            require(reply.status == 200 and type(result) is dict
                and result.keys() == {"version", "state", "operation_id", "expires_at_ms"}
                and type(result["version"]) is int and result["version"] == 1
                and result["state"] == "verified" and result["operation_id"] == self.operation
                and safe_integer(result["expires_at_ms"])
                and self.neutral._wall_ms() < result["expires_at_ms"] <= self.original["expires_at_ms"], ERROR, 503)
            if retain_for_role:
                self._continue_until(result["expires_at_ms"])
                self.challenge = None
                self.state = "verified"
            return dict(result)
        finally:
            if self.state != "verified":
                self.close()

    def _continue_until(self, verified_until):
        """An exact later server stage replaces the challenge window only."""
        now = self.neutral._wall_ms()
        require(now < verified_until <= self.original["expires_at_ms"], ERROR, 503)
        self.wall_end = verified_until
        self.deadline = min(self._deadline_limit, self.service.monotonic() + (verified_until - now) / 1000)
