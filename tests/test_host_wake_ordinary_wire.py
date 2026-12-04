"""Ordinary UIKit consent, closed challenge and first possession boundaries."""
import base64
import hashlib
import json
import unittest

from tests.test_http_voice_helpers import install_http_stubs

install_http_stubs()

from custom_components.djconnect.direct_rich_wire import RichError  # noqa: E402
from custom_components.djconnect.host_wake_api_wire import NATIVE  # noqa: E402
from custom_components.djconnect.host_wake_ordinary_target_wire import OrdinaryHostWakeTarget, TARGET_PATH  # noqa: E402
from custom_components.djconnect.host_wake_ordinary_wire import (  # noqa: E402
    ORIGIN_AUDIENCE, paired_https_origin_digest, paired_origin_signing_transcript, signing_transcripts,
)
from custom_components.djconnect.host_wake_target_wire import VERSION, request_hash  # noqa: E402


class OrdinaryHostWakeWireTests(unittest.TestCase):
    def setUp(self):
        self.neutral = {"operation_id": "neutral-original", "apns_environment": "sandbox",
            "core_key_thumbprint": "1" * 64, "install_credential_id": "current-credential",
            "ha_install_id": "own-install", "pairing_generation": "real-pair-generation",
            "evidence_expires_at_ms": 7000}
        self.original = {"version": 1, "transport_operation_id": "neutral-original",
            "operation_id": "11111111-1111-4111-8111-111111111111", "platform": "ipados",
            "apns_environment": "sandbox", "consent_generation": "22222222-2222-4222-8222-222222222222",
            "session_binding_sha256": "2" * 64, "original_authorize_request_sha256": "3" * 64,
            "role_core_key_thumbprint": "4" * 64, "issued_at_ms": 1000, "expires_at_ms": 7000}
        self.challenge = {**{key: self.neutral[key] for key in ("install_credential_id", "ha_install_id", "pairing_generation")},
            "version": 1, "audience": "djconnect-host-wake-ordinary-consent", "first_role": True,
            "transport_operation_id": self.original["transport_operation_id"], "operation_id": self.original["operation_id"],
            "paired_transport_sha256": "5" * 64, "challenge_id": "33333333-3333-4333-8333-333333333333",
            "challenge_nonce": "A" * 43, "expires_at_ms": 6000}

    def test_exact_consent_and_first_role_domains(self):
        proof, first = signing_transcripts(self.original, self.challenge, self.neutral, now_ms=2000)
        suffix = ["POST", "/v1/push/host-app-wake/enrollment/ordinary/confirm", self.challenge, self.original]
        self.assertEqual(json.loads(proof), ["DJC-HOST-WAKE-ORDINARY-CONSENT-V1", *suffix])
        self.assertEqual(json.loads(first), ["DJC-HOST-WAKE-ORDINARY-FIRST-ROLE-POSSESSION-V1", *suffix])
        _, later = signing_transcripts(self.original, self.challenge | {"first_role": False}, self.neutral, now_ms=2000)
        self.assertIsNone(later)

    def test_paired_origin_matches_apple_wire_and_deadlines(self):
        now = 1_800_000_000_000
        origin = paired_https_origin_digest("https://HA.Example.Test:443/")
        self.assertEqual(origin, "da2c907150f7fe0cd4dd12d7570e92131ef7cf0fe0c54d0f9f9dd75bb9a8f1e1")
        self.assertEqual(paired_https_origin_digest("https://HA.Example.Test:8123/"),
            hashlib.sha256(b"https://ha.example.test:8123").hexdigest())
        original = {"version": 1, "ha_install_id": "install", "transport_operation_id": "paired-transport",
            "pairing_generation": "generation", "role_operation_id": "11111111-2222-4333-8444-999999999999",
            "selected_ha_origin_sha256": origin,
            "session_binding_sha256": "9b8e66e741200b33a7714f85434938b6269bcf44a9c1768f9f37b3e9cf0fe606",
            "consent_generation": "11111111-2222-4333-8444-666666666666",
            "original_authorize_request_sha256": "a" * 64, "issued_at_ms": now, "expires_at_ms": now + 12_000}
        challenge = {"version": 1, "audience": ORIGIN_AUDIENCE,
            "challenge_id": "11111111-2222-4333-8444-777777777777", "nonce_b64url": "A" * 43,
            "expires_at_ms": now + 4000}
        transcript = paired_origin_signing_transcript(challenge, original, now_ms=now,
            original_deadline_ms=now + 14_000)
        self.assertEqual(hashlib.sha256(transcript).hexdigest(),
            "2d903a1689ecc3291a9d2d5a27bf9256a586f0b67941c0528d2922499dcb44fd")
        for invalid in (challenge | {"expires_at_ms": now + 5001}, challenge | {"expires_at_ms": now},
                        challenge | {"nonce_b64url": "A" * 42 + "B"}, challenge | {"provider": "extra"}):
            with self.assertRaises(RichError):
                paired_origin_signing_transcript(invalid, original, now_ms=now,
                    original_deadline_ms=now + 14_000)

    def test_paired_origin_never_admits_credentials_paths_or_non_https(self):
        for url in ("http://ha.example.test", "https://ha.example.test/api", "https://ha.example.test?",
                    "https://user@ha.example.test", "https://ha.example.test/#title", "https://ha.example.test:99999",
                    "https://ha.example.test\\other", "https://ha.example.test\n"):
            with self.subTest(url=url), self.assertRaises(RichError):
                paired_https_origin_digest(url)

    def test_cross_pair_role_and_challenge_substitutions_fail(self):
        for field in ("install_credential_id", "ha_install_id", "pairing_generation", "transport_operation_id",
            "operation_id", "paired_transport_sha256", "challenge_nonce", "audience"):
            with self.subTest(field=field), self.assertRaises(RichError):
                signing_transcripts(self.original, self.challenge | {field: "different"}, self.neutral, now_ms=2000)
        with self.assertRaises(RichError):
            signing_transcripts(self.original | {"role_core_key_thumbprint": self.neutral["core_key_thumbprint"]},
                self.challenge, self.neutral, now_ms=2000)
        with self.assertRaises(RichError):
            signing_transcripts(self.original, self.challenge, self.neutral | {"evidence_expires_at_ms": 5999}, now_ms=2000)
        with self.assertRaises(RichError):
            signing_transcripts(self.original, self.challenge, self.neutral, now_ms=6000)


