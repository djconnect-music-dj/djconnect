"""Offline checks for the non-authorizing Apple archive reviewer."""
import unittest
from unittest.mock import patch

from scripts.runner import verify_apple_controller_archive as v


class ArchiveReviewTests(unittest.TestCase):
    def setUp(self):
        self.release = dict(id=v.DRAFT, draft=True, tag_name="review-ipad-40595-controller-5f5d0db4",
                            assets=[dict(id=i, name=n, size=s, digest="sha256:" + h, state="uploaded")
                                    for i, n, s, h in (v.SOURCES, v.ARCHIVE)])

    def get(self, path):
        if not path:
            return dict(id=v.REGISTRY_ID, private=True, full_name=v.REGISTRY)
        self.assertEqual(path, f"/releases/{v.DRAFT}")
        return self.release

    def test_exact_draft(self):
        v.check_registry(self.get)

    def test_private_repository_required(self):
        for key, value in (("id", 1), ("private", False), ("full_name", "wrong/name")):
            root = self.get("")
            root[key] = value
            with self.assertRaises(ValueError):
                v.check_registry(lambda _: root)

    def test_draft_drift(self):
        for key, value in (("id", 1), ("tag_name", "old"), ("draft", False),
                           ("assets", self.release["assets"] * 2)):
            with patch.dict(self.release, {key: value}), self.assertRaises(ValueError):
                v.check_registry(self.get)

    def test_asset_drift(self):
        for row in self.release["assets"]:
            for key, value in (("id", 0), ("digest", "wrong"), ("state", "pending"),
                               ("name", "replacement"), ("size", 0)):
                with patch.dict(row, {key: value}), self.assertRaises(ValueError):
                    v.check_registry(self.get)

    def test_altered_archive(self):
        with self.assertRaises(ValueError):
            v.checked_bytes(b"xyz", (1, "test", 3, v.digest(b"abc")))

    def test_ref_drift(self):
        heads = iter([v.REVISION, "0" * 40])
        with patch.object(v, "rebuild", return_value=b"x"), patch.object(
                v, "ARCHIVE", (1, "test", 1, v.digest(b"x"))), self.assertRaises(ValueError):
            v.verify(self.get, lambda _: b"x", None, lambda: next(heads))

    def test_recheck_before_output(self):
        def download(ident):
            if ident == v.ARCHIVE[0]:
                self.release["draft"] = False
            return b"x"
        with patch.object(v, "rebuild", return_value=b"x"), patch.object(
                v, "checked_bytes", side_effect=lambda data, _: data), self.assertRaises(ValueError):
            v.verify(self.get, download, None, lambda: v.REVISION)

    def test_result_never_authorizes_activation(self):
        with patch.object(v, "rebuild", return_value=b"x"), patch.object(
                v, "checked_bytes", side_effect=lambda data, _: data):
            result = v.verify(self.get, lambda _: b"x", None, lambda: v.REVISION)
        self.assertTrue(result["byte_identical"])
        self.assertFalse(result["activation_authorized"])
