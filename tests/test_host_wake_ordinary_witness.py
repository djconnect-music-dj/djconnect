"""Actual paired/Core-key Core custody with a deliberately modeled upstream."""
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tests import test_native_live_activity_target as fixture
from custom_components.djconnect.direct_rich_wire import canonical
from custom_components.djconnect.host_wake_ordinary_role import OrdinaryHostWakeEnrollment
from custom_components.djconnect.host_wake_ordinary_wire import (
    AUDIENCE, OFFER_PATH, ORIGIN_AUDIENCE, PREFIX, ROLE_PATH, TARGET_PATH, WAKE_PATH, paired_https_origin_digest,
    paired_origin_signing_transcript, role_signing_transcript, signing_transcripts,
)
from custom_components.djconnect.host_wake_ordinary_witness import OrdinaryHostWakeWitness
from custom_components.djconnect.host_wake_target_wire import VERSION, request_hash
from custom_components.djconnect.native_pair_enrollment_http import OrdinaryHostWakeView
from custom_components.djconnect.surface_push_contract import SurfacePushError


class OrdinaryHostWakeWitnessTests(fixture.TargetTests):
    async def set_up_host_wake(self):
        await self.direct_fixture()
        upstream = self.transport._post
        self.host_wake_original = self.host_wake_nonce = self.host_wake_spki = None
        self.host_wake_confirmed = False
        self.host_wake_calls = []
        self.host_wake_role_challenge = None
        self.host_wake_offer_id = str(uuid.uuid4())
        self.bad_role_receipt = False
        self.role_post_inflight = None
        self.host_wake_withdrawn = []
        self.withdrawal_inflight = None
        self.origin_offer = None
        self.origin_confirm_mode = "ok"
        self.initial_role_witness = self.latest_verified_witness = None
        self.force_successor_first_role = False
        self.verified_origin = self.target_original = self.target_offer = None
        self.bad_target_policy = False
        self.target_confirm_mode = "ok"
        self.target_native_key = ec.generate_private_key(ec.SECP256R1())
        spki = self.target_native_key.public_key().public_bytes(serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        self.target_native_key_id = base64.b64encode(hashlib.sha256(spki).digest()).decode()

        async def route(origin, path, body, headers, *, guard, deadline, receipt_guard=None):
            if not path.startswith(PREFIX):
                return await upstream(origin, path, body, headers, guard=guard, deadline=deadline,
                                      receipt_guard=receipt_guard)
            self.host_wake_calls.append(path)
            self.assertEqual(headers, {"Authorization": "Bearer djci_" + "A" * 43})
            guard()
            wall = self.neutral._wall_ms()
            correlation = None
            neutral = {**self.transport_original, "install_credential_id": "ordinary-credential",
                "ha_install_id": "synthetic-ha", "evidence_expires_at_ms": wall + 15_000}
            if path == PREFIX + "withdraw":
                self.host_wake_withdrawn.append(dict(body))
                if self.withdrawal_inflight is not None:
                    entered, release = self.withdrawal_inflight
                    entered.set()
                    await release.wait()
                    guard()
                result = {"version": 1, "state": "withdrawn"}
            elif path == PREFIX + "challenge":
                self.host_wake_original = body
                if self.initial_role_witness is not None:
                    first = self.initial_role_witness
                    self.assertNotEqual(body["operation_id"], first["operation_id"])
                    self.assertLessEqual(body["expires_at_ms"], first["expires_at_ms"])
                    stable = set(first) - {"operation_id", "issued_at_ms", "expires_at_ms"}
                    self.assertEqual({key: body[key] for key in stable}, {key: first[key] for key in stable})
                self.host_wake_nonce = result = {"version": 1, "audience": AUDIENCE,
                    "first_role": not self.host_wake_confirmed or self.force_successor_first_role,
                    "transport_operation_id": body["transport_operation_id"],
                    "operation_id": body["operation_id"], "install_credential_id": neutral["install_credential_id"],
                    "ha_install_id": neutral["ha_install_id"], "pairing_generation": neutral["pairing_generation"],
                    "paired_transport_sha256": "1" * 64, "challenge_id": str(uuid.uuid4()),
                    "challenge_nonce": "A" * 43, "expires_at_ms": min(wall + 4800, body["expires_at_ms"])}
            elif path == OFFER_PATH:
                self.assertTrue(self.host_wake_confirmed)
                self.assertEqual(body, self.host_wake_original)
                result = {"version": 1, "state": "offered", "offer_id": self.host_wake_offer_id,
                    "expires_at_ms": self.host_wake_original["expires_at_ms"]}
            elif path == ROLE_PATH + "challenge":
                self.assertEqual(body["current_witness"], self.host_wake_original)
                self.assertEqual(body["offer_id"], self.host_wake_offer_id)
                self.assertNotEqual(body["native_key_id_b64"], self.proof()["key_id_b64"])
                if self.role_post_inflight is not None:
                    entered, release = self.role_post_inflight
                    entered.set()
                    await release.wait()
                values = {key: value for key, value in body.items() if key != "current_witness"}
                if body.get("resume") is True:
                    self.assertNotIn("role_operation_id", body)
                    self.assertEqual(body["selected_ha_origin_sha256"], self.resume_origin)
                    self.assertEqual(body["native_key_id_b64"], self.target_native_key_id)
                    values["role_operation_id"] = self.resume_role_id
                    if self.bad_resume_origin:
                        values["selected_ha_origin_sha256"] = "0" * 64
                result = self.host_wake_role_challenge = {**values, "platform": self.request["platform"],
                    "apns_environment": self.request["apns_environment"], "host_bundle_id": "dev.djconnect.ios",
                    "signed_bundle_build": self.proof()["bundle_version"],
                    "signed_environment_receipt_sha256": "a" * 64, "nonce": "A" * 43,
                    "expires_at_ms": self.host_wake_original["expires_at_ms"]}
            elif path == ROLE_PATH + "complete":
                claim = self.host_wake_role_challenge
                self.assertEqual(body["current_witness"], self.host_wake_original)
                self.assertNotIn("apns_token", body)
                if claim.get("resume") is True:
                    self.assertEqual(set(body), {"version", "offer_id", "role_operation_id", "current_witness",
                        "neutral_apple_proof", "core_signature_b64url", "native_assertion_b64"})
                    self.assertEqual(body["role_operation_id"], self.resume_role_id)
                    transcript = self.resume_signing_bytes()
                    self.target_native_key.public_key().verify(base64.b64decode(body["native_assertion_b64"]),
                        transcript, ec.ECDSA(hashes.SHA256()))
                else:
                    self.assertIn("native_attestation_b64", body)
                    self.assertNotIn("native_assertion_b64", body)
                    transcript = role_signing_transcript(claim, self.host_wake_original)
                self.verify_signature(self.host_wake_spki, body["core_signature_b64url"], transcript)
                result = {key: claim[key] for key in ("offer_id", "role_operation_id", "platform", "apns_environment",
                    "host_installation_id", "native_key_id_b64", "signed_environment_receipt_sha256", "expires_at_ms")}
                result.update(version=1, state="verified", **{key: self.host_wake_original[key] for key in (
                    "session_binding_sha256", "consent_generation", "original_authorize_request_sha256",
                    "role_core_key_thumbprint")})
                if self.bad_role_receipt:
                    result["session_binding_sha256"] = "0" * 64
                self.initial_role_witness = self.host_wake_original
                # The role's own neutral assertion supersedes the first witness counter.
                self.latest_verified_witness = None
            elif path == PREFIX + "origin/challenge":
                self.assertEqual(set(body), {"version", "original", "current_witness"})
                self.assertEqual(body["current_witness"], self.latest_verified_witness)
                self.assertNotEqual(body["current_witness"], self.initial_role_witness)
                origin = body["original"]
                self.assertEqual(origin["selected_ha_origin_sha256"],
                    paired_https_origin_digest(self.hass.config.external_url))
                self.assertEqual(origin["role_operation_id"], self.host_wake_role_challenge["role_operation_id"])
                self.origin_offer = result = {"version": 1, "audience": ORIGIN_AUDIENCE,
                    "challenge_id": str(uuid.uuid4()), "nonce_b64url": "A" * 43,
                    "expires_at_ms": min(wall + 4000, origin["expires_at_ms"])}
                self.origin_original = dict(origin)
            elif path == PREFIX + "origin/confirm":
                self.assertEqual(set(body), {"version", "original", "current_witness", "challenge",
                    "core_signature_b64url", "apple_proof"})
                self.assertEqual(body["original"], self.origin_original)
                self.assertEqual(body["current_witness"], self.latest_verified_witness)
                self.assertEqual(body["challenge"], self.origin_offer)
                self.assertEqual(body["apple_proof"], {key: value for key, value in self.proof().items()
                    if key != "bundle_version"})
                transcript = paired_origin_signing_transcript(self.origin_offer, self.origin_original,
                    now_ms=wall, original_deadline_ms=self.origin_original["expires_at_ms"])
                self.verify_signature(self.host_wake_spki, body["core_signature_b64url"], transcript)
                if self.origin_confirm_mode == "uncertain":
                    raise TimeoutError
                result = {"version": 1, "state": "verified", "challenge_id": self.origin_offer["challenge_id"],
                    "selected_ha_origin_sha256": self.origin_original["selected_ha_origin_sha256"],
                    "expires_at_ms": self.origin_original["expires_at_ms"]}
                if self.origin_confirm_mode == "wrong_deadline":
                    result["expires_at_ms"] = self.origin_offer["expires_at_ms"]
                self.verified_origin = dict(result)
            elif path == TARGET_PATH + "policy":
                origin = self.verified_origin
                self.assertEqual(body, {"version": 1,
                    "role_operation_id": self.host_wake_role_challenge["role_operation_id"],
                    "current_witness": self.latest_verified_witness,
                    "origin_challenge_id": origin["challenge_id"],
                    "selected_ha_origin_sha256": origin["selected_ha_origin_sha256"]})
                result = {key: value for key, value in body.items() if key != "current_witness"} | {
                    "state": "qualified", "current_witness_sha256": hashlib.sha256(canonical(self.latest_verified_witness)).hexdigest(),
                    "identity_policy_sha256": "7" * 64, "deployment_policy_sha256": "8" * 64,
                    "expires_at_ms": origin["expires_at_ms"]}
                if self.bad_target_policy:
                    result["current_witness_sha256"] = "0" * 64
            elif path == TARGET_PATH + "challenge":
                fields = {"version", "role_operation_id", "native_original", "current_witness"}
                self.assertEqual(set(body), fields | ({"retain_session"} if body.get("retain_session") else set()))
                self.assertEqual(body["current_witness"], self.latest_verified_witness)
                self.assertEqual(body["role_operation_id"], self.host_wake_role_challenge["role_operation_id"])
                self.target_original = target = body["native_original"]
                self.assertEqual(target["native_token_sha256"], hashlib.sha256(self.raw_token).hexdigest())
                self.assertEqual(target["native_key_id_b64"], self.target_native_key_id)
                self.assertEqual(target["identity_policy_sha256"], "7" * 64)
                self.assertEqual(target["deployment_policy_sha256"], "8" * 64)
                self.assertEqual(target["selected_ha_origin_sha256"], self.verified_origin["selected_ha_origin_sha256"])
                self.target_offer = result = {"challenge_id": str(uuid.uuid4()), "nonce_b64url": "A" * 43,
                    "captured_at_ms": wall, "expires_at_ms": min(wall + 3000, self.verified_origin["expires_at_ms"])}
                if body.get("retain_session"):
                    result["lease_expires_at_ms"] = min(wall + 45_000, target["original_wake_expires_at_ms"])
            elif path == TARGET_PATH + "confirm":
                fields = {"version", "role_operation_id", "native_original", "current_witness",
                    "challenge_id", "command", "core_signature_b64url", "native_assertion_b64"}
                self.assertEqual(set(body), fields | ({"retain_session"} if "lease_expires_at_ms" in self.target_offer else set()))
                self.assertEqual(body["challenge_id"], self.target_offer["challenge_id"])
                self.assertEqual(body["native_original"], self.target_original)
                self.assertEqual(body["current_witness"], self.latest_verified_witness)
                self.assertEqual(body["command"]["apns_token"], self.raw_token.hex())
                transcript = self.target_signing_bytes()
                self.verify_signature(self.host_wake_spki, body["core_signature_b64url"], transcript)
                self.target_native_key.public_key().verify(base64.b64decode(body["native_assertion_b64"]),
                    transcript, ec.ECDSA(hashes.SHA256()))
                if self.target_confirm_mode == "uncertain":
                    raise TimeoutError
                command = body["command"]
                correlation = request_hash("register", command)
                if self.target_confirm_mode == "wrong_correlation":
                    correlation = "0" * 64
                result = {"version": VERSION, "purpose_id": command["purpose_id"], "operation_id": command["operation_id"],
                    "state": "registered", "generation": command["generation"], "revision": command["revision"],
                    "expires_at_ms": self.target_original["original_wake_expires_at_ms"],
                    "transport_expires_at_ms": self.target_offer.get("lease_expires_at_ms"),
                    "operation_state": "registered", "provider_status": None}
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
                self.latest_verified_witness = self.host_wake_original
            return SimpleNamespace(status=200, body=result, target_request_sha256=correlation)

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


    async def paired_witness(self):
        payload = {field: self.request[field] for field in ("contract_version", "session_id", "purpose_id",
            "original_authorize_request_sha256", "consent_revision", "transport_operation_id", "platform",
            "apns_environment")}
        reply = await self.post_view(OrdinaryHostWakeView(self.hass, "witness/challenge"), payload)
        self.assertEqual(reply.status, 200, reply.body)
        operation = json.loads(reply.body)["original"]["operation_id"]
        offered = await self.post_view(OrdinaryHostWakeView(self.hass, "witness/confirm"), {
            "contract_version": 1, "operation_id": operation, "apple_proof": self.proof()})
        self.assertEqual(offered.status, 200, offered.body)
        self.assertEqual(json.loads(offered.body)["offer"]["offer_id"], self.host_wake_offer_id)
        return operation

    def role_request(self, operation):
        return {"contract_version": 1, "operation_id": operation,
            "native_key_id_b64": self.target_native_key_id, "host_installation_id": "original-host"}

    def role_proof(self, operation):
        return {"contract_version": 1, "operation_id": operation,
            "neutral_apple_proof": {key: value for key, value in self.proof().items() if key != "bundle_version"},
            "native_attestation_b64": "QQ=="}

    async def paired_origin_role(self, *, status_writes=False):
        await self.set_up_host_wake()
        if status_writes:
            self.request["update_scope"] = fixture.PLAYBACK_UPDATE_SCOPE
            await self.accept_terminal_target()
            self.cache_device_status(1000)
        operation = await self.paired_witness()
        if status_writes:
            self.cache_device_status(2000)
        requested = await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"), self.role_request(operation))
        self.assertEqual(requested.status, 200, requested.body)
        completed = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.role_proof(operation))
        self.assertEqual(completed.status, 200, completed.body)
        role = json.loads(completed.body)
        self.hass.config.external_url = "https://HA.Example.Test:443/"
        return self.neutral.service._ordinary_host_wake, operation, role

    async def successor_challenge(self, operation):
        return await self.post_view(OrdinaryHostWakeView(self.hass, "witness/renew/challenge"), {
            "contract_version": 1, "operation_id": operation})

    async def successor_confirm(self, operation, *, proof=None):
        return await self.post_view(OrdinaryHostWakeView(self.hass, "witness/renew/confirm"), {
            "contract_version": 1, "operation_id": operation, "apple_proof": self.proof() if proof is None else proof})

    async def paired_origin_inputs(self, *, status_writes=False):
        owner, operation, role = await self.paired_origin_role(status_writes=status_writes)
        if status_writes:
            self.cache_device_status(3000)
        offered = await self.successor_challenge(operation)
        self.assertEqual(offered.status, 200, offered.body)
        verified = await self.successor_confirm(operation)
        self.assertEqual(verified.status, 200, verified.body)
        now = self.neutral._wall_ms()
        original = {"version": 1, "ha_install_id": "synthetic-ha",
            "transport_operation_id": self.transport_original["operation_id"],
            "pairing_generation": self.transport_original["pairing_generation"],
            "role_operation_id": role["role_operation_id"],
            "selected_ha_origin_sha256": paired_https_origin_digest(self.hass.config.external_url),
            **{name: role[name] for name in ("session_binding_sha256", "consent_generation",
                "original_authorize_request_sha256")}, "issued_at_ms": now, "expires_at_ms": role["expires_at_ms"]}
        challenge = {"version": 1, "audience": ORIGIN_AUDIENCE, "challenge_id": str(uuid.uuid4()),
            "nonce_b64url": "A" * 43, "expires_at_ms": min(role["expires_at_ms"], now + 4000)}
        return owner, operation, challenge, original, now

    async def test_paired_origin_only_signs_the_exact_current_pair_with_the_role_key(self):
        owner, operation, challenge, original, now = await self.paired_origin_inputs()
        role = owner.originals[operation]
        pair = self.neutral._pair(self.headers)
        self.addCleanup(pair.retire)
        for field in ("selected_ha_origin_sha256", "role_operation_id", "session_binding_sha256",
                      "consent_generation", "pairing_generation", "ha_install_id"):
            captured = owner._capture_origin_challenge(role, original | {field: "foreign"}, challenge)
            with self.subTest(field=field), self.assertRaises(SurfacePushError):
                await owner._sign_origin(role, pair, captured)
        captured = owner._capture_origin_challenge(role, original, challenge)
        signature, _authority = await owner._sign_origin(role, pair, captured)
        transcript = paired_origin_signing_transcript(challenge, original,
            now_ms=now, original_deadline_ms=original["expires_at_ms"])
        self.verify_signature(self.host_wake_spki, signature, transcript)
        with self.assertRaises(InvalidSignature):
            self.verify_signature(self.neutral_spki, signature, transcript)
        self.assertEqual(self.host_wake_calls,
            [PREFIX+"challenge", PREFIX+"confirm", OFFER_PATH, ROLE_PATH+"challenge", ROLE_PATH+"complete",
             PREFIX+"challenge", PREFIX+"confirm"])

    async def test_changed_origin_or_revoked_consent_cannot_complete_origin_signature(self):
        owner, operation, challenge, original, _now = await self.paired_origin_inputs()
        role = owner.originals[operation]
        pair = self.neutral._pair(self.headers)
        self.addCleanup(pair.retire)
        captured = owner._capture_origin_challenge(role, original, challenge)
        with patch("custom_components.djconnect.host_wake_ordinary_role.async_ha_remote_url",
                   side_effect=[self.hass.config.external_url, "https://changed.example.test"]):
            with self.assertRaises(SurfacePushError):
                await owner._sign_origin(role, pair, captured)

        resolving, release = asyncio.Event(), asyncio.Event()

        async def delayed_origin(_hass, _config):
            resolving.set()
            await release.wait()
            return self.hass.config.external_url

        with patch("custom_components.djconnect.host_wake_ordinary_role.async_ha_remote_url", delayed_origin):
            pending = asyncio.create_task(owner._sign_origin(role, pair, captured))
            try:
                await asyncio.wait_for(resolving.wait(), 2)
                await self.consent(False, 1)
                await self.consent(True, 2)
            finally:
                release.set()
            with self.assertRaises(SurfacePushError):
                await asyncio.wait_for(pending, 2)

    async def paired_origin_challenge(self, operation):
        return await self.post_view(OrdinaryHostWakeView(self.hass, "origin/challenge"), {
            "contract_version": 1, "operation_id": operation})

    async def paired_origin_confirm(self, operation, *, proof=None):
        if proof is None:
            proof = self.role_proof(operation)["neutral_apple_proof"]
        return await self.post_view(OrdinaryHostWakeView(self.hass, "origin/confirm"), {
            "contract_version": 1, "operation_id": operation, "apple_proof": proof})

    def target_signing_bytes(self):
        return canonical(["DJC-HOST-WAKE-ORDINARY-TARGET-V1", "POST", TARGET_PATH + "confirm",
            self.target_offer, self.target_original, self.latest_verified_witness])

    async def paired_target_challenge(self, operation, *, retain_session=False):
        return await self.post_view(OrdinaryHostWakeView(self.hass, "target/challenge"), {
            "contract_version": 1, "operation_id": operation,
            "native_token_sha256": hashlib.sha256(self.raw_token).hexdigest(),
            **({"retain_session": True} if retain_session else {})})

    async def paired_target_confirm(self, operation, *, token=None):
        signature = self.target_native_key.sign(self.target_signing_bytes(), ec.ECDSA(hashes.SHA256()))
        return await self.post_view(OrdinaryHostWakeView(self.hass, "target/confirm"), {
            "contract_version": 1, "operation_id": operation,
            "apns_token_b64": base64.b64encode(self.raw_token if token is None else token).decode(),
            "native_assertion_b64": base64.b64encode(signature).decode()})

    async def paired_target_inputs(self, *, status_writes=False):
        owner, operation, _challenge, _original, _now = await self.paired_origin_inputs(status_writes=status_writes)
        if status_writes:
            self.cache_device_status(4000)
        self.assertEqual((await self.paired_target_challenge(operation)).status, 409)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 200)
        return owner, operation

    async def test_paired_target_uses_the_retained_origin_policy_and_current_token(self):
        owner, operation = await self.paired_target_inputs()
        issued = await self.paired_target_challenge(operation)
        self.assertEqual(issued.status, 200, issued.body)
        self.assertEqual(issued.headers["Cache-Control"], "no-store")
        role = owner.originals[operation]
        parent = role.successor.purpose
        original = self.target_original
        self.assertEqual(json.loads(issued.body), {"version": 1, "role_operation_id": role.receipt["role_operation_id"],
            "native_original": original, "current_witness": self.latest_verified_witness, "challenge": self.target_offer})
        self.assertEqual(original["generation"], parent.generation)
        self.assertEqual(original["owner_binding"], parent.original.owner_hash)
        self.assertEqual(original["device_binding"], parent.original.device_hash)
        self.assertEqual(original["original_display_expires_at_ms"], parent.original.expires_ms)
        self.assertGreater(original["original_wake_expires_at_ms"], self.verified_origin["expires_at_ms"])
        self.assertEqual((await self.paired_target_challenge(operation)).status, 409)
        self.assertEqual((await self.paired_target_confirm(operation, token=b"Z" * 32)).status, 400)
        self.assertNotIn(TARGET_PATH + "confirm", self.host_wake_calls)
        accepted = await self.paired_target_confirm(operation)
        self.assertEqual(accepted.status, 200, accepted.body)
        self.assertEqual(json.loads(accepted.body), role.target.receipt)
        self.assertEqual(role.target.state, "registered")
        self.assertNotIn(b"apns_token", accepted.body)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 409)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "confirm"), 1)

    async def test_track_change_wakes_only_the_registered_original_and_never_resends(self):
        await self.assert_track_changes_wake_once(retain_session=False)

    async def test_retained_session_wakes_after_enrollment_window_and_never_resends(self):
        await self.assert_track_changes_wake_once(retain_session=True)

    async def test_rich_refresh_uses_qualified_publication_without_forwarding_event_body(self):
        from unittest.mock import patch
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        wake = owner.originals[operation].target.wake
        self.hass.async_create_background_task = lambda work, _name: asyncio.create_task(work)
        event = {"session_id": wake.context.session_id, "event_type": "dj_moment_published",
                 "payload": {"text": "never sent"}}
        wake.changed(event)
        self.assertIsNone(wake.pending)
        with patch.object(wake, "_contribution_id", return_value="new-publication"):
            wake.changed({**event, "session_id": "other"})
            self.assertIsNone(wake.pending)
            wake.changed(event)
            original = wake.pending
            self.assertEqual(original["event"], "direct_rich_refresh")
            self.assertNotIn("new-publication", str(original))
            self.assertNotIn("never sent", str(original))
            wake.changed(event)
            self.assertIs(wake.pending, original)
        wake.close()

    async def test_registered_wake_for_same_track_only_after_accepted_revision_and_qualified_cover(self):
        from unittest.mock import AsyncMock
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        wake = owner.originals[operation].target.wake
        self.hass.async_create_background_task = lambda work, _name: asyncio.create_task(work)
        self.request["update_scope"] = fixture.PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        self.assertIs(wake.witness.purpose, updates.purpose)
        uri = "spotify:track:"+"A"*22
        ready = [{"slot": "now_playing", "asset_id": "private-cover", "subject": {"uri": uri}}]
        with (patch.object(wake, "_send", new_callable=AsyncMock) as send,
              patch("custom_components.djconnect.direct_rich_frame._qualified_rich_artwork",
                    return_value=(ready, {}, {}))):
            await self.observe_update(position_ms=1_000, item=uri)
            await asyncio.wait_for(updates.task, 2)
            if wake.task is not None:
                await wake.task
            self.assertEqual(send.await_count, 1)
            first = updates.accepted_playback
            self.update_signal.clear()
            self.hold_update_receipt = True
            await self.observe_update(position_ms=42_000, item=uri)
            try:
                await asyncio.wait_for(self.update_signal.wait(), 2)
                self.assertEqual(send.await_count, 1)
            finally:
                self.update_receipt_release.set()
                if updates.task is not None:
                    await updates.task
            if wake.task is not None:
                await wake.task
            self.assertGreater(updates.accepted_playback.revision, first.revision)
            self.assertEqual(send.await_count, 2)
            command = send.await_args.args[0]
            self.assertEqual(set(command), {"version", "purpose_id", "operation_id", "generation", "revision", "event"})
            self.assertNotIn("private-cover", str(command))
            self.assertNotIn(uri, str(command))
            ready.clear()
            await self.observe_update(position_ms=67_000, item=uri)
            if updates.task is not None:
                await updates.task
            if wake.task is not None:
                await wake.task
            self.assertEqual(send.await_count, 2)
            wake.close()

    async def test_retained_wake_survives_only_proven_status_writes_across_enrollment_and_dispatch(self):
        await self.assert_track_changes_wake_once(retain_session=True, status_writes=True)

    async def test_retained_wake_rejects_unproven_pair_write_after_status_successor(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        wake = owner.originals[operation].target.wake
        self.cache_device_status(1000)
        wake._current()
        self.entry.data = dict(self.entry.data)
        with self.assertRaises((fixture.rich.RichError, SurfacePushError)):
            wake._current()
        self.assertTrue(wake.closed)

    async def test_retained_wake_rejects_replacement_ack_after_status_successor(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        wake = owner.originals[operation].target.wake
        self.cache_device_status(1000)
        wake._current()
        current = self.runtime.surface_pair_registration
        current.acknowledgement = replace(current.acknowledgement)
        with self.assertRaises((fixture.rich.RichError, SurfacePushError)):
            wake._current()
        self.assertTrue(wake.closed)

    async def test_prepared_cover_and_mood_wake_without_track_change(self):
        from unittest.mock import patch
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        wake = owner.originals[operation].target.wake
        self.hass.async_create_background_task = lambda work, _name: asyncio.create_task(work)
        event = {"session_id": wake.context.session_id, "event_type": "session_flow_updated"}
        with patch("custom_components.djconnect.passive_session._covers",
                   return_value=([{"slot": "now_playing", "asset_id": "private-cover",
                                   "media_revision": "new-version"}], {})):
            wake.changed(event)
            first = wake.pending
            self.assertIsNotNone(first)
            self.assertNotIn("private-cover", str(first))
            wake.changed(event)
            self.assertIs(wake.pending, first)
            mood = "energy" if wake.broadcast.state.selected_mood != "energy" else "chill"
            wake.broadcast.state = replace(wake.broadcast.state, selected_mood=mood)
            wake.changed({**event, "event_type": "mood_changed"})
            self.assertIsNot(wake.pending, first)
            self.assertNotIn(mood, str(wake.pending))
        wake.close()

    async def test_late_cover_changes_the_wake_identity_but_ticks_do_not(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        wake = owner.originals[operation].target.wake
        self.hass.async_create_background_task = lambda work, _name: asyncio.create_task(work)
        playback = wake.broadcast.state.playback
        wake.broadcast.update_playback(replace(playback, position_ms=123))
        self.assertIsNone(wake.pending)
        wake.broadcast.update_playback(replace(playback, artwork_url="https://example.invalid/late-cover"))
        self.assertEqual(wake.pending["event"], "direct_rich_refresh")
        self.assertNotIn("late-cover", str(wake.pending))
        wake.close()

    async def assert_track_changes_wake_once(self, *, retain_session, status_writes=False):
        owner, operation = await self.paired_target_inputs(status_writes=status_writes)
        if status_writes:
            self.cache_device_status(5000)
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=retain_session)).status, 200)
        if status_writes:
            self.cache_device_status(6000)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        role = owner.originals[operation]
        wake = role.target.wake
        if retain_session:
            for witness in (role.witness, role.successor):
                witness.deadline = self.neutral.service.monotonic() - 1
                witness.wall_end = self.neutral._wall_ms() - 1
            owner._retire_expired()
            self.assertIs(owner.originals[operation].target.wake, wake)
        broadcast = role.successor.purpose.context.broadcast
        self.hass.async_create_background_task = lambda work, _name: asyncio.create_task(work)
        calls, operations = [], []

        async def route(action, body, token, *, guard, deadline):
            guard()
            self.assertEqual(token, "djci_" + "A" * 43)
            calls.append(action)
            if action == "challenge":
                self.assertEqual(body["role_operation_id"], role.receipt["role_operation_id"])
                self.assertEqual(body["session_binding_sha256"], role.successor.purpose.original.session_hash)
                return SimpleNamespace(status=200, body={**body, "nonce": "A" * 43,
                    "deadline_ms": self.neutral._wall_ms() + 2000})
            challenge = {key: value for key, value in body.items()
                         if key not in {"command", "role_core_signature_b64url"}}
            command = body["command"]
            self.assertEqual(set(command), {"version", "purpose_id", "operation_id", "generation", "revision", "event"})
            self.assertEqual(challenge["wake_request_sha256"], request_hash("wake", command))
            self.verify_signature(self.host_wake_spki, body["role_core_signature_b64url"], canonical([
                "DJC-HOST-WAKE-ORDINARY-OUTBOUND-DISPATCH-V1", "POST", WAKE_PATH + "dispatch", challenge, command]))
            operations.append(command["operation_id"])
            if calls.count("dispatch") == 2:
                raise TimeoutError
            expiry = self.target_original["original_wake_expires_at_ms"]
            return SimpleNamespace(status=200, target_request_sha256=challenge["wake_request_sha256"], body={
                "version": VERSION, "purpose_id": command["purpose_id"], "operation_id": command["operation_id"],
                "state": "registered", "generation": command["generation"], "revision": command["revision"],
                "expires_at_ms": expiry, "transport_expires_at_ms": min(expiry, challenge["deadline_ms"]),
                "operation_state": "provider_accepted", "provider_status": 200,
            })

        self.transport.post_host_wake_dispatch = route
        if status_writes:
            self.cache_device_status(7000)
            target, = self.neutral.service._live_activity_target.confirmed.values()
            self.assertIs(target.updates.purpose, wake.witness.purpose)
            wake._current()
        playback = replace(broadcast.state.playback, state="playing", item_id="new-track")
        broadcast.update_playback(playback)
        await asyncio.wait_for(wake.task, 2)
        self.assertFalse(wake.closed)
        broadcast.update_playback(replace(playback, item_id="later-track"))
        await asyncio.wait_for(wake.task, 2)
        self.assertFalse(wake.closed)
        self.assertIsNone(wake.task)
        self.assertEqual(calls, ["challenge", "dispatch"] * 2)
        broadcast.update_playback(replace(playback, item_id="after-unknown-track"))
        await asyncio.wait_for(wake.task, 2)
        self.assertEqual(calls, ["challenge", "dispatch"] * 3)
        self.assertEqual(len(set(operations)), 3)
        self.assertFalse(wake.closed)
        if retain_session:
            self.advance_lease_clocks()
            wake.expire_transport()
            self.assertTrue(wake.closed)
            self.assertIsNone(role.target.expired_proofs)

    async def test_withdrawing_consent_during_wake_challenge_blocks_dispatch(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        role = owner.originals[operation]
        wake = role.target.wake
        broadcast = role.successor.purpose.context.broadcast
        self.hass.async_create_background_task = lambda work, _name: asyncio.create_task(work)
        entered = asyncio.Event()
        calls = []

        async def route(action, body, token, *, guard, deadline):
            calls.append(action)
            entered.set()
            await asyncio.Future()

        self.transport.post_host_wake_dispatch = route
        broadcast.update_playback(replace(broadcast.state.playback, state="playing", item_id="new-track"))
        await asyncio.wait_for(entered.wait(), 2)
        task = wake.task
        await self.consent(False, 1)
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(wake.closed)
        self.assertEqual(calls, ["challenge"])

    async def test_paired_target_rejects_policy_from_another_current_witness(self):
        _owner, operation = await self.paired_target_inputs()
        self.bad_target_policy = True
        self.assertEqual((await self.paired_target_challenge(operation)).status, 503)
        self.assertNotIn(TARGET_PATH + "challenge", self.host_wake_calls)
        self.bad_target_policy = False
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)

    async def test_paired_target_uncertain_confirm_stays_spent_after_role_retirement(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        self.target_confirm_mode = "uncertain"
        self.assertEqual((await self.paired_target_confirm(operation)).status, 503)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 409)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "confirm"), 1)
        role = owner.originals[operation]
        purpose_id = role.successor.purpose.original.purpose_id
        owner._discard(operation)
        attempt = owner.targets[purpose_id]
        self.assertEqual(attempt.state, "unknown")
        self.assertIsNone(attempt.challenge)
        self.assertIsNone(attempt.receipt)

    async def test_paired_target_requires_exact_correlated_registration_ack(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        self.target_confirm_mode = "wrong_correlation"
        self.assertEqual((await self.paired_target_confirm(operation)).status, 400)
        self.assertEqual(owner.originals[operation].target.state, "unknown")
        self.assertEqual((await self.paired_target_confirm(operation)).status, 409)

    async def test_paired_target_withdrawal_retires_prepared_attempt_before_relay_confirm(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation)).status, 200)
        parent = owner.originals[operation].successor.purpose.original
        await self.consent(False, 1)
        await self.consent(True, 2)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 403)
        self.assertEqual(owner.targets[parent.purpose_id].state, "retired")
        self.assertNotIn(TARGET_PATH + "confirm", self.host_wake_calls)

    async def test_paired_origin_requires_a_fresh_verified_witness_of_the_same_role(self):
        owner, operation, role = await self.paired_origin_role()
        retained = owner.originals[operation]
        first = retained.witness
        self.assertIsNone(self.latest_verified_witness)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 409)
        offered = await self.successor_challenge(operation)
        self.assertEqual(offered.status, 200, offered.body)
        second = json.loads(offered.body)
        self.assertFalse(second["challenge"]["first_role"])
        self.assertNotEqual(second["original"]["operation_id"], operation)
        self.assertLessEqual(second["original"]["expires_at_ms"], role["expires_at_ms"])
        self.assertIs(retained.successor.purpose, first.purpose)
        self.assertEqual(retained.successor.consent, first.consent)
        self.assertEqual((await self.successor_challenge(operation)).status, 409)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 409)
        self.assertEqual((await self.successor_confirm(operation,
            proof=self.proof() | {"bundle_version": "40565"})).status, 400)
        verified = await self.successor_confirm(operation)
        self.assertEqual(verified.status, 200, verified.body)
        self.assertEqual(json.loads(verified.body), {"version": 1, "state": "verified",
            "operation_id": second["original"]["operation_id"], "expires_at_ms": second["original"]["expires_at_ms"]})
        self.assertLessEqual(retained.successor.deadline, first.deadline)
        self.assertEqual((await self.successor_confirm(operation)).status, 409)
        issued = await self.paired_origin_challenge(operation)
        self.assertEqual(issued.status, 200, issued.body)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH+"complete"), 1)

    async def test_successor_rejects_relay_first_role_and_retirement(self):
        owner, operation, _role = await self.paired_origin_role()
        self.force_successor_first_role = True
        self.assertEqual((await self.successor_challenge(operation)).status, 403)
        self.assertNotIn(operation, owner.originals)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 403)

    async def test_withdrawal_invalidates_pending_successor_confirmation(self):
        owner, operation, _role = await self.paired_origin_role()
        self.assertEqual((await self.successor_challenge(operation)).status, 200)
        await self.consent(False, 1)
        await self.consent(True, 2)
        self.assertEqual((await self.successor_confirm(operation)).status, 403)
        self.assertNotIn(operation, owner.originals)
        self.assertEqual(self.host_wake_calls.count(PREFIX+"confirm"), 1)

    async def test_paired_origin_routes_own_exact_challenge_credential_and_acknowledgement(self):
        _owner, operation, _challenge, _original, _now = await self.paired_origin_inputs()
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 409)
        ready = await self.paired_origin_challenge(operation)
        self.assertEqual(ready.status, 200, ready.body)
        self.assertEqual(ready.headers["Cache-Control"], "no-store")
        self.assertEqual(ready.content_type, "application/json")
        self.assertEqual(json.loads(ready.body), {"version": 1, "original": self.origin_original,
            "challenge": self.origin_offer})
        self.assertNotIn(b"djci_", ready.body)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 409)
        wrong_key = self.role_proof(operation)["neutral_apple_proof"] | {
            "key_id_b64": base64.b64encode(b"X" * 32).decode()}
        self.assertEqual((await self.paired_origin_confirm(operation, proof=wrong_key)).status, 400)
        confirmed = await self.paired_origin_confirm(operation)
        self.assertEqual(confirmed.status, 200, confirmed.body)
        self.assertEqual(confirmed.headers["Cache-Control"], "no-store")
        self.assertEqual(confirmed.content_type, "application/json")
        self.assertEqual(json.loads(confirmed.body), {"version": 1, "state": "verified",
            "challenge_id": self.origin_offer["challenge_id"],
            "selected_ha_origin_sha256": self.origin_original["selected_ha_origin_sha256"],
            "expires_at_ms": self.origin_original["expires_at_ms"]})
        self.assertGreater(self.origin_original["expires_at_ms"], self.origin_offer["expires_at_ms"])
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 409)
        self.assertEqual(self.host_wake_calls.count(PREFIX + "origin/confirm"), 1)

    async def test_paired_origin_confirm_ambiguous_ack_stays_consumed(self):
        _owner, operation, _challenge, _original, _now = await self.paired_origin_inputs()
        self.origin_confirm_mode = "uncertain"
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 503)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 409)
        self.assertEqual(self.host_wake_calls.count(PREFIX + "origin/confirm"), 1)

    async def test_paired_origin_ack_uses_original_deadline_after_the_challenge(self):
        _owner, operation, _challenge, _original, _now = await self.paired_origin_inputs()
        self.origin_confirm_mode = "wrong_deadline"
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 503)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 409)

    async def test_paired_origin_confirmation_withdrawn_before_relay_send(self):
        _owner, operation, _challenge, _original, _now = await self.paired_origin_inputs()
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 200)
        await self.consent(False, 1)
        await self.consent(True, 2)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 403)
        self.assertNotIn(PREFIX + "origin/confirm", self.host_wake_calls)

    async def test_paired_ordinary_role_is_verified_and_never_acts_as_target_or_dispatch(self):
        await self.set_up_host_wake()
        operation = await self.paired_witness()
        requested = await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"), self.role_request(operation))
        self.assertEqual(requested.status, 200, requested.body)
        completed = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.role_proof(operation))
        self.assertEqual(completed.status, 200, completed.body)
        result = json.loads(completed.body)
        self.assertEqual(result["state"], "verified")
        self.assertNotIn("registration_operation_id", result)
        self.assertNotIn("apns_token", result)
        self.assertEqual(self.neutral.service._ordinary_host_wake.originals[operation].receipt, result)
        repeated = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.role_proof(operation))
        self.assertEqual(repeated.status, 409)
        self.assertEqual(self.host_wake_calls,
            [PREFIX+"challenge", PREFIX+"confirm", OFFER_PATH, ROLE_PATH+"challenge", ROLE_PATH+"complete"])

    async def resume_witness(self):
        owner, previous, role = await self.paired_origin_role()
        owner._discard(previous)
        return await self.fresh_witness(role)

    async def fresh_witness(self, role):
        self.initial_role_witness = None
        self.host_wake_offer_id = str(uuid.uuid4())
        self.bad_resume_origin = False
        self.resume_role_id = role["role_operation_id"]
        self.resume_origin = paired_https_origin_digest(self.hass.config.external_url)
        operation = await self.paired_witness()
        self.assertIs(self.host_wake_nonce["first_role"], False)
        return operation, {**self.role_request(operation), "resume": True, "selected_ha_origin_sha256": self.resume_origin}

    def resume_signing_bytes(self):
        return canonical(["DJC-HOST-WAKE-ORDINARY-NATIVE-ROLE-RESUME-V1", "POST",
            ROLE_PATH + "complete", self.host_wake_role_challenge, self.host_wake_original])

    def resume_proof(self, operation):
        proof = self.role_proof(operation)
        del proof["native_attestation_b64"]
        assertion = self.target_native_key.sign(self.resume_signing_bytes(), ec.ECDSA(hashes.SHA256()))
        return {**proof, "native_assertion_b64": base64.b64encode(assertion).decode()}

    async def resume_challenge(self):
        operation, request = await self.resume_witness()
        reply = await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"), request)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(json.loads(reply.body), {"version": 1, "original": self.host_wake_original,
            "challenge": self.host_wake_role_challenge})
        return operation

    async def test_resume_uses_existing_key_then_requires_new_witness_origin_and_target(self):
        operation = await self.resume_challenge()
        complete = OrdinaryHostWakeView(self.hass, "role/complete")
        proof = self.resume_proof(operation)
        reply = await self.post_view(complete, proof)
        self.assertEqual(reply.status, 200, reply.body)
        role = json.loads(reply.body)
        self.assertEqual(role["role_operation_id"], self.resume_role_id)
        self.assertEqual(role["offer_id"], self.host_wake_offer_id)
        self.assertNotIn("resume", role)
        self.assertEqual((await self.post_view(complete, proof)).status, 409)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 409)
        self.assertEqual((await self.successor_challenge(operation)).status, 200)
        self.assertEqual((await self.successor_confirm(operation)).status, 200)
        self.assertEqual((await self.paired_target_challenge(operation)).status, 409)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 200)
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)

    async def retained_lease(self):
        owner, operation = await self.paired_target_inputs()
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        return owner, owner.originals[operation]

    def advance_lease_clocks(self):
        wall, mono = self.neutral._wall_ms, self.neutral.service.monotonic
        self.enterContext(patch.object(self.neutral, "_wall_ms", side_effect=lambda: wall() + 46_000))
        self.enterContext(patch.object(self.neutral.service, "monotonic", side_effect=lambda: mono() + 46))

    async def renewed_target_inputs(self, previous):
        operation, request = await self.fresh_witness(previous.receipt)
        self.assertEqual((await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"), request)).status, 200)
        self.assertEqual((await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"),
            self.resume_proof(operation))).status, 200)
        self.assertEqual((await self.successor_challenge(operation)).status, 200)
        self.assertEqual((await self.successor_confirm(operation)).status, 200)
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 200)
        self.assertEqual((await self.paired_origin_confirm(operation)).status, 200)
        return operation

    async def test_retained_lease_can_be_replaced_once_for_the_same_live_display(self):
        owner, previous = await self.retained_lease()
        first = previous.target
        wake, display = first.wake, previous.successor.purpose
        self.advance_lease_clocks()
        operation = await self.renewed_target_inputs(previous)
        self.assertTrue(wake.closed)
        self.assertTrue(wake.expiry.cancelled())
        self.assertIsNone(first.wake)
        self.assertIs(owner.originals[operation].successor.purpose, display)
        replies = await asyncio.gather(*(self.paired_target_challenge(operation, retain_session=True) for _ in range(2)))
        self.assertEqual(sorted(r.status for r in replies), [200, 409])
        self.assertEqual((await self.paired_target_confirm(operation)).status, 200)
        replacement = owner.targets[display.original.purpose_id]
        self.assertIsNot(replacement, first)
        self.assertNotEqual(first.operation_id, replacement.operation_id)
        self.assertEqual(replacement.purpose_expires_at_ms, display.original.expires_ms)
        self.assertEqual(first.receipt["expires_at_ms"], replacement.receipt["expires_at_ms"])
        self.assertGreater(replacement.wake.wall_end, wake.wall_end)
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 2)

    async def test_retained_lease_rejects_a_live_transport_or_only_one_expired_clock(self):
        owner, previous = await self.retained_lease()
        wake = previous.target.wake
        self.assertEqual((await self.paired_target_challenge(previous.witness.operation, retain_session=True)).status, 409)
        with patch.object(self.neutral, "_wall_ms", return_value=wake.wall_end):
            owner._retire_expired()
        with patch.object(owner.service, "monotonic", return_value=wake.deadline):
            owner._retire_expired()
        self.assertIs(previous.target.wake, wake)
        self.assertFalse(wake.closed)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 1)

    async def test_retained_lease_timer_rechecks_an_early_monotonic_callback_without_moving_deadlines(self):
        owner, previous = await self.retained_lease()
        wake = previous.target.wake
        deadline, end, timer = wake.deadline, wake.wall_end, wake.expiry
        with patch.object(self.neutral, "_wall_ms", return_value=end), \
                patch.object(owner.service, "monotonic", return_value=deadline - 0.001):
            wake.expire_transport()
            self.assertTrue(timer.cancelled())
            self.assertFalse(wake.closed)
            self.assertNotEqual(wake.expiry, timer)
            self.assertEqual((wake.deadline, wake.wall_end), (deadline, end))
        with patch.object(self.neutral, "_wall_ms", return_value=end), \
                patch.object(owner.service, "monotonic", return_value=deadline):
            wake.expire_transport(recheck=False)
        self.assertTrue(wake.closed)
        self.assertEqual(previous.target.state, "expired")

    async def test_retained_lease_timer_bounds_a_lagging_wall_clock_and_never_renews_on_clock_loss(self):
        owner, previous = await self.retained_lease()
        wake = previous.target.wake
        with patch.object(self.neutral, "_wall_ms", return_value=wake.wall_end - 1), \
                patch.object(owner.service, "monotonic", return_value=wake.deadline):
            wake.expire_transport()
            self.assertFalse(wake.closed)
            wake.expire_transport(recheck=False)
        self.assertTrue(wake.closed)
        self.assertIsNone(previous.target.expired_proofs)

    async def test_retained_lease_lost_display_is_closed_and_never_replaceable(self):
        _owner, previous = await self.retained_lease()
        wake = previous.target.wake
        previous.successor.purpose.retire()
        self.advance_lease_clocks()
        wake.expire_transport()
        self.assertTrue(wake.closed)
        self.assertIsNone(previous.target.expired_proofs)

    async def test_retained_lease_rejects_changed_target_or_authority_before_mutating_the_relay(self):
        owner, previous = await self.retained_lease()
        self.advance_lease_clocks()
        operation = await self.renewed_target_inputs(previous)
        binding = previous.target.binding
        request = binding.challenge_request()
        for field in ("core_purpose_id", "generation", "native_key_id_b64", "target", "platform",
                      "selected_ha_origin_sha256", "original_display_expires_at_ms", "source_binding"):
            altered = replace(binding, _native_original=canonical({**request["native_original"], field: "foreign"}))
            with self.subTest(field=field), patch.object(previous.target, "binding", altered):
                self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        for field in ("session_binding_sha256", "consent_generation", "original_authorize_request_sha256",
                      "role_core_key_thumbprint", "transport_operation_id"):
            altered = replace(binding, _witness=canonical({**request["current_witness"], field: "foreign"}))
            with self.subTest(field=field), patch.object(previous.target, "binding", altered):
                self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        self.assertIs(owner.targets[self.request["purpose_id"]], previous.target)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 1)

    async def test_retained_lease_preserves_prior_latch_on_policy_failure_and_requires_same_token(self):
        owner, previous = await self.retained_lease()
        wake, purpose_id = previous.target.wake, self.request["purpose_id"]
        self.advance_lease_clocks()
        wake.expire_transport()
        self.assertTrue(wake.closed)
        operation = await self.renewed_target_inputs(previous)
        self.bad_target_policy = True
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 503)
        self.bad_target_policy = False
        self.assertIs(owner.targets[purpose_id], previous.target)
        self.assertEqual((await self.paired_target_challenge(operation)).status, 409)
        with patch.object(self, "raw_token", b"B" * 32):
            self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        self.assertIs(owner.targets[purpose_id], previous.target)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 1)
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.target_confirm_mode = "uncertain"
        self.assertEqual((await self.paired_target_confirm(operation)).status, 503)
        self.assertEqual(owner.targets[purpose_id].state, "unknown")
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 2)

    async def test_retained_lease_early_close_cannot_turn_into_expiry(self):
        owner, previous = await self.retained_lease()
        wake = previous.target.wake
        wake.close()
        self.advance_lease_clocks()
        operation = await self.renewed_target_inputs(previous)
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        self.assertIs(owner.targets[self.request["purpose_id"]], previous.target)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 1)

    async def test_retained_lease_withdrawal_cannot_turn_into_expiry(self):
        owner, previous = await self.retained_lease()
        wake = previous.target.wake
        await owner.service.live_activity_consent(self.headers, enabled=False, operation_id=str(uuid.uuid4()),
            expected_revision=1)
        self.assertTrue(wake.closed)
        await asyncio.gather(*owner.withdrawals.values())
        await self.consent(True, 2)
        self.request["consent_revision"] = 3
        self.advance_lease_clocks()
        operation = await self.renewed_target_inputs(previous)
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 409)
        self.assertIs(owner.targets[self.request["purpose_id"]], previous.target)
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 1)

    async def test_retained_lease_uncertain_registration_never_becomes_replaceable(self):
        owner, operation = await self.paired_target_inputs()
        previous = owner.originals[operation]
        self.assertEqual((await self.paired_target_challenge(operation, retain_session=True)).status, 200)
        self.target_confirm_mode = "uncertain"
        self.assertEqual((await self.paired_target_confirm(operation)).status, 503)
        self.advance_lease_clocks()
        new_operation = await self.renewed_target_inputs(previous)
        self.assertEqual((await self.paired_target_challenge(new_operation, retain_session=True)).status, 409)
        self.assertEqual(owner.targets[self.request["purpose_id"]].state, "unknown")
        self.assertEqual(self.host_wake_calls.count(TARGET_PATH + "challenge"), 1)

    async def test_resume_cannot_create_a_first_role(self):
        await self.set_up_host_wake()
        operation = await self.paired_witness()
        reply = await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"),
            {**self.role_request(operation), "resume": True, "selected_ha_origin_sha256": "a" * 64})
        self.assertEqual(reply.status, 403)
        self.assertNotIn(ROLE_PATH + "challenge", self.host_wake_calls)

    async def test_resume_existing_role_cannot_fallback_to_attestation(self):
        operation, request = await self.resume_witness()
        view = OrdinaryHostWakeView(self.hass, "role/challenge")
        self.assertEqual((await self.post_view(view, self.role_request(operation))).status, 403)
        self.assertEqual((await self.post_view(view, request)).status, 403)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH + "challenge"), 1)

    async def test_resume_rejects_caller_chosen_role_and_other_origin(self):
        _operation, request = await self.resume_witness()
        view = OrdinaryHostWakeView(self.hass, "role/challenge")
        self.assertEqual((await self.post_view(view, {**request, "role_operation_id": self.resume_role_id})).status, 400)
        self.assertEqual((await self.post_view(view, {**request, "selected_ha_origin_sha256": "b" * 64})).status, 403)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH + "challenge"), 1)

    async def test_resume_rejects_mismatched_relay_origin(self):
        _operation, request = await self.resume_witness()
        self.bad_resume_origin = True
        reply = await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"), request)
        self.assertEqual(reply.status, 503)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH + "complete"), 1)

    async def test_resume_rejects_an_attestation_instead_of_an_assertion(self):
        operation = await self.resume_challenge()
        complete = OrdinaryHostWakeView(self.hass, "role/complete")
        self.assertEqual((await self.post_view(complete, self.role_proof(operation))).status, 400)
        self.assertEqual((await self.post_view(complete, self.resume_proof(operation))).status, 403)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH + "complete"), 1)

    async def test_resume_stops_before_signing_if_origin_changed_after_challenge(self):
        operation = await self.resume_challenge()
        self.hass.config.external_url = "https://changed.example.test"
        reply = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.resume_proof(operation))
        self.assertEqual(reply.status, 403)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH + "complete"), 1)

    async def test_resume_owner_cannot_rebind_the_verified_role_to_another_origin(self):
        operation = await self.resume_challenge()
        reply = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.resume_proof(operation))
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual((await self.successor_challenge(operation)).status, 200)
        self.assertEqual((await self.successor_confirm(operation)).status, 200)
        self.hass.config.external_url = "https://changed.example.test"
        self.assertEqual((await self.paired_origin_challenge(operation)).status, 403)
        self.assertNotIn(PREFIX + "origin/challenge", self.host_wake_calls)

    async def test_role_for_other_session_does_not_bind_and_cannot_repeat(self):
        await self.set_up_host_wake()
        self.bad_role_receipt = True
        operation = await self.paired_witness()
        requested = await self.post_view(OrdinaryHostWakeView(self.hass, "role/challenge"), self.role_request(operation))
        self.assertEqual(requested.status, 200, requested.body)
        completed = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.role_proof(operation))
        self.assertEqual(completed.status, 503)
        self.assertNotIn(operation, self.neutral.service._ordinary_host_wake.originals)
        repeated = await self.post_view(OrdinaryHostWakeView(self.hass, "role/complete"), self.role_proof(operation))
        self.assertEqual(repeated.status, 403)
        self.assertEqual(self.host_wake_calls.count(ROLE_PATH+"complete"), 1)

    async def test_pending_role_challenge_cannot_outlive_committed_opt_out(self):
        await self.set_up_host_wake()
        operation = await self.paired_witness()
        entered, release = self.role_post_inflight = (asyncio.Event(), asyncio.Event())
        pending = asyncio.create_task(self.post_view(
            OrdinaryHostWakeView(self.hass, "role/challenge"), self.role_request(operation)))
        await asyncio.wait_for(entered.wait(), 2)
        await self.consent(False, 1)
        await self.consent(True, 2)
        release.set()
        rejected = await asyncio.wait_for(pending, 2)
        self.assertEqual(rejected.status, 403)
        self.assertNotIn(operation, self.neutral.service._ordinary_host_wake.originals)
        self.assertNotIn(ROLE_PATH+"complete", self.host_wake_calls)

    async def test_real_consent_off_with_empty_role_cache_withdraws_only_the_prior_generation(self):
        await self.set_up_host_wake()
        service = self.neutral.service
        service._ordinary_host_wake.close()
        service._ordinary_host_wake = controller = OrdinaryHostWakeEnrollment(self.neutral)
        self.addCleanup(controller.close)
        self.assertFalse(controller.originals)
        entered, release = self.withdrawal_inflight = (asyncio.Event(), asyncio.Event())
        off_id = str(uuid.uuid4())
        off = await service.live_activity_consent(self.headers, enabled=False, operation_id=off_id, expected_revision=1)
        self.assertEqual((off["enabled"], off["revision"]), (False, 2))
        await asyncio.wait_for(entered.wait(), 2)
        repeated = await service.live_activity_consent(self.headers, enabled=False, operation_id=off_id, expected_revision=1)
        self.assertEqual(repeated, off)
        later = await self.consent(True, 2)
        release.set()
        await asyncio.wait_for(asyncio.gather(*controller.withdrawals.values()), 2)
        self.assertEqual(self.host_wake_withdrawn, [{"version": 1,
            "transport_operation_id": self.transport_original["operation_id"],
            "consent_generation": "00000000-0000-4000-8000-000000000001"}])
        self.assertTrue(later["enabled"])
        self.assertNotEqual(later["operation_id"], self.host_wake_withdrawn[0]["consent_generation"])
        self.assertEqual(self.host_wake_calls, [PREFIX + "withdraw"])

    async def test_repeated_off_does_not_invent_a_missing_consent_generation(self):
        await self.set_up_host_wake()
        service = self.neutral.service
        await self.consent(False, 1)
        await service.live_activity_consent(self.headers, enabled=False,
            operation_id=str(uuid.uuid4()), expected_revision=2)
        await asyncio.wait_for(asyncio.gather(*service._ordinary_host_wake.withdrawals.values()), 2)
        self.assertEqual(self.host_wake_withdrawn, [])
