"""Widget reloads from accepted source observations, never a renderer clock."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from tests.test_surface_push_broadcast import Broadcast

from custom_components.djconnect.surface_push_events import WidgetSignals


class WidgetSourceRefreshTests(unittest.IsolatedAsyncioTestCase):
    def observe(self, seconds, *, deadline=None):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        expires = seconds + 120 if deadline is None else deadline
        self.frame["now_playing"] = {
            "item_id": "original",
            "observed_at": (start + timedelta(seconds=seconds)).isoformat(),
            "expires_at": (start + timedelta(seconds=expires)).isoformat(),
        }

    async def asyncSetUp(self):
        self.frame = {"state": "active", "schema_version": 2}
        self.observe(0)
        self.row = SimpleNamespace(metadata={"platform": "macos"}, registration_id="registered",
                                   admission=object(), coordinate=lambda: {}, live=lambda now: True)
        registry = SimpleNamespace(_entries={"registered": self.row}, signal_widget=AsyncMock(),
                                   journal=SimpleNamespace(now_ms=lambda: 1))
        self.send = registry.signal_widget
        self.service = SimpleNamespace(registry=registry, closed=False, spawn=asyncio.create_task,
                                       widget_signal_frame=lambda row: self.frame, _signals={})
        self.broadcast = Broadcast()
        self.signals = WidgetSignals(self.service, self.row, self.broadcast)
        self.assertTrue(self.broadcast.fresh_playback)

    async def asyncTearDown(self):
        self.signals.stop()

    async def emit(self, kind="playback_changed"):
        self.broadcast.emit(kind)
        if self.signals.task:
            await self.signals.task

    async def test_only_new_observations_with_advancing_expiry_refresh_a_long_track(self):
        for seconds, count in ((10, 0), (89, 0), (90, 1), (90, 1), (125, 1), (179, 1), (180, 2)):
            self.observe(seconds)
            await self.emit()
            self.assertEqual(self.send.await_count, count)
        self.observe(275, deadline=300)
        await self.emit()
        self.assertEqual(self.send.await_count, 2)

    async def test_no_refresh_from_renderer_ticks_read_time_or_unqualified_dates(self):
        self.frame.update(as_of="2026-01-01T00:01:40Z", expires_at="2026-01-01T00:03:40Z")
        await self.emit()
        self.observe(100)
        await self.emit("playback_progress")
        await self.emit("session_flow_updated")
        self.frame["now_playing"]["observed_at"] = "invalid"
        await self.emit()
        self.send.assert_not_awaited()

    async def test_capacity_refusal_preserves_window_and_ended_session_cannot_refresh(self):
        self.observe(91)
        self.service.spawn = lambda coroutine: coroutine.close()
        await self.emit()
        self.service.spawn = asyncio.create_task
        self.observe(93)
        await self.emit()
        self.send.assert_awaited_once()
        await self.emit("broadcast_stopped")
        self.observe(190)
        await self.emit()
        self.send.assert_awaited_once()
