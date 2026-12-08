"""Verify explicit For-you opening and choice retirement with real HA and offline providers."""
import asyncio
import os
from uuid import uuid7

from verify_session_conversation_history_http import main
from verify_session_for_you_http import qualify as qualify_for_you


async def manual_cases(hass, manager, history, request, provider):
    from custom_components.djconnect.domain.profile.dj_settings import DJSettings
    from custom_components.djconnect.persistence import persistence_service
    from custom_components.djconnect.persistence.dj_settings import ProfileDJSettingsRepository

    profile = "profile-a"
    previous = manager.current_active(profile)
    if previous:
        await manager.async_end(owner_profile_id=profile, session_id=previous.session_id)
    manager._settings_repository = ProfileDJSettingsRepository(persistence_service(hass))
    settings_path = "/api/djconnect/v1/profile/settings"
    settings, status = await request("GET", settings_path, {"contract_version": 3})
    assert status == 200
    defaults, status = await request("PATCH", settings_path, {
        "contract_version": 3, "binding": settings["binding"], "operation_id": str(uuid7()),
        "patch": DJSettings().as_dict(), "expected_defaults_revision": settings["snapshot"]["defaults_revision"],
        "expected_session": None,
    })
    assert status == 200, defaults
    provider.update(active=True, playing=False, track=None, reads=[], effects=[], tracks={})
    started, status = await request("POST", "/api/djconnect/v1/session/start",
        {"mood": "groove", "language": "nl", "for_you_manual": True})
    assert status == 201 and not started["for_you"]["options"]
    session_id = started["session"]["session_id"]
    settings, status = await request("GET", settings_path, {"contract_version": 3})
    assert status == 200
    current = settings["snapshot"]["session"]
    changed, status = await request("PATCH", settings_path, {
        "contract_version": 3, "binding": settings["binding"], "operation_id": str(uuid7()),
        "patch": {"mood": "energy"}, "expected_defaults_revision": settings["snapshot"]["defaults_revision"],
        "expected_session": {key: current[key] for key in ("session_id", "generation", "revision")},
    })
    assert status == 200, changed
    assert manager.current_active(profile).broadcast.first_play_preparation is None
    open_payload = {"for_you_action": "open", "conversation_context": {"session_id": session_id}}
    path = "/api/djconnect/v1/ask_dj/message"
    opened, status = await request("POST", path, {**open_payload,
        "conversation_context": {"session_id": "old-session"}})
    assert status == 409 and opened["error"] == "session_context_changed"
    assert "/search" not in provider["reads"] and not provider["effects"]
    opened, status = await request("POST", path, open_payload)
    assert status == 200 and opened["for_you"]["actions_available"]
    assert len(opened["for_you"]["options"]) == provider["reads"].count("/search") == 3
    assert {option["visual_recipe"]["mood"] for option in opened["for_you"]["options"]} == {"energy"}
    assert "assistant_message" not in opened and not provider["effects"]
    original = opened["for_you"]
    for _ in range(2):
        active, status = await request("GET", "/api/djconnect/v1/session/active")
        assert status == 200 and active["for_you"]["offer_id"] == original["offer_id"]
    assert provider["reads"].count("/search") == 3
    reopened, status = await request("POST", path, open_payload)
    fresh = reopened["for_you"]
    assert status == 200 and fresh["offer_id"] != original["offer_id"]
    assert provider["reads"].count("/search") == 6 and not provider["effects"]
    original_item = original["result_set"]["items"][0]
    stale, status = await request("POST", path, {
        "client_message_id": "retired-manual-offer", "text": original_item["title"], "audio_response": "never",
        "conversation_context": original["conversation_context"],
        "choice_action": {"operation": "select", "result_set_id": original["offer_id"],
                          "action_id": original_item["action_id"]},
    })
    assert status == 409 and not provider["effects"], stale
    fresh_item = fresh["result_set"]["items"][0]
    played, status = await request("POST", path, {
        "client_message_id": "manual-offer-selection", "text": fresh_item["title"], "audio_response": "never",
        "conversation_context": fresh["conversation_context"],
        "choice_action": {"operation": "select", "result_set_id": fresh["offer_id"], "action_id": fresh_item["action_id"]},
    })
    assert status == 200 and played["action_outcome"]["readback_confirmed"]
    assert len(provider["effects"]) == 1
    reopened, status = await request("POST", path, open_payload)
    assert status == 200 and reopened["for_you"]["actions_available"]
    assert reopened["for_you"]["offer_id"] != fresh["offer_id"] and len(provider["effects"]) == 1
    return {
        "manual_start_does_not_prepare_and_wrong_session_cannot_open": "PASS",
        "confirmed_mood_change_waits_for_explicit_open_in_manual_session": "PASS",
        "explicit_open_prepares_without_conversation_or_playback": "PASS",
        "reopening_gets_fresh_choices_and_retires_old_action_ids": "PASS",
        "reopening_after_confirmation_can_prepare_again_without_playback": "PASS",
    }


async def qualify(hass, manager, history, request, client, *, pi_actions_request=None):
    return await qualify_for_you(hass, manager, history, request, client, after=manual_cases,
                                 pi_actions_request=pi_actions_request)


if __name__ == "__main__":
    if os.environ.get("DJC_FOR_YOU_MANUAL_WSS") == "1":
        from verify_pi_session_for_you_wss import main as main_wss
        asyncio.run(main_wss(qualify))
    else:
        asyncio.run(main(qualification_extension=qualify, extension_only=True))
