"""Exercise the offline physical evidence gate using synthetic records only."""
import unittest

from tools.verification.verify_push_review_evidence import assess, DEVICE_CHANNELS, EVENTS


def complete_record():
    relay = {"worker_version": "fixture-worker", "configuration_digest": "0" * 64}
    installations = ["ha-a", "ha-b"]
    devices = {"phone": "iphone", "tablet": "ipad", "desktop": "mac", "laptop": "mac", "watch": "watch"}
    cells = []
    for ha in installations:
        for device, platform in devices.items():
            for channel in DEVICE_CHANNELS[platform]:
                evidence = f"{ha}.{device}.{channel}"
                cells.append({
                    "ha": ha, "device": device, "channel": channel, "signing_type": "development",
                    "apns_environment": "sandbox", "artifact_sha256": "1" * 64,
                    "installed_readback": True, "signature_and_profile_verified": True,
                    "app_attest": {"state": "verified", "environment": "development"},
                    "visible_events": dict.fromkeys(EVENTS[channel], True),
                    "observations": [evidence + ".one", evidence + ".two"],
                    "recovery_case": "temporary_offline", "recovery_passed": True,
                    "cross_install_denied": True, "duplicate_visible": False,
                })
    return {
        "version": 1, "evidence_kind": "physical", "relay": {"before": relay, "after": relay.copy()},
        "installations": installations, "independent_pairings": True, "devices": devices, "cells": cells,
        "signing_comparison": {"ha": "ha-a", "device": "phone", "sandbox_verified": True,
                               "production_verified": True, "development_artifact": "1" * 64,
                               "distribution_artifact": "2" * 64},
    }


class PushReviewEvidenceTests(unittest.TestCase):
    def test_complete_shape_is_not_an_assertion_about_any_live_device(self):
        self.assertEqual(assess(complete_record()), [])
        record = complete_record()
        record["evidence_kind"] = "simulator"
        self.assertTrue(assess(record))

    def test_reconfigured_relay_mixed_build_or_signing_cannot_pass(self):
        for field in ("worker", "build", "realm", "signing_comparison", "ha", "app_attest", "profile"):
            with self.subTest(field=field):
                record = complete_record()
                if field == "worker":
                    record["relay"]["after"]["worker_version"] = "a-later-deploy"
                elif field == "build":
                    record["cells"][-1]["artifact_sha256"] = "3" * 64
                elif field == "realm":
                    record["cells"][-1]["apns_environment"] = "production"
                elif field == "signing_comparison":
                    record["signing_comparison"]["production_verified"] = False
                elif field == "app_attest":
                    record["cells"][0]["app_attest"]["state"] = "not_required"
                elif field == "profile":
                    record["cells"][0]["signature_and_profile_verified"] = False
                else:
                    record["independent_pairings"] = False
                self.assertTrue(assess(record))

    def test_apns_only_reused_proof_wrong_watch_surface_and_cross_ha_are_not_success(self):
        for condition in ("apns_only", "reused", "mirror", "cross_install", "missing_background"):
            with self.subTest(condition=condition):
                record = complete_record()
                if condition == "apns_only":
                    cell = record["cells"][0]
                    cell["provider_accepted"] = True
                    cell["visible_events"] = {}
                elif condition == "reused":
                    record["cells"][1]["observations"] = record["cells"][0]["observations"]
                elif condition == "mirror":
                    record["cells"][-1]["visible_events"] = {"watch_alert_mirrored": True}
                elif condition == "cross_install":
                    record["cells"][0]["cross_install_denied"] = False
                else:
                    next(cell for cell in record["cells"] if cell["channel"] == "live_activity")[
                        "visible_events"]["updated_in_background"] = False
                self.assertTrue(assess(record))

    def test_missing_or_unexpected_device_cell_cannot_disappear_from_matrix(self):
        record = complete_record()
        record["cells"].pop()
        self.assertIn("1 required physical cells missing", assess(record))
        record["devices"].pop("laptop")
        self.assertTrue(assess(record))
