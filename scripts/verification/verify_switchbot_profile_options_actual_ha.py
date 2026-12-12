"""Real native HA options, auth and SQLite; synthetic devices/no external contact."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import verify_music_canvas_http as lab

baseline_qualify = lab.qualify


async def qualify(hass, manager, history, request, client):
    from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
    from homeassistant.components.http import KEY_HASS_USER
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.http import current_request

    from custom_components.djconnect.config_flow import DJConnectOptionsFlow
    from custom_components.djconnect.music_canvas_adapters import switchbot_device_target
    from custom_components.djconnect.music_canvas_http import register_switchbot_setup
    from custom_components.djconnect.music_canvas_runtime import setup

    baseline = await baseline_qualify(hass, manager, history, request, client)
    runtime = await setup(hass)
    runtime.unsubscribe()
    register_switchbot_setup(hass)
    admin = await hass.auth.async_create_user("Synthetic Options admin", group_ids=[GROUP_ID_ADMIN])
    regular = await hass.auth.async_create_user("Synthetic Options user", group_ids=[GROUP_ID_USER])
    cloud = SimpleNamespace(entry_id="options-cloud", domain="switchbot_cloud",
                            state=SimpleNamespace(value="loaded"))
    frame = SimpleNamespace(id="synthetic-options-frame", name="SwitchBot frame", name_by_user=None,
                            disabled_by=None, model="AI Art Frame",
                            identifiers={("switchbot_cloud", "synthetic-options-frame")},
                            config_entries={cloud.entry_id})
    wrong = SimpleNamespace(**{**vars(frame), "id": "synthetic-not-frame", "model": "Other device"})
    disabled = SimpleNamespace(**{**vars(frame), "id": "synthetic-disabled-frame", "disabled_by": "user"})
    registry = SimpleNamespace(async_get={x.id: x for x in (frame, wrong, disabled)}.get)
    origin = "https://ha-options.fixture.invalid"
    hass.config.external_url = origin
    await runtime.repository.mutate(lambda state: state.update(asset_origin=None), lambda: True)
    before_snapshot = await runtime.repository.read()
    initial = {**frame.__dict__}
    entry = SimpleNamespace(data={}, options={})
    flow = DJConnectOptionsFlow(entry)
    flow.hass, flow.handler, flow.flow_id = hass, "djconnect", "native-switchbot-options-synthetic"
    lookup = hass.config_entries.async_get_entry
    entries = hass.config_entries.async_entries
    canvas_action = {"options_action": "music_canvas_switchbot"}
    data = {"device_id": frame.id, "width": 1200, "height": 1600, "orientation": "portrait"}
    no_contact = AsyncMock(side_effect=AssertionError("Unexpected physical contact"))
    no_cleanup = AsyncMock(side_effect=AssertionError("Unexpected cleanup"))
    with (
        patch.object(dr, "async_get", return_value=registry),
        patch.object(dr, "async_entries_for_config_entry", return_value=[frame, wrong, disabled]),
        patch.object(type(hass.config_entries), "async_get_entry",
                     lambda self, key: cloud if key == cloud.entry_id else lookup(key)),
        patch.object(type(hass.config_entries), "async_entries",
                     lambda self, domain=None: [cloud] if domain == cloud.domain else entries(domain)),
        patch.object(runtime, "protocol", no_contact),
        patch.object(runtime, "cleanup_assets", no_cleanup),
    ):
        target = switchbot_device_target(hass, frame)
        await runtime.repository.mutate(lambda s: s["devices"].update({target["id"]: target}), lambda: True)
        start = await runtime.repository.read()
        for user in (None, regular):
            request_token = current_request.set({KEY_HASS_USER: user})
            try:
                no_access = await flow.async_step_init(canvas_action)
                assert no_access["reason"] == "canvas_switchbot_admin_required"
            finally:
                current_request.reset(request_token)
        request_token = current_request.set({KEY_HASS_USER: admin})
        try:
            shown = await flow.async_step_init(canvas_action)
            assert shown["type"] == "form" and shown["step_id"] == "music_canvas_switchbot"
            schema = shown["data_schema"]
            ids = next(value.container for key, value in schema.schema.items() if key.schema == "device_id")
            assert ids == {frame.id: frame.name}
            data = schema(data)
            assert data["replace_oldest"] is False and data["https_origin"] == origin
            invalid = await flow.async_step_music_canvas_switchbot({**data, "https_origin": "http://ha.local"})
            assert invalid["errors"] == {"https_origin": "canvas_https_origin_required"}, invalid
            assert await runtime.repository.read() == start
            foreign = await flow.async_step_music_canvas_switchbot({**data, "device_id": disabled.id})
            assert foreign["errors"]["base"] == "canvas_switchbot_setup_failed"
            async with runtime.effect_lock.for_target(target["id"]):
                busy = await asyncio.wait_for(flow.async_step_music_canvas_switchbot(data), 2)
                assert busy["errors"]["base"] == "canvas_ha_switchbot_setup_busy", busy
            assert await runtime.repository.read() == start
            async with runtime.effect_lock.for_target("samsung:unrelated-active-fixture"):
                result = await asyncio.wait_for(flow.async_step_music_canvas_switchbot(data), 2)
                assert result["reason"] == "canvas_switchbot_setup_complete"
            result = await runtime.repository.read()
            assert result["asset_origin"] == origin
            shown_again = await flow.async_step_init(canvas_action)
            assert not any(key.schema == "https_origin" for key in shown_again["data_schema"].schema)
            saved = result["devices"][target["id"]]
            assert saved["screen"] == {"width": 1200, "height": 1600, "orientation": "portrait",
                                       "provenance": "explicit_setup"}
            assert saved["state"] == "ready" and not saved.get("switchbot_replace_oldest", False)
            assert result["profiles"] == start["profiles"] == before_snapshot["profiles"]
            assert {k: v for k, v in result["devices"].items() if k != target["id"]} == deepcopy(
                before_snapshot["devices"])
            assert vars(frame) == initial
        finally:
            current_request.reset(request_token)
    no_contact.assert_not_awaited()
    no_cleanup.assert_not_awaited()
    return {**baseline, "native_switchbot_profile_options": {
        "owner_or_active_admin_required": True, "active_exact_frame_only": True,
        "deletion_default_disabled": True, "same_target_busy_before_reservation": True,
        "external_https_prefilled_confirmed_and_reused_in_frame_setup": True,
        "unrelated_samsung_does_not_block_metadata_commit": True,
        "active_profile_and_other_devices_preserved": True, "physical_device_calls": 0,
    }}


if __name__ == "__main__":
    lab.qualify = qualify
    asyncio.run(lab.main())
