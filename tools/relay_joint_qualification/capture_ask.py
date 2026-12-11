"""Generate two independent synthetic frames using the actual Core sender.

Never loads Home Assistant data, provider credentials or a user profile.
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_push import FakeSession, PushTest


async def frame(label, device, message_id):
    fixture = PushTest()
    runtime = fixture._runtime()
    installation = f"joint-offline-ask-core-fixture-{label}"
    runtime.entry.options.update(ha_install_id=installation, api_base_url="https://relay-fixture.invalid")
    runtime.device_status = {"app_state": "background"}
    fixture.push._remember_client_activity(runtime, device, "ios")
    session = FakeSession()
    with patch.object(fixture.central_api, "async_get_clientsession", lambda _: session):
        await fixture.push.async_send_ask_dj_device_event(
            SimpleNamespace(session=session), runtime, user_id=f"joint-offline-owner-{label}",
            device_id=device, client_type="ios", history_revision=None,
            needs_confirmation=False, is_current=lambda: True, client_message_id=message_id,
            private_reply_expires_at=int(time.time()) + 120,
        )
    assert len(session.calls) == 1
    request = session.calls[0]
    assert request["url"] == "https://relay-fixture.invalid/v1/push/event"
    body = request["json"]
    assert set(body) == {"ha_install_id", "ha_user_hash", "event_type", "client_types",
                         "target_device_id", "client_message_id", "private_reply_expires_at"}
    assert body["ha_install_id"] == installation
    assert body["event_type"] == "ask_dj_private_device_response"
    return body


async def capture():
    PushTest.setUpClass()
    return [await frame("a", "djconnect-ios-ABCDEFGHIJKL", "E38AA4F3-F86B-4C33-BDBA-A80578C628D7"),
            await frame("b", "djconnect-ios-ABCDEFGHIJKL", "AC28DE0D-35D2-4A92-A655-358C5D264792")]


if __name__ == "__main__":
    print(json.dumps(asyncio.run(capture()), sort_keys=True))
