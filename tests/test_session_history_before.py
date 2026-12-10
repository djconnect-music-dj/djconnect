"""Bounded backwards owner history over real isolated SQLite."""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

package = types.ModuleType("custom_components.djconnect")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "djconnect")]
sys.modules.setdefault("custom_components.djconnect", package)

from custom_components.djconnect.historical_projection_before import async_timeline_anchored, async_timeline_before  # noqa: E402
from custom_components.djconnect.historical_projection_query import (  # noqa: E402
    HistoricalProjectionAccessDenied,
    HistoricalProjectionQueryService,
)
from custom_components.djconnect.persistence.history import HistoricalProjectionRepository  # noqa: E402
from custom_components.djconnect.persistence.service import PersistenceService  # noqa: E402
from custom_components.djconnect.persistence.sessions import ACTIVE, ENDED, PersistentSessionRepository  # noqa: E402
from custom_components.djconnect.persistence.sqlite import SQLitePersistenceProvider  # noqa: E402
from custom_components.djconnect.session_history_projection import HistoryQueryError  # noqa: E402


class TimelineBefore(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.store = PersistenceService(Path(self.scratch.name) / "before.sqlite", SQLitePersistenceProvider())
        await self.store.async_initialize()
        self.repo = HistoricalProjectionRepository(self.store)
        self.sessions = PersistentSessionRepository(self.store)
        self.query = HistoricalProjectionQueryService(self.repo)
        self.owner = "flow-owner"
        self.session = "many-flow-entries"
        await self._seed(self.session, self.owner, 520)

    async def asyncTearDown(self):
        await self.store.async_close()
        self.scratch.cleanup()

    async def _seed(self, sid, owner, count, *, start=0, create=True):
        if create:
            await self.sessions.async_create(owner, session_id=sid)
            await self.sessions.async_transition(owner, sid, ACTIVE)
        for batch in range(start, start + count, 20):
            await self.repo.async_append_entries(owner, sid, [
                {"kind": "playback_observed", "reference_id": f"test-track-{i}",
                 "body": {"item_id": str(i), "title": f"Visible {i}", "coverage": "observed_playing_not_full_listen"}}
                for i in range(batch, min(batch + 20, start + count))
            ])

    async def _head(self, sid=None):
        sid = sid or self.session
        reply = await self.query.async_timeline_window(self.owner, sid, window="tail", limit=1)
        return reply["revision"], reply["entries"][0]["entry_id"], reply["entries"][0]["order"]

    async def _page(self, revision, anchor, *, cursor="", owner=None, sid=None, limit=20):
        return await async_timeline_before(self.query, owner or self.owner, sid or self.session,
            revision=revision, anchor_entry_id=anchor, cursor=cursor, limit=limit)

    async def test_long_session_keyset_is_contiguous_and_bounded(self):
        revision, anchor, upper = await self._head()
        self.assertEqual(upper, 520)
        with patch.object(self.repo, "async_entry_records", wraps=self.repo.async_entry_records) as reads:
            upper_before = upper
            covered = []
            cursor = ""
            while True:
                page, _ = await self._page(revision, anchor, cursor=cursor)
                orders = [entry["order"] for entry in page["entries"]]
                self.assertEqual(orders, sorted(set(orders)))
                self.assertLess(page["scanned_order_max"], upper_before)
                self.assertEqual(orders[-1], upper_before - 1)
                upper_before = page["scanned_order_min"]
                self.assertIsNone(page["next_cursor"])
                covered.extend(orders)
                if not page["has_earlier"]:
                    self.assertTrue(page["scan_complete"])
                    self.assertIsNone(page["previous_cursor"])
                    break
                cursor = page["previous_cursor"]
            self.assertEqual(sorted(covered), list(range(1, upper)))
            self.assertEqual(reads.await_count, 26)
            for call in reads.await_args_list:
                self.assertEqual(call.args, (self.owner, self.session))
                self.assertEqual(call.kwargs["limit"], 251)
                self.assertTrue(call.kwargs["descending"])

    async def test_hidden_only_page_advances_without_revealing_body(self):
        revision, anchor, _ = await self._head()
        await self.store.async_in_transaction(lambda txn: txn.execute(
            "UPDATE djconnect_session_entries SET visibility='household' "
            "WHERE session_id=? AND entry_order BETWEEN 250 AND 519", (self.session,)
        ))
        revision, anchor, _ = await self._head()
        first, _ = await self._page(revision, anchor)
        self.assertEqual(first["entries"], [])
        self.assertEqual((first["scanned_order_min"], first["scanned_order_max"]), (270, 519))
        self.assertTrue(first["has_earlier"])
        second, _ = await self._page(revision, anchor, cursor=first["previous_cursor"])
        self.assertTrue(second["entries"])
        self.assertLess(second["scanned_order_max"], first["scanned_order_min"])
        self.assertEqual(second["entries"][-1]["order"], 249)

    async def test_owner_session_anchor_cursor_revision_and_limit_are_not_interchangeable(self):
        revision, anchor, _ = await self._head()
        page, _ = await self._page(revision, anchor)
        token = page["previous_cursor"]
        await self._seed("other-flow", self.owner, 3)
        other_revision, other_anchor, _ = await self._head("other-flow")
        with self.assertRaises(HistoricalProjectionAccessDenied):
            await self._page(revision, anchor, owner="wrong-owner")
        with self.assertRaises(HistoricalProjectionAccessDenied):
            await self._page(other_revision, anchor, sid="other-flow")
        with self.assertRaises(HistoricalProjectionAccessDenied):
            await self._page(revision, other_anchor)
        for args in ({"revision": "", "anchor": anchor},
                     {"revision": revision, "anchor": anchor, "cursor": token[:-8]},
                     {"revision": revision, "anchor": anchor, "cursor": token, "limit": 19},
                     {"revision": other_revision, "anchor": other_anchor, "cursor": token, "sid": "other-flow"},
                     {"revision": revision, "anchor": anchor, "limit": 51}):
            with self.subTest(args=args), self.assertRaises(HistoryQueryError):
                await self._page(**args)
        await self._seed(self.session, self.owner, 1, start=520, create=False)
        with self.assertRaisesRegex(HistoryQueryError, "invalid_history_cursor"):
            await self._page(revision, anchor, cursor=token)
        changed_revision, latest_anchor, _ = await self._head()
        with self.assertRaisesRegex(HistoryQueryError, "invalid_history_cursor"):
            await self._page(changed_revision, latest_anchor, cursor=token)

    async def test_archived_reverse_denied_while_existing_forward_contract_unchanged(self):
        revision, anchor, _ = await self._head()
        before, _ = await self._page(revision, anchor)
        self.assertTrue(before["previous_cursor"])
        await self.sessions.async_transition(self.owner, self.session, ENDED, historical_projections=self.repo)
        revision, anchor, _ = await self._head()
        for cursor in ("", before["previous_cursor"]):
            with self.assertRaises(HistoricalProjectionAccessDenied):
                await self._page(revision, anchor, cursor=cursor)
        forward = await self.query.async_timeline_window(self.owner, self.session, window="anchor",
                                                         anchor_entry_id=anchor, limit=20)
        self.assertEqual(forward["session"]["lifecycle_status"], ENDED)
        self.assertEqual([entry["entry_id"] for entry in forward["entries"]], [anchor])
        self.assertIsNone(forward["next_cursor"])
        self.assertNotIn("previous_cursor", forward)

    async def test_end_during_projection_and_expired_active_anchor_fail_closed(self):
        revision, anchor, _ = await self._head()
        first, _ = await self._page(revision, anchor)
        method = self.repo.async_entry_records
        async def ending(*args, **kwargs):
            rows = await method(*args, **kwargs)
            await self.sessions.async_transition(self.owner, self.session, ENDED, historical_projections=self.repo)
            return rows
        with patch.object(self.repo, "async_entry_records", side_effect=ending):
            with self.assertRaisesRegex(HistoryQueryError, "invalid_history_cursor"):
                await self._page(revision, anchor, cursor=first["previous_cursor"])
        await self._seed("still-active", self.owner, 22)
        revision, anchor, _ = await self._head("still-active")
        await self.store.async_in_transaction(lambda txn: txn.execute(
            "UPDATE djconnect_session_entries SET retained_until='2001-01-01T00:00:00+00:00' "
            "WHERE session_id=? AND entry_id=?", ("still-active", anchor)
        ))
        with self.assertRaises(HistoricalProjectionAccessDenied):
            await self._page(revision, anchor, sid="still-active")

    async def test_forward_gap_cursor_is_bounded_strict_directional_and_active_only(self):
        revision, last_anchor, _ = await self._head()
        reverse, _ = await self._page(revision, last_anchor)
        oldest = await self.query.async_timeline_page(self.owner, self.session, limit=1)
        anchor = oldest["entries"][0]["entry_id"]
        await self.store.async_in_transaction(lambda txn: txn.execute(
            "UPDATE djconnect_session_entries SET visibility='household' "
            "WHERE session_id=? AND entry_order BETWEEN 2 AND 519", (self.session,)
        ))
        async def forward(cursor="", limit=20):
            return (await async_timeline_anchored(self.query, self.owner, self.session,
                    anchor_entry_id=anchor, revision=revision, window="after",
                    limit=limit, cursor=cursor))[0]
        with patch.object(self.repo, "async_entry_records", wraps=self.repo.async_entry_records) as reads:
            first = await forward()
            second = await forward(first["next_cursor"])
            done = await forward(second["next_cursor"])
            self.assertEqual(reads.await_count, 3)
            self.assertEqual([x.kwargs for x in reads.await_args_list],
                             [{"after": x, "limit": 251} for x in (1, 251, 501)])
        for page, low, high in ((first, 2, 251), (second, 252, 501)):
            self.assertEqual(page["entries"], [])
            self.assertEqual((page["scanned_order_min"], page["scanned_order_max"]), (low, high))
            self.assertTrue(page["has_later"])
            self.assertFalse(page["scan_complete"])
            self.assertIsNone(page["previous_cursor"])
        self.assertEqual([e["order"] for e in done["entries"]], [520])
        self.assertTrue(done["scan_complete"])
        self.assertFalse(done["has_later"])
        self.assertIsNone(done["next_cursor"])
        with self.assertRaises(HistoryQueryError):
            await forward(reverse["previous_cursor"])
        with self.assertRaises(HistoryQueryError):
            await forward(first["next_cursor"], limit=19)
        with self.assertRaises(HistoryQueryError):
            await self._page(revision, last_anchor, cursor=first["next_cursor"])
        await self.sessions.async_transition(self.owner, self.session, ENDED, historical_projections=self.repo)
        with self.assertRaises(HistoricalProjectionAccessDenied):
            await forward(first["next_cursor"])
