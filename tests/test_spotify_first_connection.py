"""First Spotify OAuth from a shared, already paired manual Profile."""

import importlib
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_config_flow_helpers import install_homeassistant_stubs
from tests.test_http_voice_helpers import install_http_stubs


class FirstSpotifyConnectionTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        install_http_stubs()
        install_homeassistant_stubs()
        cls.flow_module = importlib.import_module("custom_components.djconnect.config_flow")
        cls.http = importlib.import_module("custom_components.djconnect.http")
        cls.backend = importlib.import_module("custom_components.djconnect.profile_backend")

    async def asyncSetUp(self):
        from custom_components.djconnect.domain.backend import BackendProvider
        from custom_components.djconnect.domain.storage import ProfilePlatformStorage, STORE_KEY

        self.store = ProfilePlatformStorage()
        await self.store.async_upsert_music_backend(
            "later_manual", BackendProvider.FUTURE_PROVIDER, display_name="Later / manual",
        )
        profile = await self.store.async_create_profile("DEFAULT", default_backend_id="later_manual")
        self.profile_id = profile.profile_id
        unrelated = await self.store.async_create_profile("Other", default_backend_id="later_manual")
        self.owner = await self.add_entry("ios", "AAAAAAAAAAAA", profile.profile_id)
        self.peer = await self.add_entry("raspberry_pi", "BBBBBBBBBBBB", profile.profile_id)
        self.other = await self.add_entry("macos", "CCCCCCCCCCCC", unrelated.profile_id)
        entries = [self.owner, self.peer, self.other]
        self.hass = SimpleNamespace(
            data={"djconnect": {STORE_KEY: self.store}},
            config=SimpleNamespace(language="en"),
            config_entries=SimpleNamespace(
                async_entries=lambda domain: entries,
                async_get_entry=lambda key: next((entry for entry in entries if entry.entry_id == key), None),
                async_update_entry=self.update_entry,
                options=SimpleNamespace(async_configure=AsyncMock()),
            ),
        )
        self.flow = self.flow_module.DJConnectOptionsFlow(self.owner)
        self.flow.hass = self.hass
        self.flow.flow_id = "first-spotify"

    async def add_entry(self, client_type, suffix, profile_id):
        device_id = f"djconnect-{client_type.replace('_', '-')}-{suffix}"
        await self.store.async_upsert_device(device_id, client_type, linked_profile_id=profile_id)
        return SimpleNamespace(
            entry_id=suffix, disabled_by=None, state="loaded",
            data={"device_id": device_id, "client_type": client_type, "device_token": suffix,
                  "music_backend": "later_manual", "ha_external_url": "https://ha.example"},
            options={"dj_announcement_speaker_entity_id": "media_player.keep"},
        )

    @staticmethod
    def update_entry(entry, *, data, options):
        entry.data, entry.options = data, options

    async def start(self):
        form = await self.flow.async_step_music_backend({"music_backend": "spotify_direct"})
        self.assertEqual(form["step_id"], "spotify_first_connection")
        self.assertEqual(form["description_placeholders"]["profile"], "DEFAULT")
        external = await self.flow.async_step_spotify_first_connection({
            "spotify_client_id": "a" * 32,
            "ha_external_url": "https://ha.example",
        })
        self.assertEqual(external["step_id"], "spotify_first_authorize")
        self.assertIn("code_challenge_method=S256", external["url"])
        self.assertEqual(self.owner.data["music_backend"], "later_manual")
        self.assertEqual(self.peer.data["music_backend"], "later_manual")
        return self.flow._oauth["state"]

    async def callback(self, state, exchange):
        request = SimpleNamespace(app={"hass": self.hass}, query={"state": state, "code": "oauth-code"})
        with patch.object(self.http, "exchange_code_for_refresh_token", exchange):
            return await self.http.DJConnectSpotifyCallbackView(None).get(request)

    async def test_authorizes_existing_profile_once_and_shares_reference_only(self):
        devices = self.store.household.devices
        state = await self.start()
        self.peer.data = {**self.peer.data, "last_device_status": {"paired": True}}
        exchange = AsyncMock(return_value={"refresh_token": "fixture-grant"})
        response = await self.callback(state, exchange)
        self.assertEqual(response.status, 200)
        self.assertNotIn("fixture-grant", response.text)
        self.assertEqual(self.backend.profile_backend_entry_id(self.hass, self.profile_id), self.owner.entry_id)
        self.assertEqual(self.owner.data["spotify_refresh_token"], "fixture-grant")
        self.assertEqual(self.peer.data["profile_backend_entry_id"], self.owner.entry_id)
        self.assertNotIn("spotify_refresh_token", self.peer.data)
        self.assertNotIn("spotify_client_id", self.peer.data)
        self.assertEqual(self.peer.data["last_device_status"], {"paired": True})
        self.assertEqual(self.peer.data["device_token"], self.peer.entry_id)
        self.assertEqual(self.peer.options["dj_announcement_speaker_entity_id"], "media_player.keep")
        self.assertEqual(self.store.household.devices, devices)
        self.assertEqual(self.other.data["music_backend"], "later_manual")
        self.assertNotIn("fixture-grant", repr(self.store.household))
        denied = await self.callback(state, exchange)
        self.assertEqual(denied.status, 400)
        exchange.assert_awaited_once()

    async def test_peer_change_during_exchange_does_not_commit(self):
        state = await self.start()

        async def exchange(*args, **kwargs):
            self.peer.disabled_by = "user"
            return {"refresh_token": "fixture-grant"}

        with self.assertLogs("custom_components.djconnect.http", "ERROR"):
            response = await self.callback(state, exchange)
        self.assertNotEqual(response.status, 200)
        self.assertEqual(self.owner.data["music_backend"], "later_manual")
        self.assertEqual(self.peer.data["music_backend"], "later_manual")
        self.assertFalse(self.store.household.music_accounts)
