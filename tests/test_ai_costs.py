"""AI accounting and exact paired Profile disclosure."""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_http_voice_helpers import install_http_stubs


class _MemoryStore:
    data = None

    async def async_load(self):
        return self.data

    def async_delay_save(self, get_data, delay):
        self.data = get_data()


class AiCostsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_http_stubs()
        cls.costs = importlib.import_module("custom_components.djconnect.ai_costs")
        cls.http = importlib.import_module("custom_components.djconnect.ai_costs_http")
        cls.help_observation = importlib.import_module("custom_components.djconnect.ask_dj.help_observation")
        cls.profile_observation = importlib.import_module("custom_components.djconnect.profile_observation")

    def test_exact_rolling_window_isolates_profiles_and_preserves_partial_estimates(self):
        costs = self.costs

        async def scenario():
            now = costs.WINDOW_DAYS * 86400
            clock = [1]
            store = _MemoryStore()
            ledger = costs.AiCostLedger(store, lambda: clock[0])
            await ledger.record("owner", "ask_dj", 900_000_000)
            clock[0] = 2
            await ledger.record("owner", "ask_dj", 15_000_000)
            await ledger.record("owner", "ask_dj", None)
            await ledger.record("other", "ask_dj", 800_000_000)
            clock[0] = now + 1
            reopened = costs.AiCostLedger(store, lambda: clock[0])
            channels = {row["id"]: row for row in (await reopened.summary("owner"))["channels"]}
            self.assertEqual(channels["ask_dj"]["estimated_cost_eur"], 0.015)
            self.assertTrue(channels["ask_dj"]["partial"])
            self.assertIsNone(channels["music_canvas"]["estimated_cost_eur"])
            self.assertNotIn("owner", store.data)

        asyncio.run(scenario())

    def test_scoped_trace_never_uses_another_hass_call(self):
        def fake_trace(context, count):
            events = [
                {"event_type": "async_process", "data": {"context": SimpleNamespace(id=context)}},
                {"event_type": "agent_detail", "data": {"stats": {"input_tokens": count, "output_tokens": 400}}},
            ]
            return SimpleNamespace(as_dict=lambda: {"events": events})

        mod = "homeassistant.components.conversation.trace"
        fake = SimpleNamespace(async_get_traces=lambda: [fake_trace("ours", 120), fake_trace("someone-else", 90_000)])
        with patch.dict(sys.modules, {mod: fake}):
            self.assertEqual(self.costs.conversation_token_usage("ours"), [(120, 400)])
            self.assertEqual(self.costs.conversation_token_usage("lost"), [])
        self.assertEqual(self.costs.text_cost("gpt-6-luna", [(1_000, 1_000)]), 550_105)
        self.assertIsNone(self.costs.text_cost("unknown", [(1_000, 1_000)]))

    def test_conversation_estimate_distinguishes_unreported_tariffs_and_tool_fees(self):
        statistics = [(1000, 1000)]
        reference = 550_105
        self.assertEqual(self.costs.conversation_cost(("gpt-6-luna", "default", False), statistics),
                         (reference, False))
        self.assertEqual(self.costs.conversation_cost(("gpt-6-luna", "auto", False), statistics),
                         (reference, True))
        self.assertEqual(self.costs.conversation_cost(("gpt-6-luna", "default", True), statistics),
                         (reference, True))
        self.assertEqual(self.costs.conversation_cost(("gpt-6-luna", "priority", False), statistics),
                         (None, False))

    def test_wrong_device_or_bearer_never_reads_costs(self):
        identifier = "djconnect-ios-ABCDEF012345"
        entry = SimpleNamespace(entry_id="entry", disabled_by=None, state=SimpleNamespace(value="loaded"),
                                data={"device_id": identifier, "client_type": "ios"}, options={})
        runtime = SimpleNamespace(entry=entry, device_token="local-test-bearer")
        hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda _: [entry]),
            data={"djconnect": {"entry": runtime}},
        )
        with patch.object(self.costs, "ledger") as store:
            for device, bearer in ((identifier, "wrong"),
                                   ("djconnect-ios-123456789012", runtime.device_token)):
                request = SimpleNamespace(query_string="", body_exists=False,
                                          headers={"X-DJConnect-Device-ID": device,
                                                   "Authorization": "Bearer " + bearer})
                result = asyncio.run(self.http.AiCostsView(hass).get(request))
                self.assertEqual(result.status, 401)
            store.assert_not_called()

    def test_route_refuses_to_read_a_profile_other_than_the_clients_expected_binding(self):
        actual = (object(), object(), "profile-b")
        async def summary(profile_id):
            self.assertEqual(profile_id, "profile-b")
            return {"currency": "EUR", "window_days": 30, "channels": []}

        test_cases = (
            ({}, 400, {"error": "invalid_request"}),
            ({"X-DJConnect-Profile-ID": "profile-a"}, 409, {"error": "profile_binding_changed"}),
            (SimpleNamespace(getall=lambda name, default: ["profile-b", "profile-a"]),
             400, {"error": "invalid_request"}),
            ({"X-DJConnect-Profile-ID": "profile-b"}, 200,
             {"currency": "EUR", "window_days": 30, "channels": [], "profile_id": "profile-b"}),
        )
        with (patch.object(self.costs, "paired_cost_profile", return_value=actual),
              patch.object(self.costs, "paired_cost_profile_current", return_value=True),
              patch.object(self.costs, "ledger", return_value=SimpleNamespace(summary=summary)) as store):
            for headers, status, body in test_cases:
                request = SimpleNamespace(query_string="", body_exists=False, headers=headers)
                response = asyncio.run(self.http.AiCostsView(object()).get(request))
                self.assertEqual(response.status, status)
                self.assertEqual(json.loads(response.body), body)
            store.assert_called_once()

    def test_route_rechecks_profile_binding_after_read(self):
        request = SimpleNamespace(query_string="", body_exists=False,
                                  headers={"X-DJConnect-Profile-ID": "original-profile"})
        original = (object(), "device", "ios")
        profile = SimpleNamespace(state="active")
        device = SimpleNamespace(client_type="ios", pairing_state="paired",
                                 binding_generation=1, linked_profile_id="original-profile")
        authorized = [True]
        snapshot = SimpleNamespace(
            current=lambda: authorized[0],
            household=SimpleNamespace(profiles={"original-profile": profile}, devices={"device": device}),
        )

        async def summary(profile_id):
            self.assertEqual(profile_id, "original-profile")
            authorized[0] = False
            return {"currency": "EUR"}

        with (patch.object(self.help_observation, "paired_runtime", return_value=original),
              patch.object(self.profile_observation, "capture_committed", return_value=snapshot),
              patch.object(self.costs, "ledger", return_value=SimpleNamespace(summary=summary))):
            response = asyncio.run(self.http.AiCostsView(object()).get(request))
        self.assertEqual(response.status, 401)
        self.assertEqual(json.loads(response.body), {"error": "unauthorized"})
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
