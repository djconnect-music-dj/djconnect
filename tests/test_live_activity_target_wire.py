"""Ordinary direct ActivityKit target wire vectors and scope substitutions."""
import json
from types import SimpleNamespace
import unittest

from tests.test_http_voice_helpers import install_http_stubs

install_http_stubs()

from custom_components.djconnect.direct_rich_wire import RichError, digest  # noqa: E402
from custom_components.djconnect.live_activity_target_wire import (  # noqa: E402
    UPDATE_PATH, UPDATE_SCOPE, activity_effect_receipt, end_request, end_signing_transcript, signing_transcripts,
    update_request, update_signing_transcript,
)


class LiveActivityTargetWireTests(unittest.TestCase):
    def setUp(self):
        self.original = {
            "version": 1, "token_role": "live_activity_update", "transport_operation_id": "paired",
            "operation_id": "11111111-1111-4111-8111-111111111111",
            "role_core_key_thumbprint": "1" * 64, "platform": "ipados", "apns_environment": "production",
            "owner_binding_sha256": "2" * 64, "device_binding_sha256": "3" * 64, "source_binding_sha256": "4" * 64,
            "session_binding_sha256": "5" * 64, "consent_generation": "22222222-2222-4222-8222-222222222222",
            "original_authorize_request_sha256": "6" * 64, "activity_id": "Opaque:Activity.ꜵ",
            "presentation_id": "Original-Presentation", "presentation_generation": "Original-Generation",
            "attributes_utf8_sha256": "7" * 64, "native_token_sha256": "8" * 64,
            "expected_registration_operation_id": None, "issued_at_ms": 1000, "expires_at_ms": 9000,
            "original_activity_expires_at_ms": 25_000,
        }
        self.challenge = {"version": 1, "challenge_id": "33333333-3333-4333-8333-333333333333",
            "nonce_b64url": "A" * 43, "first_role": True, "original_sha256": digest(self.original),
            "deadline_ms": 6500}

    def transcripts(self, *, original=None, challenge=None, paired_evidence_expires_ms=7000):
        return signing_transcripts(original or self.original, challenge or self.challenge,
            now_ms=2000, paired_evidence_expires_ms=paired_evidence_expires_ms)

    def test_exact_first_role_domain_and_current_regular_role(self):
        role, first = self.transcripts()
        suffix = ["POST", "/v1/push/live-activity/ordinary/target/confirm", self.challenge, self.original]
        self.assertEqual(json.loads(role), ["DJC-ORDINARY-ACTIVITY-TARGET-V1", *suffix])
        self.assertEqual(json.loads(first), ["DJC-ORDINARY-ACTIVITY-FIRST-ROLE-POSSESSION-V1", *suffix])
        _, later = self.transcripts(challenge=self.challenge | {"first_role": False})
        self.assertIsNone(later)

    def test_closed_challenge_and_original_do_not_accept_rebound_values(self):
        for field, value in (("role_core_key_thumbprint", "a" * 64), ("activity_id", "another"),
            ("expected_registration_operation_id", "44444444-4444-4444-8444-444444444444"),
            ("native_token_sha256", "9" * 64), ("consent_generation", "55555555-5555-4555-8555-555555555555"),
            ("apns_environment", "sandbox"), ("version", True)):
            with self.subTest(field=field), self.assertRaises(RichError):
                self.transcripts(original=self.original | {field: value})
        for field, value in (("nonce_b64url", "A" * 42 + "B"), ("deadline_ms", 7001), ("first_role", 1),
            ("unexpected", True), ("original_sha256", "0" * 64)):
            with self.subTest(field=field), self.assertRaises(RichError):
                self.transcripts(challenge=self.challenge | {field: value})
        with self.assertRaises(RichError):
            self.transcripts(paired_evidence_expires_ms=6499)

    def test_terminal_request_has_no_content_and_pins_exact_original(self):
        operation = "44444444-4444-4444-8444-444444444444"
        request = end_request(self.original, operation, captured_ms=20_000, deadline_ms=24_000)
        self.assertEqual(request, {"version": 1, "event": "end",
            "transport_operation_id": "paired", "activity_id": self.original["activity_id"],
            "registration_operation_id": self.original["operation_id"], "operation_id": operation,
            "session_binding_sha256": self.original["session_binding_sha256"],
            "consent_generation": self.original["consent_generation"],
            "original_authorize_request_sha256": self.original["original_authorize_request_sha256"],
            "issued_at_ms": 20_000, "expires_at_ms": 24_000})
        challenge = {key: self.challenge[key] for key in ("version", "challenge_id", "nonce_b64url")}
        challenge.update(request_sha256=digest(request), deadline_ms=23_000)
        transcript = end_signing_transcript(self.original, operation, challenge,
            captured_ms=20_000, deadline_ms=24_000, now_ms=21_000)
        self.assertEqual(json.loads(transcript), ["DJC-ORDINARY-ACTIVITY-DISPATCH-V1", "POST",
            "/v1/push/live-activity/ordinary/dispatch", challenge, request])
        for field in ("activity_id", "session_binding_sha256", "consent_generation"):
            with self.subTest(field=field), self.assertRaises(RichError):
                end_signing_transcript(self.original | {field: "different"}, operation, challenge,
                    captured_ms=20_000, deadline_ms=24_000, now_ms=21_000)
        with self.assertRaises(RichError):
            end_request(self.original, operation, captured_ms=20_000, deadline_ms=25_001)
        with self.assertRaises(RichError):
            end_signing_transcript(self.original, operation, challenge,
                captured_ms=20_000, deadline_ms=24_000, now_ms=23_000)


    def test_neutral_update_uses_separate_exact_domain_and_original_window(self):
        opt_in = self.original | {"update_scope": UPDATE_SCOPE}
        operation = "44444444-4444-4444-8444-444444444444"
        times = dict(captured_ms=20_000, deadline_ms=24_000, observed_ms=19_000, stale_ms=25_000)
        request = update_request(opt_in, operation, revision=2, **times)
        challenge = {key: self.challenge[key] for key in ("version", "challenge_id", "nonce_b64url")}
        challenge.update(request_sha256=digest(request), deadline_ms=23_000)
        self.assertEqual(json.loads(update_signing_transcript(request, challenge, now_ms=21_000)),
            ["DJC-ORDINARY-ACTIVITY-UPDATE-V1", "POST", UPDATE_PATH, challenge, request])
        with self.assertRaises(RichError):
            update_request(self.original, operation, revision=2, **times)
        with self.assertRaises(RichError):
            end_signing_transcript(opt_in, operation, challenge,
                captured_ms=20_000, deadline_ms=24_000, now_ms=21_000)
        for override in ({"observed_ms": 999}, {"observed_ms": 20_001}, {"stale_ms": 25_001},
                {"deadline_ms": 25_001}, {"captured_ms": 23_000, "deadline_ms": 22_999},
                {"observed_ms": True}, {"deadline_ms": "24000"}):
            with self.subTest(override=override), self.assertRaises(RichError):
                update_request(opt_in, operation, revision=2, **(times | override))
        for mutation in ({"source_observed_at_ms": 19_001}, {"event": "end"}, {"track": "not permitted"}):
            with self.subTest(mutation=mutation), self.assertRaises(RichError):
                update_signing_transcript(request | mutation, challenge, now_ms=21_000)
        with self.assertRaises(RichError):
            update_signing_transcript(request, challenge, now_ms=23_000)
        with self.assertRaises(RichError):
            update_request(opt_in, operation, revision=True, **times)


    def test_shared_provider_receipt_preserves_exact_effect_and_rejects_malformed_evidence(self):
        original = {"version": 1, "state": "provider_accepted", "operation_id": "exact",
                    "provider_status": 200}
        def response(body):
            return SimpleNamespace(status=200, body=body)
        self.assertEqual(activity_effect_receipt(response(original), "exact", "unavailable"),
                         ("provider_accepted", 200))
        self.assertEqual(activity_effect_receipt(response(
            {**original, "state": "provider_rejected", "provider_status": 410}), "exact", "unavailable"),
            ("provider_rejected", 410))
        for override in ({"operation_id": "other"}, {"version": True}, {"provider_status": 200.0},
                         {"state": "surface_visible"}, {"unexpected": True}):
            with self.subTest(override=override), self.assertRaises(RichError):
                activity_effect_receipt(response({**original, **override}), "exact", "unavailable")
