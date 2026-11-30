"""Isolate real loopback HTTP from the main suite's synthetic aiohttp modules."""

import os
import subprocess
import sys
import unittest
from pathlib import Path


class HostWakeOperatorConsentTransportTests(unittest.TestCase):
    def test_signed_consent_and_paired_intake_over_loopback(self):
        root = Path(__file__).resolve().parents[1]
        cases = (
            "test_real_http_signed_response_uses_exact_owner_task_and_rejects_replay",
            "test_http_refuses_wrong_signer_scope_authorization_and_closed_original",
            "test_paired_intake_notifies_protected_scheduler_and_needs_independent_ready_role",
            "test_original_resource_timeout_closes_pending_and_never_reserves_a_child",
            "test_http_rejects_noncanonical_body_and_ambient_credentials_before_lookup",
            "test_owner_retry_never_reserves_or_restores_same_display_parent",
        )
        prefix = "tests.host_wake_operator_consent_runner.OperatorConsentTests."
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "-q", *(prefix + case for case in cases)],
            cwd=root,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 6 tests", result.stderr)
        self.assertIn("OK", result.stderr)
