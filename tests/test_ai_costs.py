"""AI accounting and exact paired Profile disclosure."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from decimal import Decimal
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

    def test_image_output_pricing_uses_provider_dimensions_and_resolved_quality(self):
        cost = self.costs.openai_image_output_cost
        nanos = self.costs._eur_nanos

        self.assertEqual(cost("gpt-image-2.5-flare", "1024x1024", "medium"),
                         nanos(Decimal("0.01317")))
        self.assertEqual(cost("gpt-image-2.5-flare", "1536x1024", "high"),
                         cost("gpt-image-2.5-flare", "1024x1536", "high"))
        self.assertEqual(cost("gpt-image-2.5-flare", "1672x941", "high"),
                         nanos(Decimal("0.03474")))
        self.assertEqual(cost("gpt-image-2.6-flare", "1024x1024", "low"),
                         nanos(Decimal("0.02472")))
        for model, size, quality in (
            ("other", "1024x1024", "medium"),
            ("gpt-image-2.5-flare", "1024x1024", "auto"),
            ("gpt-image-2.5-flare", "1280x720", None),
            ("gpt-image-2.5-flare", "4096x1024", "medium"),
            ("gpt-image-2.5-flare", "auto", "medium"),
        ):
            self.assertIsNone(cost(model, size, quality))

    def test_music_canvas_prices_only_completed_images_from_its_own_profile_task(self):
        render = importlib.import_module("custom_components.djconnect.music_canvas_render")
        pipeline = importlib.import_module("custom_components.djconnect.pipeline")
        ledger = self.costs.AiCostLedger(_MemoryStore())

        class ImageGenerationCall(SimpleNamespace):
            pass

        @contextmanager
        def get_session(hass):
            yield SimpleNamespace(content=[])

        @contextmanager
        def get_log(hass, session):
            yield session

        class ImageEntity:
            async def internal_async_generate_image(self, session, task, context):
                for call in (
                    ImageGenerationCall(id="finished", status="completed", size="1024x1024", quality="medium"),
                    ImageGenerationCall(id="finished", status="completed", size="1024x1024", quality="medium"),
                    ImageGenerationCall(id="unfinished", status="failed", size="1024x1024", quality="max"),
                ):
                    session.content.append(SimpleNamespace(native=call))
                return SimpleNamespace(model="gpt-image-2.5-flare", mime_type="image/png", image_data=b"image")

        ImageEntity.__module__ = "homeassistant.components.openai_conversation.ai_task"
        mod = "openai.types.responses.response_output_item"
        fixtures = {
            mod: SimpleNamespace(ImageGenerationCall=ImageGenerationCall),
            "homeassistant.components.ai_task": SimpleNamespace(GenImageTask=SimpleNamespace),
            "homeassistant.components.conversation": SimpleNamespace(async_get_chat_log=get_log),
            "homeassistant.helpers.chat_session": SimpleNamespace(async_get_chat_session=get_session),
        }

        async def scenario():
            with self.costs.cost_scope("canvas-owner", "music_canvas"):
                self.assertEqual(await render.generate(object(), "art"), b"image")
            with self.costs.cost_scope("other-profile", "music_canvas"):
                self.assertEqual(await render.generate(object(), "art"), b"image")
            expected = self.costs.openai_image_output_cost("gpt-image-2.5-flare", "1024x1024", "medium")
            for profile in ("canvas-owner", "other-profile"):
                row = next(row for row in (await ledger.summary(profile))["channels"] if row["id"] == "music_canvas")
                self.assertEqual(row["estimated_cost_eur"], expected / 1_000_000_000)
                self.assertTrue(row["partial"])
            self.assertTrue(all(row["estimated_cost_eur"] is None
                                for row in (await ledger.summary("unrelated"))["channels"]))

        with (patch.dict(sys.modules, fixtures),
              patch.object(render, "generation_available", return_value=True),
              patch.object(render, "selected_image_provider", return_value=("image", ImageEntity())),
              patch.object(pipeline, "llm_backend_observation_key"),
              patch.object(pipeline, "observe_llm_backend"),
              patch.object(self.costs, "ledger", return_value=ledger)):
            asyncio.run(scenario())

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
