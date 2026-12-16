"""The native DJConnect options entry point for SwitchBot frame setup."""
import importlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.test_config_flow_helpers import install_homeassistant_stubs


class SwitchBotProfileOptionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        install_homeassistant_stubs()
        self.feature = importlib.import_module("custom_components.djconnect.config_flow")
        self.entry = SimpleNamespace(data={}, options={})
        self.flow = self.feature.DJConnectOptionsFlow(self.entry)
        self.flow.async_abort = lambda **kwargs: {"type": "abort", **kwargs}
        self.user = SimpleNamespace(id="mock-admin", is_active=True, is_admin=True, system_generated=False)
        self.request = {"ha_user": self.user}
        self.loaded = SimpleNamespace(entry_id="native-cloud", domain="switchbot_cloud",
                                      state=SimpleNamespace(value="loaded"))
        self.unloaded = SimpleNamespace(entry_id="not-loaded", domain="switchbot_cloud",
                                        state=SimpleNamespace(value="not_loaded"))
        self.legit = self.make_device("exact-frame")
        disabled = self.make_device("disabled-frame")
        disabled.disabled_by = "user"
        self.devices = [
            self.legit,
            disabled,
            self.make_device("different-integration", namespace="other"),
            self.make_device("different-model", model="Other Frame"),
            self.make_device("unloaded-cloud", entry_id=self.unloaded.entry_id),
        ]
        registry = SimpleNamespace(
            async_get=lambda hass: self.devices,
            async_entries_for_config_entry=lambda entries, identity: [
                item for item in entries if identity in item.config_entries
            ],
        )
        exceptions = SimpleNamespace(ServiceValidationError=type("ServiceValidationError", (ValueError,), {}))
        self.validation_error = exceptions.ServiceValidationError
        names = {
            "homeassistant.components.http": SimpleNamespace(KEY_HASS_USER="ha_user", HomeAssistantView=object),
            "homeassistant.helpers.http": SimpleNamespace(current_request=SimpleNamespace(get=lambda: self.request)),
            "homeassistant.helpers.device_registry": registry,
            "homeassistant.exceptions": exceptions,
        }
        bindings = patch.dict(sys.modules, names)
        bindings.start()
        self.addCleanup(bindings.stop)
        helpers = sys.modules["homeassistant.helpers"]
        binding = patch.object(helpers, "device_registry", registry, create=True)
        binding.start()
        self.addCleanup(binding.stop)
        context = patch.object(sys.modules["homeassistant.core"], "Context", SimpleNamespace, create=True)
        context.start()
        self.addCleanup(context.stop)
        web = patch.object(sys.modules["aiohttp"], "web", SimpleNamespace(), create=True)
        web.start()
        self.addCleanup(web.stop)
        vol = self.feature.vol
        for k in ("All", "Range"):
            if not hasattr(vol, k):
                stub = patch.object(vol, k, lambda *a, **kw: (a, kw), create=True)
                stub.start()
                self.addCleanup(stub.stop)

        def entries(domain):
            return [self.loaded, self.unloaded] if domain == "switchbot_cloud" else []

        lookup = {e.entry_id: e for e in (self.loaded, self.unloaded)}
        self.service = AsyncMock()
        self.canvas_state = {"asset_origin": "https://configured.example"}
        self.flow.hass = SimpleNamespace(
            auth=SimpleNamespace(_store=SimpleNamespace(_users={self.user.id: self.user})),
            config=SimpleNamespace(language="nl", external_url="https://ha.example/"),
            data={"djconnect": {"music_canvas": SimpleNamespace(
                stopped=False, repository=SimpleNamespace(read=AsyncMock(return_value=self.canvas_state)))}},
            config_entries=SimpleNamespace(async_entries=entries, async_get_entry=lookup.get),
            services=SimpleNamespace(async_call=self.service),
        )

    def make_device(self, name, *, model="AI Art Frame", namespace="switchbot_cloud", entry_id="native-cloud"):
        return SimpleNamespace(id=name, model=model, identifiers={(namespace, "synthetic")},
                               config_entries={entry_id}, name=name, name_by_user=None)

    def data(self, **kwargs):
        return {"device_id": self.legit.id, "width": 800, "height": 480,
                "orientation": "landscape", "replace_oldest": False, **kwargs}

    async def test_options_next_to_samsung_only_eligible_frames(self):
        c = self.feature
        for chooser in (c._options_actions_for_status, c._conversation_agent_options_actions):
            values = chooser(self.flow.hass, {})
            self.assertEqual(values[c.OPTIONS_ACTION_CANVAS_SAMSUNG], "Music Canvas voor Samsung instellen")
            self.assertEqual(values[c.OPTIONS_ACTION_CANVAS_SWITCHBOT], "Music Canvas voor SwitchBot instellen")
        form = await self.flow.async_step_init({"options_action": "music_canvas_switchbot"})
        self.assertEqual(form["step_id"], "music_canvas_switchbot")
        schema = {key.key: (key, value) for key, value in form["data_schema"].schema.items()}
        self.assertEqual(schema["device_id"][1], {self.legit.id: self.legit.name})
        self.assertIs(schema["replace_oldest"][0].default, False)
        self.assertEqual({field: schema[field][0].default for field in ("width", "height", "orientation")},
                         {"width": 1200, "height": 1600, "orientation": "portrait"})
        self.assertNotIn("https_origin", schema)
        self.service.assert_not_awaited()

    async def test_switchbot_prefills_the_selected_frames_stored_values(self):
        second = self.make_device("second-frame")
        self.devices.append(second)
        self.canvas_state["devices"] = {
            "switchbot:" + second.id: {
                "screen": {"width": 1920, "height": 1080, "orientation": "landscape"},
                "switchbot_replace_oldest": True,
            }
        }
        pick = await self.flow.async_step_music_canvas_switchbot()
        self.assertFalse(pick["last_step"])
        self.assertEqual({key.key for key in pick["data_schema"].schema}, {"device_id"})
        form = await self.flow.async_step_music_canvas_switchbot({"device_id": second.id})
        defaults = {key.key: key.default for key in form["data_schema"].schema}
        self.assertEqual(defaults, {"device_id": second.id, "width": 1920, "height": 1080,
                                    "orientation": "landscape", "replace_oldest": True})
        self.service.assert_not_awaited()

    async def test_samsung_prefills_4k_and_keeps_recovery_geometry_free(self):
        device = SimpleNamespace(id="test-tv", name_by_user=None)
        entry = SimpleNamespace(entry_id="tv-entry", unique_id="00000000-0000-4000-8000-000000000001",
                                title="Test Frame", state=self.loaded.state, data={"host": "192.0.2.10"})
        self.flow.hass.config_entries.async_entries = lambda domain: [entry] if domain == "samsungtv" else []
        sys.modules["homeassistant.helpers"].device_registry.async_entries_for_config_entry = (
            lambda registry, entry_id: [device] if entry_id == entry.entry_id else []
        )
        form = await self.flow.async_step_music_canvas_samsung()
        defaults = {key.key: key.default for key in form["data_schema"].schema}
        self.assertEqual(defaults, {"device_id": device.id, "width": 3840, "height": 2160,
                                    "orientation": "landscape"})
        self.service.assert_not_awaited()

        from custom_components.djconnect.music_canvas_adapters import samsung_entry_target

        screen = {"width": 1440, "orientation": "portrait"}
        self.canvas_state["devices"] = {samsung_entry_target(entry)["id"]: {"screen": screen}}
        form = await self.flow.async_step_music_canvas_samsung()
        defaults = {key.key: key.default for key in form["data_schema"].schema}
        self.assertEqual(defaults, {"device_id": device.id, "height": 3840})

        screen["height"] = 1920
        form = await self.flow.async_step_music_canvas_samsung()
        self.assertEqual({key.key for key in form["data_schema"].schema}, {"device_id", "recover_pending_upload"})
        result = await self.flow.async_step_music_canvas_samsung({"device_id": device.id, "recover_pending_upload": True})
        self.assertEqual(result["reason"], "canvas_samsung_setup_complete")
        self.assertEqual(self.service.await_args.args[2], {"device_id": device.id, "recover_pending_upload": True})

        result = await self.flow.async_step_music_canvas_samsung({"device_id": device.id})
        self.assertEqual(result["reason"], "canvas_samsung_setup_complete")
        self.assertEqual(self.service.await_args.args[2], {"device_id": device.id})

    async def test_no_request_non_admin_and_revoked_admin_never_reach_service(self):
        for mode in ("no_request", "non_admin", "no_longer_stored"):
            with self.subTest(mode=mode):
                self.request = None if mode == "no_request" else {"ha_user": self.user}
                self.user.is_admin = mode != "non_admin"
                self.flow.hass.auth._store._users = {} if mode == "no_longer_stored" else {self.user.id: self.user}
                result = await self.flow.async_step_music_canvas_switchbot(self.data())
                self.assertEqual(result["reason"], "canvas_switchbot_admin_required")
        self.service.assert_not_awaited()

    async def test_forged_or_disappeared_target_is_rejected(self):
        result = await self.flow.async_step_music_canvas_switchbot(self.data(device_id="different-model"))
        self.assertEqual(result["errors"], {"base": "canvas_switchbot_setup_failed"})
        self.devices.remove(self.legit)
        result = await self.flow.async_step_music_canvas_switchbot(self.data())
        self.assertEqual(result["reason"], "canvas_switchbot_no_devices")
        self.service.assert_not_awaited()

    async def test_uses_existing_switchbot_service_as_the_actual_admin(self):
        params = self.data()
        result = await self.flow.async_step_music_canvas_switchbot(params)
        self.assertEqual(result["reason"], "canvas_switchbot_setup_complete")
        call = self.service.await_args
        self.assertEqual(call.args, ("djconnect", "music_canvas_switchbot_setup", {**params, "https_origin": ""}))
        self.assertIs(call.kwargs["blocking"], True)
        self.assertEqual(call.kwargs["context"].user_id, self.user.id)
        self.service.side_effect = self.validation_error
        result = await self.flow.async_step_music_canvas_switchbot(params)
        self.assertEqual(result["errors"], {"base": "canvas_switchbot_setup_failed"})

    async def test_first_frame_prefills_and_submits_image_access_with_geometry(self):
        self.canvas_state["asset_origin"] = None
        form = await self.flow.async_step_music_canvas_switchbot()
        schema = {key.key: key for key in form["data_schema"].schema}
        self.assertEqual(schema["https_origin"].default, "https://ha.example")
        self.service.assert_not_awaited()

        params = self.data(https_origin="https://ha.example")
        result = await self.flow.async_step_music_canvas_switchbot(params)
        self.assertEqual(result["reason"], "canvas_switchbot_setup_complete")
        self.service.assert_awaited_once()
        self.assertEqual(self.service.await_args.args, ("djconnect", "music_canvas_switchbot_setup", params))

    async def test_missing_image_access_stays_on_the_setup_form(self):
        error = self.validation_error()
        error.translation_key = "canvas_https_origin_required"
        self.service.side_effect = error
        self.canvas_state["asset_origin"] = None
        self.flow.hass.config.external_url = ""

        result = await self.flow.async_step_music_canvas_switchbot(self.data())
        self.assertEqual(result["step_id"], "music_canvas_switchbot")
        self.assertEqual(result["errors"], {"https_origin": "canvas_https_origin_required"})
        schema = {key.key: key for key in result["data_schema"].schema}
        self.assertEqual(schema["https_origin"].default, "")