class OrdinaryHostWakeTargetWireTests(unittest.TestCase):
    def setUp(self):
        self.token = bytes(range(32))
        self.native_key = base64.b64encode(b"N" * 32).decode()
        self.original = {"version": NATIVE, "core_purpose_id": "display-purpose",
            "operation_id": "11111111-1111-4111-8111-111111111111", "generation": "display-gen", "revision": 1,
            "token_role": "host_app_wake", "target": {"host_bundle_id": "dev.djconnect.ios", "installation_id": "host"},
            "platform": "ipados", "apns_environment": "production", "native_key_id_b64": self.native_key,
            "native_token_sha256": hashlib.sha256(self.token).hexdigest(), "paired_subject_binding_sha256": "1" * 64,
            "owner_binding": "2" * 64, "device_binding": "3" * 64, "source_binding": "4" * 64,
            "selected_ha_origin_sha256": "5" * 64, "identity_policy_sha256": "6" * 64,
            "deployment_policy_sha256": "7" * 64, "original_wake_issued_at_ms": 1000,
            "original_wake_expires_at_ms": 8000, "original_display_expires_at_ms": 9000}
        scope = {"platform": "ipados", "apns_environment": "production",
            "consent_generation": "22222222-2222-4222-8222-222222222222", "session_binding_sha256": "8" * 64,
            "original_authorize_request_sha256": "9" * 64, "role_core_key_thumbprint": "a" * 64}
        self.role_witness = {**scope, "version": 1, "transport_operation_id": "ordinary-pair",
            "operation_id": "33333333-3333-4333-8333-333333333333", "issued_at_ms": 1000, "expires_at_ms": 7000}
        self.witness = {**self.role_witness, "operation_id": "44444444-4444-4444-8444-444444444444",
            "issued_at_ms": 1700, "expires_at_ms": 6500}
        self.role = {**scope, "version": 1, "state": "verified", "host_installation_id": "host",
            "role_operation_id": "55555555-5555-4555-8555-555555555555",
            "offer_id": "66666666-6666-4666-8666-666666666666", "native_key_id_b64": self.native_key,
            "signed_environment_receipt_sha256": "b" * 64, "expires_at_ms": 6900}
        self.challenge = {"challenge_id": "77777777-7777-4777-8777-777777777777", "nonce_b64url": "A" * 43,
            "captured_at_ms": 2000, "expires_at_ms": 6000}

    def bind(self, original=None, witness=None):
        return OrdinaryHostWakeTarget.bind(self.original if original is None else original, role=self.role,
            role_witness=self.role_witness, current_witness=self.witness if witness is None else witness,
            purpose_id="display-purpose", display_expires_at_ms=9000, now_ms=2000)

    def test_exact_fresh_witness_and_token_bind_to_correlated_registered_ack(self):
        binding = self.bind()
        self.assertEqual(binding.challenge_request(), {"version": 1, "role_operation_id": self.role["role_operation_id"],
            "native_original": self.original, "current_witness": self.witness})
        transcript = binding.signing_transcript(self.challenge, now_ms=2100)
        self.assertEqual(json.loads(transcript), ["DJC-HOST-WAKE-ORDINARY-TARGET-V1", "POST", TARGET_PATH + "confirm",
            self.challenge, self.original, self.witness])
        sent = binding.register_command(self.token)
        self.assertEqual(sent["apns_token"], self.token.hex())
        reply = {"version": VERSION, "purpose_id": sent["purpose_id"], "operation_id": sent["operation_id"],
            "state": "registered", "generation": sent["generation"], "revision": sent["revision"], "expires_at_ms": 8000,
            "transport_expires_at_ms": None, "operation_state": "registered", "provider_status": None}
        correlation = request_hash("register", sent)
        self.assertEqual(binding.registered_receipt(200, reply, correlation, sent), reply)
        with self.assertRaises(RichError):
            binding.registered_receipt(200, reply, "0" * 64, sent)
        with self.assertRaises(RichError):
            binding.registered_receipt(202, reply, correlation, sent)
        with self.assertRaises(RichError):
            binding.registered_receipt(200, reply | {"operation_state": "unknown"}, correlation, sent)

    def test_rejects_missing_authority_substituted_witness_and_other_native_token(self):
        for field in ("identity_policy_sha256", "deployment_policy_sha256", "selected_ha_origin_sha256"):
            with self.subTest(field=field), self.assertRaises(RichError):
                self.bind({key: value for key, value in self.original.items() if key != field})
        with self.assertRaises(RichError):
            self.bind(witness=self.role_witness)
        with self.assertRaises(RichError):
            self.bind(witness=self.witness | {"session_binding_sha256": "0" * 64})
        with self.assertRaises(RichError):
            self.bind(witness=self.witness | {"consent_generation": "88888888-8888-4888-8888-888888888888"})
        binding = self.bind()
        with self.assertRaises(RichError):
            binding.register_command(b"not-the-uikit-token-captured-by-the-owner")
        with self.assertRaises(RichError):
            binding.signing_transcript(self.challenge | {"expires_at_ms": 6600}, now_ms=2100)
        with self.assertRaises(RichError):
            binding.signing_transcript(self.challenge, now_ms=6000)
