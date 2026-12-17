"""Profile ZIP crosses HA stores and the real session persistence boundary."""
import asyncio
from datetime import datetime, UTC, timedelta
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from zipfile import ZipFile

from tests.test_http_voice_helpers import install_http_stubs
from tests.test_profile_storage import MemoryStore, ProfilePlatformStorage
from custom_components.djconnect.ask_dj_history import AskDJHistoryManager
from custom_components.djconnect.music_dna import MusicDNAManager
from custom_components.djconnect.profile_archive import decode_archive, encode_archive, export_archive
from custom_components.djconnect.profile_restore import restore_profile
from custom_components.djconnect.domain.storage import STORE_KEY
from custom_components.djconnect.domain.profile.dj_settings import DJSettings, SETTINGS_VERSION
from custom_components.djconnect.persistence.service import PersistenceService
from custom_components.djconnect.persistence.sqlite import SQLitePersistenceProvider


class ProfileArchiveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        install_http_stubs()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = PersistenceService(Path(temp.name) / "profile.sqlite", SQLitePersistenceProvider())
        await db.async_initialize()
        self.addAsyncCleanup(db.async_close)
        self.dna = MusicDNAManager(store=MemoryStore())
        self.chat = AskDJHistoryManager(store=MemoryStore())
        domain = {"persistence_service": db, "memory_manager": self.dna, "ask_dj_history_manager": self.chat}
        self.hass = SimpleNamespace(data={"djconnect": domain}, async_add_executor_job=asyncio.to_thread)
        self.manager = domain[STORE_KEY] = ProfilePlatformStorage(self.hass, store=MemoryStore())
        self.owner = (await self.manager.async_create_profile("DJ")).profile_id
        self.scope = "profile:" + self.owner

    async def test_roundtrip(self):
        now = datetime.now(UTC)
        stamp = now.isoformat()
        memory = await self.dna.async_load()
        memory["memories"][self.scope] = {"enabled": True, "favorite_artists": ["HAEVN"], "device_id": "hidden"}
        memory["memories"]["profile:other"] = {"favorite_artists": ["private"]}
        chat = await self.chat.async_load()
        chat["users"][self.scope] = {"messages": [
            {"id": "m", "text": "🎵", "role": "user", "created_at": stamp, "access_token": "hidden"}]}
        raw = await export_archive(self.hass, self.owner)
        parts = decode_archive(raw)
        self.assertNotIn("hidden", str(parts))
        self.assertNotIn("private", str(parts))
        parts["dj_settings"] = {"contract_version": SETTINGS_VERSION, "values": DJSettings().as_dict()}
        parts["sessions"] = [{"created_at": stamp, "ended_at": stamp, "entries": [
            {"text": "Mind Games", "kind": "dj_moment", "occurred_at": stamp,
             "retained_until": (now + timedelta(days=1)).isoformat()}]}]
        other = await restore_profile(self.manager, decode_archive(encode_archive(parts)), "Copy", True)
        self.assertNotEqual(other, self.owner)
        restored = decode_archive(await export_archive(self.hass, other))
        self.assertEqual(restored["profile"]["display_name"], "Copy")
        self.assertEqual(restored["music_dna"]["favorite_artists"], ["HAEVN"])
        self.assertEqual(restored["chat"][0]["text"], "🎵")
        self.assertEqual(restored["sessions"][0]["entries"][0]["text"], "Mind Games")
        self.assertEqual(restored["dj_settings"]["values"], DJSettings().as_dict())

    async def test_empty_profile_and_invalid_archive(self):
        raw = await export_archive(self.hass, self.owner)
        self.assertEqual(decode_archive(raw)["chat"], [])
        buffer = BytesIO(raw)
        with ZipFile(buffer, "a") as archive:
            archive.writestr("../profile.json", "{}")
        with self.assertRaises(ValueError):
            decode_archive(buffer.getvalue())
        with self.assertRaises(ValueError):
            await restore_profile(self.manager, decode_archive(raw), "DJ", False)

    async def test_failed_publication_rolls_back(self):
        parts = decode_archive(await export_archive(self.hass, self.owner))
        async def fail(_data):
            raise OSError
        self.manager._store.async_save = fail
        with self.assertRaises(OSError):
            await restore_profile(self.manager, parts, "Copy", False)
        self.assertEqual(list(self.manager.household.profiles), [self.owner])
        self.assertFalse(self.dna.data["memories"])
        self.assertFalse(set(self.chat._data["users"]) - {self.scope})

    async def test_admin_and_paired_download_share_format_and_check_authority(self):
        from unittest.mock import AsyncMock, patch
        from custom_components.djconnect import http, api_handlers
        from custom_components.djconnect.session_conversation import SessionConversationError
        import homeassistant.components.http as ha_http

        class Request(dict):
            app = {"hass": self.hass}
            headers = {}
            json = AsyncMock(return_value={"device_id": "test", "client_type": "ios"})

        request = Request(user=SimpleNamespace(is_admin=True))
        context = SimpleNamespace(profile_id=self.owner, privacy_policy=SimpleNamespace(allow_profile_export=True))
        with patch.object(ha_http, "KEY_HASS_USER", "user", create=True):
            admin = await http.DJConnectProfileDownloadView().get(request, self.owner)
            request["user"].is_admin = False
            with patch.object(http.web, "HTTPForbidden", PermissionError, create=True):
                with self.assertRaises(PermissionError):
                    await http.DJConnectProfileDownloadView().get(request, self.owner)
        with patch.object(api_handlers, "_session_profile_context", AsyncMock(return_value=(object(), context, None, None))), \
                patch.object(api_handlers, "_conversation_profile_fence") as fence:
            view = http.DJConnectProfileArchiveView(self.hass)
            self.assertEqual((await view.post(request)).status, 409)
            request.json.return_value["archive_version"] = 1
            paired = await view.post(request)
            self.assertEqual(paired.content_type, "application/zip")
            self.assertIn("no-store", paired.headers["Cache-Control"])
            self.assertEqual(decode_archive(paired.body), decode_archive(admin.body))
            self.assertEqual(fence.call_count, 2)
            fence.side_effect = [None, SessionConversationError("profile_device_mismatch", 403)]
            self.assertEqual((await view.post(request)).status, 403)

    async def test_private_export_and_imported_consent(self):
        from custom_components.djconnect.domain.profile.models import ProfilePrivacyMode
        parts = decode_archive(await export_archive(self.hass, self.owner))
        parts["music_dna"] = {"enabled": True, "favorite_artists": ["HAEVN"]}
        new_owner = await restore_profile(self.manager, parts, "Copy", False)
        new_data = decode_archive(await export_archive(self.hass, new_owner))
        self.assertFalse(new_data["music_dna"]["enabled"])
        await self.manager.async_update_profile(self.owner, privacy_mode=ProfilePrivacyMode.PRIVATE)
        with self.assertRaises(PermissionError):
            await export_archive(self.hass, self.owner)

    async def test_reject_unsafe_data_and_duplicate_fields(self):
        parts = decode_archive(await export_archive(self.hass, self.owner))
        parts["profile"]["preferences"]["device_token"] = "not-allowed"
        with self.assertRaises(ValueError):
            decode_archive(encode_archive(parts))
        raw = await export_archive(self.hass, self.owner)
        buffer = BytesIO()
        with ZipFile(BytesIO(raw)) as source, ZipFile(buffer, "w") as out:
            for name in source.namelist():
                out.writestr(name, b'{"a":1,"a":2}' if name == "profile.json" else source.read(name))
        with self.assertRaisesRegex(ValueError, "duplicate_field"):
            decode_archive(buffer.getvalue())

    async def test_archive_version_policy(self):
        from copy import deepcopy
        from unittest.mock import patch
        from custom_components.djconnect import profile_archive as archive

        parts = decode_archive(await export_archive(self.hass, self.owner))
        parts["music_dna"] = {"enabled": True}
        def encoded(release, **versions):
            manifest = deepcopy(archive.MANIFEST)
            manifest["release_version"] = release
            manifest["section_versions"].update(versions)
            with patch.object(archive, "MANIFEST", manifest):
                return encode_archive(parts)

        major, minor, _ = archive.VERSION.split(".")
        self.assertEqual(decode_archive(encoded(f"{major}.{minor}.999")), parts)
        for release in (f"{major}.{int(minor)+1}.0", f"{int(major)+1}.0.0"):
            raw = encoded(release)
            self.assertTrue(archive.plan_archive(raw).needs_confirmation)
            with self.assertRaises(archive.IncompatibleArchive):
                decode_archive(raw)
        partial = archive.plan_archive(encoded(archive.VERSION, music_dna=2, sessions=4))
        self.assertTrue(partial.needs_confirmation)
        self.assertEqual(partial.skipped, ("music_dna", "sessions"))
        self.assertEqual(partial.parts["music_dna"], {})
        self.assertEqual(partial.parts["profile"], parts["profile"])
        for raw in (encoded(""), encoded("4.1"), encoded(archive.VERSION, profile=True), encoded(archive.VERSION, profile=2)):
            with self.assertRaises(archive.IncompatibleArchive):
                archive.plan_archive(raw)
