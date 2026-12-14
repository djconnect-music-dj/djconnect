"""Offline fault cases for the hosted readback gate."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scripts.runner import verify_apple_controller_evidence as e


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        p = e.REVIEW
        self.now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        self.item = dict(id=p.artifact, expired=False, name=f"apple-controller-comparison-{p.run}-1",
                         digest="sha256:" + p.archive_sha256, size_in_bytes=607,
                         workflow_run=dict(id=p.run, head_sha=p.revision, head_branch=e.BRANCH,
                                           repository_id=e.REGISTRY_ID, head_repository_id=e.REGISTRY_ID),
                         created_at=self.now.isoformat(), expires_at=(self.now + timedelta(days=1)).isoformat())

    def test_exact(self):
        e.check_artifact(self.item, self.now)

    def test_expiry_boundary(self):
        for delta in (timedelta(days=1), timedelta(seconds=-1)):
            with self.assertRaises(ValueError):
                e.check_artifact(self.item, self.now + delta)

    def test_wrong_origin(self):
        for k, v in (("id", 1), ("head_sha", "a" * 40), ("head_repository_id", 1), ("head_branch", "main")):
            with patch.dict(self.item["workflow_run"], {k: v}), self.assertRaises(ValueError):
                e.check_artifact(self.item, self.now)

    def test_metadata_drift(self):
        for k, v in (("expired", True), ("digest", "wrong"), ("size_in_bytes", 0), ("id", 1)):
            with patch.dict(self.item, {k: v}), self.assertRaises(ValueError):
                e.check_artifact(self.item, self.now)

    def test_tampered_bytes(self):
        with self.assertRaises(ValueError):
            e.read_report(bytes(607), self.item, {})

    def test_no_ambient_cli_fallback(self):
        with patch.dict("os.environ", {}, clear=True), self.assertRaises(ValueError):
            e.verify_from_github()

    def test_reject_retried_run(self):
        p = e.REVIEW
        repo = {"id": e.REGISTRY_ID, "private": True}
        run = dict(repository=repo, head_repository=repo, id=p.run, head_sha=p.revision,
                   head_branch=e.BRANCH, event="push", run_attempt=2, workflow_id=p.workflow,
                   path=e.PATH, status="completed", conclusion="success")
        with self.assertRaises(ValueError):
            e.check_run(run, {}, b"")
