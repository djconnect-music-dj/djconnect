"""Offline route inventory. No enrollment, provider request or delivery claim."""
import ast
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

from tests.test_http_voice_helpers import install_http_stubs

install_http_stubs()

from custom_components.djconnect import const, host_wake_api_wire, host_wake_operator_consent_wire as operator
from custom_components.djconnect import live_activity_target_wire as activity
from custom_components.djconnect.host_wake_http import host_wake_views
from custom_components.djconnect.host_wake_ordinary_wire import WAKE_PATH
from custom_components.djconnect.moment_app_proof_http import CALLBACK_PATH
from custom_components.djconnect.native_alert_platform import ordinary_alert_outbound_prefix
from custom_components.djconnect.native_installation_runtime import InstallationHTTPS
from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.native_widget_issuer import widget_target
from custom_components.djconnect.native_widget_transport import _ROUTES as widget_routes
from custom_components.djconnect.push_evidence import PushChannel, PushRoute
from custom_components.djconnect.surface_issuer_wire import ACTIONS, PREFIX
from custom_components.djconnect.surface_push_http import surface_views
from custom_components.djconnect.surface_registration_http import registration_views
from custom_components.djconnect.watch_moment_first_key import WatchMomentFirstKeyView
from custom_components.djconnect.watch_moment_pre_key_scope import WatchMomentPreKeyScopeView
from custom_components.djconnect.watch_moment_preference_http import WatchMomentPreferenceView

DOCUMENT = Path(__file__).resolve().parents[1] / "docs/technical/inventory/push_routes.json"
# The Watch machine imports a real aiohttp dispatcher in an isolated suite.
# Inspect its literal path without replacing this suite's HA/aiohttp shims.
MACHINE_PATH, = (
    ast.literal_eval(node.value)
    for node in ast.parse(Path(const.__file__).with_name("watch_moment_machine_https.py").read_text()).body
    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    and node.targets[0].id == "MACHINE_PATH"
)
BASE = const.API_BASE
NATIVE = BASE + "/push/native/"
SURFACE = BASE + "/push/surface/"


class PushRouteInventoryTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.inventory = json.loads(DOCUMENT.read_text(encoding="utf-8"))
        cls.ha = set(cls.inventory["home_assistant_routes"])
        cls.api = set(cls.inventory["central_api_routes"])
        cls.probes = cls.inventory["probes"]

    def test_inventory_covers_real_core_views_and_lookup_routes(self):
        views = (*surface_views(None), *native_pair_enrollment_views(None),
                 *host_wake_views(None), *registration_views(None),
                 *(WatchMomentFirstKeyView(None, action) for action in ("challenge", "register", "status")),
                 WatchMomentPreferenceView, WatchMomentPreKeyScopeView)
        registered = {v.url for v in views} | {
            const.API_PUSH_BOOTSTRAP, const.API_PUSH_REGISTER, const.API_PUSH_UNREGISTER,
            CALLBACK_PATH, operator.PATH, operator.DISPATCH_PATH,
        }
        self.assertEqual(registered, {path for path in self.ha if path.startswith(tuple(
            BASE + part for part in ("/push/", "/native/widget/", "/session/rich/push/",
                                    "/surface_registration/", "/host-wake/operator/")
        ))})
        self.assertEqual(self.probes["P1"]["read_paths"], [const.API_ASK_DJ_HISTORY, const.API_ASK_DJ_PRIVATE_REPLY])
        self.assertIn(const.API_SESSION_HISTORY_OPEN, self.probes["P2"]["read_paths"])
        self.assertIn(SURFACE + "widget/read-rendering-v1", self.probes["P3"]["read_paths"])
        self.assertIn(SURFACE + "widget/read-cover-v1", self.probes["P3"]["read_paths"])
        self.assertIn(NATIVE + "live-activity/target/cover-v1", self.probes["P4"]["read_paths"])
        self.assertEqual(set(self.probes["P5"]["read_paths"]), {SURFACE + "watch-read", SURFACE + "widget/read-online"})

    async def test_real_transport_paths_before_any_network_call(self):
        transport = InstallationHTTPS()
        transport._post = AsyncMock()
        for method, actions in (
            (transport.post_paired_transport, "challenge register status renew retire restore-evidence"),
            (transport.post_alert_consent, "challenge apply status"),
            (transport.post_activity_target, "challenge confirm withdraw-first"),
            (transport.post_activity_end, "challenge end withdraw"),
            (transport.post_activity_update, "challenge update"),
            (transport.post_activity_playback_update, "challenge update"),
            (transport.post_host_wake_witness, "challenge confirm offer role/challenge role/complete origin/challenge origin/confirm withdraw"),
            (transport.post_host_wake_target, "policy challenge confirm"),
            (transport.post_host_wake_dispatch, "challenge dispatch"),
            (transport.post_ordinary_ask_dj, "challenge dispatch status"),
            (transport.post_portable_moment, "challenge dispatch"),
            (transport.post_first_key, "challenge register status/challenge status"),
        ):
            options = [{"client_type": family} for family in ("ios", "macos")] if method in (
                transport.post_ordinary_ask_dj, transport.post_portable_moment
            ) else [{"currentness": {}}] if method == transport.post_first_key else [{}]
            for action in actions.split():
                for kwargs in options:
                    await method(action, {}, "synthetic", guard=lambda: None, deadline=0, **kwargs)
        sent = {call.args[1] for call in transport._post.await_args_list}
        sent.update(widget_routes.values())
        sent.update(PREFIX + action for action in ACTIONS)
        sent.update(host_wake_api_wire.PREFIX + action for action in host_wake_api_wire.ROUTES)
        sent.update({operator.INTAKE_PATH, MACHINE_PATH, "/v1/push/registration/status", "/v1/push/event"})
        self.assertFalse(sent - self.api, sent - self.api)

    def test_five_channels_reference_only_known_routes(self):
        self.assertEqual(set(self.probes), {"P1", "P2", "P3", "P4", "P5"})
        self.assertEqual(len(self.ha), len(self.inventory["home_assistant_routes"]))
        self.assertEqual(len(self.api), len(self.inventory["central_api_routes"]))
        self.assertEqual({probe["channel"] for probe in self.probes.values()}, {c.value for c in PushChannel})
        for case, probe in self.probes.items():
            self.assertTrue(set(self.inventory["transport"]["source_and_observation_paths"][case]) <= self.ha)
            self.assertTrue(set(probe["read_paths"]) <= self.ha)
            for item in probe["deliveries"] + probe.get("supporting", []):
                self.assertIn(item["dispatch"], self.api)
                self.assertIn(item["consent_path"], self.ha)
                self.assertNotEqual(item["dispatch"], self.inventory["transport"]["diagnostic_only"])
            for item in probe["deliveries"]:
                self.assertIn(item["route"], {r.value for r in PushRoute})

    def test_consent_and_apns_target_cannot_cross_channels(self):
        for case, channel, consent in (("P1", "ask-dj", "ask_dj"), ("P2", "moments", "dj_moments_v1")):
            probe = self.probes[case]
            self.assertEqual(probe["consent"], consent)
            rows = {r["route"]: r for r in probe["deliveries"]}
            self.assertEqual(len(rows), len(probe["deliveries"]))
            self.assertEqual(set(rows), {"ordinary_ios", "ordinary_macos", "relay_ios",
                                         "relay_watchos" if case == "P1" else "watch_moment_owned"})
            for route, row in rows.items():
                family = row["client_type"]
                self.assertEqual((row["token_class"], row["push_type"], row["topic"]),
                                 ("app_device", "alert", widget_target(family)["app_bundle_id"]))
                if route.startswith("ordinary_"):
                    self.assertEqual(row["consent_path"], NATIVE + "installation/alerts/consent")
                    self.assertEqual(row["dispatch"], ordinary_alert_outbound_prefix(channel, family) + "dispatch")
                elif route == "watch_moment_owned":
                    self.assertEqual((family, row["dispatch"], row["consent_path"]),
                                     ("watchos", MACHINE_PATH, WatchMomentPreferenceView.url))
                else:
                    self.assertNotEqual(family, "macos")
                    self.assertEqual(row["scope"], "compatibility_only")
                    self.assertEqual(row["dispatch"], "/v1/push/event" if case == "P1" else "/v1/push/moments/ios")
                    self.assertEqual(row["consent_path"], const.API_PUSH_REGISTER)
        for case, clients in (("P3", {"ios", "macos"}), ("P5", {"watchos"})):
            rows = self.probes[case]["deliveries"]
            self.assertEqual({r["client_type"] for r in rows}, clients)
            for row in rows:
                target = widget_target(row["client_type"])
                self.assertEqual(row["consent_path"], NATIVE + "consent/widgetkit")
                self.assertEqual((row["token_class"], row["push_type"], row["dispatch"]),
                                 ("widget", "widgets", widget_routes["event"]))
                self.assertEqual(row["topic"], target["app_bundle_id"] + ".push-type.widgets")
                self.assertEqual(row["extension_bundle"], target["extension_bundle_id"])
                self.assertEqual(row["widget_kind"], target["widget_kind"])
        direct = self.probes["P4"]["deliveries"]
        self.assertEqual({r["dispatch"] for r in direct},
                         {activity.END_PATH, activity.UPDATE_PATH, activity.PLAYBACK_UPDATE_PATH})
        for row in direct:
            self.assertEqual((row["client_type"], row["token_class"], row["push_type"], row["topic"]),
                             ("ios", activity.ROLE, "liveactivity", "dev.djconnect.ios.push-type.liveactivity"))
            self.assertEqual(row["consent_path"], NATIVE + "consent/live-activity")
        wake, = self.probes["P4"]["supporting"]
        self.assertEqual(wake["consent_path"], NATIVE + "consent/live-activity")
        self.assertEqual(wake["token_class"], "app_device")
        self.assertEqual((wake["dispatch"], wake["role"], wake["push_type"], wake["topic"]),
                         (WAKE_PATH + "dispatch", "host_app_wake", "background", "dev.djconnect.ios"))


if __name__ == "__main__":
    unittest.main()
