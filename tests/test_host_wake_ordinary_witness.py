"""Actual paired/Core-key Core custody with a deliberately modeled upstream."""
import base64
import hashlib
from types import SimpleNamespace
import uuid

from tests import test_native_live_activity_target as fixture
from custom_components.djconnect.host_wake_ordinary_wire import AUDIENCE, PREFIX, signing_transcripts
from custom_components.djconnect.host_wake_ordinary_witness import OrdinaryHostWakeWitness
from custom_components.djconnect.surface_push_contract import SurfacePushError


class OrdinaryHostWakeWitnessTests(fixture.TargetTests):
    async def set_up_host_wake(self):
        await self.direct_fixture()
        upstream = self.transport._post
        self.host_wake_original = self.host_wake_nonce = self.host_wake_spki = None
        self.host_wake_confirmed = False
        self.host_wake_calls = []

        async def route(origin, path, body, headers, *, guard, deadline):
            if not path.startswith(PREFIX):
                return await upstream(origin, path, body, headers, guard=guard, deadline=deadline)
            self.host_wake_calls.append(path)
            self.assertEqual(headers, {"Authorization": "Bearer djci_" + "A" * 43})
            guard()
            wall = self.neutral._wall_ms()
            neutral = {**self.transport_original, "install_credential_id": "ordinary-credential",
                "ha_install_id": "synthetic-ha", "evidence_expires_at_ms": wall + 15_000}
            if path == PREFIX + "challenge":
                self.host_wake_original = body
                self.host_wake_nonce = result = {"version": 1, "audience": AUDIENCE,
                    "first_role": not self.host_wake_confirmed, "transport_operation_id": body["transport_operation_id"],
                    "operation_id": body["operation_id"], "install_credential_id": neutral["install_credential_id"],
                    "ha_install_id": neutral["ha_install_id"], "pairing_generation": neutral["pairing_generation"],
                    "paired_transport_sha256": "1" * 64, "challenge_id": str(uuid.uuid4()),
                    "challenge_nonce": "A" * 43, "expires_at_ms": min(wall + 4800, body["expires_at_ms"])}
            else:
                self.assertEqual(path, PREFIX + "confirm")
                statement, first = signing_transcripts(self.host_wake_original, self.host_wake_nonce, neutral, now_ms=wall)
                spki = base64.b64decode(body["role_core_public_key_spki_b64"])
                self.assertNotEqual(spki, self.neutral_spki)
                self.assertEqual(hashlib.sha256(spki).hexdigest(), self.host_wake_original["role_core_key_thumbprint"])
                self.verify_signature(spki, body["core_signature_b64url"], statement)
                if self.host_wake_confirmed:
                    self.assertEqual(spki, self.host_wake_spki)
                    self.assertNotIn("neutral_core_signature_b64url", body)
                else:
                    self.verify_signature(self.neutral_spki, body["neutral_core_signature_b64url"], first)
                    self.host_wake_spki, self.host_wake_confirmed = spki, True
                result = {"version": 1, "state": "verified", "operation_id": body["operation_id"],
                    "expires_at_ms": self.host_wake_original["expires_at_ms"]}
            return SimpleNamespace(status=200, body=result)

        self.transport._post = route

    def witness(self):
        pair = self.neutral._pair(self.headers)
        actor = OrdinaryHostWakeWitness(self.neutral, pair, display={
            key: self.request[key] for key in ("purpose_id", "session_id", "original_authorize_request_sha256")},
            transport_operation_id=self.request["transport_operation_id"],
            platform=self.request["platform"], apns_environment=self.request["apns_environment"])
        self.addCleanup(actor.close)
        return actor

    def proof(self):
        return {"key_id_b64": base64.b64encode(b"A" * 32).decode(),
            "public_key_spki_b64": base64.b64encode(b"S" * 91).decode(),
            "assertion_b64": "QQ==", "bundle_version": "40564"}

    async def test_host_wake_witness_uses_independent_stable_key_and_neutral_only_first(self):
        await self.set_up_host_wake()
        direct = await self.request_target("challenge", self.request)
        self.assertEqual(direct.status, 200, direct.body)
        first = self.witness()
        value = await first.offer(consent_revision=1)
        self.assertTrue(value["challenge"]["first_role"])
        self.assertEqual((await first.confirm(self.proof()))["state"], "verified")
        with self.assertRaises(SurfacePushError):
            await first.confirm(self.proof())
        later = self.witness()
        self.assertFalse((await later.offer(consent_revision=1))["challenge"]["first_role"])
        self.assertEqual((await later.confirm(self.proof()))["state"], "verified")
        self.assertEqual(len(set(self.key_paths)), 3)
        self.assertEqual(self.host_wake_calls, [PREFIX + action for action in ("challenge", "confirm") * 2])

    async def test_host_wake_witness_off_then_on_cannot_reuse_old_challenge(self):
        await self.set_up_host_wake()
        actor = self.witness()
        await actor.offer(consent_revision=1)
        await self.consent(False, 1)
        await self.consent(True, 2)
        with self.assertRaises(SurfacePushError):
            await actor.confirm(self.proof())
        self.assertEqual(self.host_wake_calls, [PREFIX + "challenge"])
