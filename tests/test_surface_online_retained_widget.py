"""One projection for the authorized online Widget read and committed trigger."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import asyncio
import unittest

from custom_components.djconnect.surface_push_events import WidgetSignals
from custom_components.djconnect.surface_push_registry import SurfaceRegistration, SurfacePushRegistry
from custom_components.djconnect.surface_push_service import SurfacePushService, _online_retained_widget_frame


class OnlineRetainedWidgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.callback = None
        self.broadcast = SimpleNamespace(passive_grants={}, register_subscription=self.subscribe,
                                         unsubscribe=lambda unused: None)
        self.active = SimpleNamespace(broadcast=self.broadcast, session_id="original")
        self.base = dict(schema_version=2, state="active", now_playing={"item_id": "track"},
                         contribution={"text": "old transient copy"})
        self.latest = None
        self.grant_current = True
        self.current = True
        self.grant = SimpleNamespace(entry_id="this-device", surface="widget", projection_version=4,
                                     locked_display=False, authority=lambda: self.grant_current)
        self.key = ("this-device", "widget")
        project = _online_retained_widget_frame(self.active, self.key[0], lambda: self.active,
            lambda: self.current, lambda: deepcopy(self.base), self.project, False)
        admission = SimpleNamespace(projection=lambda: deepcopy(self.base), is_current=lambda: self.current,
                                    online_widget_projection=project)
        self.row = SurfaceRegistration("r", "g", 1, "key", admission,
            {"platform": "ios", "token_role": "widget", "consent": {"background_read": True}},
            100, "synthetic-read-only", phase="registered", online_widget=True)
        self.registry = SurfacePushRegistry(SimpleNamespace(now_ms=lambda: 1), None)
        self.registry._entries["r"] = self.row
        self.operations = []
        async def signal(admission, coordinate, *, operation_id):
            self.operations.append((operation_id, coordinate))
        self.registry.signal_widget = signal
        self.service = SimpleNamespace(registry=self.registry, closed=False, spawn=asyncio.create_task)
        self.service.widget_signal_frame = lambda row: SurfacePushService.widget_signal_frame(self.service, row)

    def subscribe(self, callback):
        self.callback = callback
        return "fixture"

    def project(self, active, grant, *, registry):
        self.assertIs(active, self.active)
        self.assertIs(grant, self.grant)
        self.assertIsNone(registry)
        return {**self.base, "schema_version": 4, "latest_contribution": deepcopy(self.latest),
                "artwork": [{"fixture": "must not escape"}]}

    def read(self):
        return self.registry.read("r", "synthetic-read-only", online=True)["passive_session"]

    async def test_exact_v4_read_and_non_playback_publication_trigger(self):
        fallback = self.read()
        self.assertNotIn("latest_contribution", fallback)
        self.assertIsNone(fallback["contribution"])
        self.assertEqual(fallback["contribution_status"], {"state": "suppressed", "reason": "surface_consent_required"})
        self.assertEqual(fallback["now_playing"], self.base["now_playing"])
        self.broadcast.passive_grants[self.key] = self.grant
        self.assertEqual(self.read()["schema_version"], 4)
        signal = WidgetSignals(self.service, self.row, self.broadcast)
        self.latest = {"moment_id": "original-event-1", "text": "qualified fixture"}
        self.callback({"event_type": "dj_moment_published"})
        self.callback({"event_type": "dj_moment_published"})
        await signal.task
        self.assertEqual(len(self.operations), 1)
        self.assertNotIn("qualified fixture", repr(self.operations))
        self.assertEqual(self.read()["latest_contribution"], self.latest)
        self.assertEqual(self.read()["artwork"], [])
        self.latest = {"moment_id": "original-event-2", "text": "newest fixture"}
        self.callback({"event_type": "dj_moment_published"})
        await signal.task
        self.assertEqual(len(self.operations), 2)
        self.assertEqual(self.read()["latest_contribution"], self.latest)

    async def test_wrong_entry_old_version_and_lock_scope_stay_v2(self):
        for wrong in (SimpleNamespace(**{**vars(self.grant), "entry_id": "other-device"}),
                      SimpleNamespace(**{**vars(self.grant), "projection_version": 2}),
                      SimpleNamespace(**{**vars(self.grant), "locked_display": True})):
            self.broadcast.passive_grants[self.key] = wrong
            self.assertNotIn("latest_contribution", self.read())
        self.assertEqual(self.read()["schema_version"], 2)

    async def test_expired_or_revoked_lease_does_not_restore_retained_copy(self):
        self.latest = {"moment_id": "original-event-1", "text": "fixture"}
        self.broadcast.passive_grants[self.key] = self.grant
        self.assertEqual(self.read()["latest_contribution"], self.latest)
        self.grant_current = False
        self.assertNotIn("latest_contribution", self.read())
        self.grant_current = True
        self.assertNotIn("latest_contribution", self.read())
        self.broadcast.passive_grants.pop(self.key)
        self.assertNotIn("latest_contribution", self.read())

    async def test_no_cross_session_and_old_path_unchanged(self):
        self.broadcast.passive_grants[self.key] = self.grant
        old = replace(self.row, online_widget=False)
        self.assertNotIn("latest_contribution", old.current_projection())
        self.assertEqual(old.current_projection()["contribution"], self.base["contribution"])
        self.active = SimpleNamespace(broadcast=self.broadcast, session_id="replacement")
        with self.assertRaisesRegex(ValueError, "surface_read_withdrawn"):
            self.read()
