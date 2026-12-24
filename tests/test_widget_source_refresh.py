"""Widget reloads from accepted source observations, never a renderer clock."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from tests.test_surface_push_broadcast import Broadcast

from custom_components.djconnect.surface_push_contract import SurfacePushError
from custom_components.djconnect.surface_push_events import WidgetSignals
from custom_components.djconnect.surface_push_registry import SurfaceRegistration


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
        self.row = SurfaceRegistration(
            "registered", "original", 1, "key", SimpleNamespace(is_current=lambda: True),
            {"platform": "macos", "token_role": "widget"}, 3_600_000, "reader",
            phase="registered", online_widget=True,
        )
        self.wall_ms = 1
        registry = SimpleNamespace(_entries={"registered": self.row},
                                   signal_widget=AsyncMock(return_value={"provider_accepted": True}),
                                   journal=SimpleNamespace(now_ms=lambda: self.wall_ms))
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

    async def test_cancelled_observation_does_not_consume_the_refresh_window(self):
        async def interrupted():
            asyncio.current_task().cancel()
            self.broadcast.emit("playback_changed")
            await asyncio.sleep(0)

        self.observe(91)
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(interrupted())
        self.send.assert_not_awaited()
        self.assertTrue(self.signals.current())
        self.assertIsNone(self.signals.pending)
        self.observe(93)
        await self.emit()
        self.send.assert_awaited_once()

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

    async def test_unconfirmed_signal_recovers_from_a_fresh_sample_without_replay(self):
        self.send.return_value = {"success": False, "provider_accepted": False}
        self.frame["mood"] = "party"
        await self.emit("mood_changed")
        original = self.send.await_args.kwargs["operation_id"]
        self.assertTrue(self.signals.current())
        self.observe(10)
        await self.emit()
        self.send.assert_awaited_once()
        self.wall_ms += 16_000
        self.send.return_value = {"provider_accepted": True}
        await self.emit()
        self.assertEqual(self.send.await_count, 2)
        self.assertNotEqual(self.send.await_args.kwargs["operation_id"], original)
        await self.emit()
        self.assertEqual(self.send.await_count, 2)

    async def test_dispatch_error_preserves_current_widget_for_different_event(self):
        self.send.side_effect = SurfacePushError("surface_unavailable", 503)
        self.frame["mood"] = "party"
        await self.emit("mood_changed")
        original = self.send.await_args.kwargs["operation_id"]
        self.assertTrue(self.signals.current())
        self.send.side_effect = None
        self.frame["mood"] = "groove"
        await self.emit("mood_changed")
        self.assertEqual(self.send.await_count, 2)
        self.assertNotEqual(self.send.await_args.kwargs["operation_id"], original)
