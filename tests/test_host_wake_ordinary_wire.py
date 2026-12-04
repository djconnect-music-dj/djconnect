"""Ordinary UIKit consent, closed challenge and first possession boundaries."""
import json
import unittest

from tests.test_http_voice_helpers import install_http_stubs

install_http_stubs()

from custom_components.djconnect.direct_rich_wire import RichError  # noqa: E402
from custom_components.djconnect.host_wake_ordinary_wire import signing_transcripts  # noqa: E402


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
