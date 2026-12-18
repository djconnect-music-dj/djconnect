"""Real SQLite local-pair settlement, cancellation and monotonic retirement."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

from tests.test_http_voice_helpers import install_http_stubs
install_http_stubs()

from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS  # noqa: E402
from custom_components.djconnect.persistence import PersistenceError, PersistenceService  # noqa: E402
from custom_components.djconnect.persistence.sqlite import SQLitePersistenceProvider  # noqa: E402
from custom_components.djconnect.surface_pair_journal import (  # noqa: E402
    PairJournal, async_restore_pair_registration, persist_pair_cache, schedule_pair_registration,
)
from custom_components.djconnect.surface_registration import PairingRetirement, retire_runtime  # noqa: E402


class PairJournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "pairs.sqlite3"
        self.provider = SQLitePersistenceProvider()
        self.service = PersistenceService(self.path, self.provider)
        await self.service.async_initialize()
        self.journal = PairJournal(self.service)
        self.generation = str(uuid.uuid4())

    async def asyncTearDown(self):
        await self.service.async_close()
        self.directory.cleanup()

    async def record(self, binding="a", generation=None, current=lambda: True):
        return await self.journal.record(binding, "entry", generation or self.generation, current)

    async def rows(self):
        return await self.service.async_in_transaction(lambda tx: tx.fetchall(
            "SELECT binding,auth_generation,state FROM djconnect_surface_pairs ORDER BY binding"))

    async def test_real_commit_reopen_duplicate_keeps_original_identity_and_generation(self):
        ack = await self.record()
        duplicate = await self.record(generation=str(uuid.uuid4()))
        self.assertEqual(ack, duplicate)
        await self.service.async_close()
        self.service = PersistenceService(self.path, SQLitePersistenceProvider())
        await self.service.async_initialize()
        self.journal = PairJournal(self.service)
        self.assertEqual(await self.record(generation=str(uuid.uuid4())), ack)
        self.assertEqual(len(await self.rows()), 1)
        # This is private storage data only, no lease/authority/SDK capability.
        self.assertEqual(set(ack.__dataclass_fields__), {"instance_id", "auth_generation"})

    async def test_full_sync_applies_during_operation_then_normal_restored(self):
        policy = await self.service.async_in_transaction(
            lambda tx: tx.fetchone("PRAGMA synchronous")[0], require_full_sync=True)
        self.assertEqual(policy, 2)
        self.assertEqual(await self.service.async_in_transaction(
            lambda tx: tx.fetchone("PRAGMA synchronous")[0]), 1)
        with self.assertRaises(ValueError):
            await self.service.async_in_transaction(lambda tx: (_ for _ in ()).throw(ValueError()),
                                                    require_full_sync=True)
        self.assertEqual(await self.service.async_in_transaction(
            lambda tx: tx.fetchone("PRAGMA synchronous")[0]), 1)

    async def test_non_WAL_mode_is_rejected_without_repair_or_record(self):
        def switch_to_delete():
            cursor = self.provider._connection.execute("PRAGMA journal_mode=DELETE")
            try:
                return cursor.fetchone()[0]
            finally:
                cursor.close()

        self.assertEqual(await asyncio.to_thread(switch_to_delete), "delete")
        with self.assertRaises(PersistenceError):
            await self.record()
        self.assertEqual(await self.rows(), [])
        self.assertEqual(await self.service.async_in_transaction(
            lambda tx: tx.fetchone("PRAGMA journal_mode")[0]), "delete")

    async def test_silently_ignored_policy_restore_poisons_later_writes(self):
        connection = self.provider._connection
        class IgnoreRestore:
            def execute(self, sql, *args):
                if sql == "PRAGMA synchronous=1":
                    return connection.execute("SELECT 1")
                return connection.execute(sql, *args)
            def __getattr__(self, key):
                return getattr(connection, key)
        self.provider._connection = IgnoreRestore()
        with self.assertRaises(PersistenceError):
            await self.record()
        self.assertTrue(self.provider._write_poisoned)
        with self.assertRaises(PersistenceError):
            await self.service.async_in_transaction(lambda tx: tx.execute("SELECT 1"))
        # A commit may have happened, but it was never an acknowledged result.
        self.assertEqual(connection.execute("SELECT state FROM djconnect_surface_pairs").fetchall(),
                         [("recorded",)])

    async def test_late_authorization_failure_rolls_back_full_commit(self):
        checks = []
        def current():
            checks.append(1)
            return len(checks) == 1
        with self.assertRaises(PermissionError):
            await self.record(current=current)
        self.assertEqual(await self.rows(), [])

    async def test_token_rotation_and_ABA_cannot_resurrect_old_binding(self):
        await self.record("a")
        await self.record("b", str(uuid.uuid4()))
        with self.assertRaises(PersistenceError):
            await self.record("a", str(uuid.uuid4()))
        self.assertEqual([row[2] for row in await self.rows()], ["retired", "recorded"])

    async def test_early_retirement_tombstone_blocks_late_record(self):
        await self.journal.retire("a", "entry", self.generation)
        with self.assertRaises(PersistenceError):
            await self.record()
        # A distinct actual auth binding can still be recorded.
        await self.record("b", str(uuid.uuid4()))
        self.assertEqual([row[2] for row in await self.rows()], ["retired", "recorded"])

    async def test_missing_store_identity_is_not_repaired_from_pair_records(self):
        await self.record()
        await self.service.async_in_transaction(lambda tx: tx.execute(
            "DELETE FROM djconnect_surface_pair_store"))
        with self.assertRaises(PersistenceError):
            await self.record("b")
        self.assertEqual(len(await self.rows()), 1)

    def configure_runtime(self):
        self.entry = SimpleNamespace(entry_id="entry", disabled_by=None,
            state=SimpleNamespace(value="loaded"), options={}, data={
                "device_id": "djconnect-ios-ABCDEF123456", "client_type": "ios",
                "device_token": "SYNTHETIC-PAIR-ONLY", "ha_install_id": "synthetic-ha"})
        self.runtime = SimpleNamespace(entry=self.entry,
            device_token=self.entry.data["device_token"],
            pairing_device_id=self.entry.data["device_id"],
            surface_registration_retirement=PairingRetirement())
        self.hass = SimpleNamespace(is_stopping=False,
            data={"djconnect": {"entry": self.runtime}},
            async_create_task=asyncio.create_task,
            config_entries=SimpleNamespace(async_entries=lambda _: [self.entry]))
        # Use platform's actual singleton key, not a competing provider.
        from custom_components.djconnect.persistence import PERSISTENCE_SERVICE_KEY
        self.hass.data["djconnect"][PERSISTENCE_SERVICE_KEY] = self.service

    async def settle(self, record):
        while record.tasks:
            await asyncio.gather(*tuple(record.tasks))

    async def test_real_pair_schedules_once_and_retirement_is_synchronous(self):
        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        record = self.runtime.surface_pair_registration
        await self.settle(record)
        self.assertEqual(record.phase, "recorded")
        first = record.acknowledgement
        schedule_pair_registration(self.hass, self.runtime)
        self.assertIs(self.runtime.surface_pair_registration, record)
        self.assertFalse(record.tasks)
        retire_runtime(self.runtime)
        self.assertTrue(record.retired)
        self.assertIsNone(record.acknowledgement)
        await self.settle(record)
        self.assertEqual((await self.rows())[0][2], "retired")
        schedule_pair_registration(self.hass, self.runtime)
        self.assertIs(self.runtime.surface_pair_registration, record)
        self.assertNotEqual(first, record.acknowledgement)

    async def test_setup_restores_only_the_original_durable_acknowledgement(self):
        self.configure_runtime()
        await async_restore_pair_registration(self.hass, self.runtime)
        self.assertIsNone(getattr(self.runtime, "surface_pair_registration", None))
        self.assertEqual(await self.rows(), [])

        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        original_rows = await self.rows()
        self.configure_runtime()
        self.entry.state.value = "setup_in_progress"
        await async_restore_pair_registration(self.hass, self.runtime)
        restored = self.runtime.surface_pair_registration
        self.assertEqual(restored.acknowledgement, original.acknowledgement)
        self.assertEqual(restored.generation, original.acknowledgement.auth_generation)
        self.assertFalse(restored.current())
        self.entry.state.value = "loaded"
        self.assertTrue(restored.current())
        self.assertEqual(await self.rows(), original_rows)

    async def test_setup_retries_only_an_unchanged_pair_after_a_status_cache_write(self):
        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        persisted = await self.rows()
        read_recorded = PairJournal.read_recorded

        for change, expected_reads in (
            ("cache_once", 2),
            ("cache_repeatedly", 2),
            ("pairing_token", 1),
            ("install_options", 1),
            ("owner_removed", 1),
            ("pairing_fence", 1),
        ):
            with self.subTest(change=change):
                self.configure_runtime()
                self.entry.state.value = "setup_in_progress"
                reads = 0

                async def read_then_update(journal, binding, entry_id):
                    nonlocal reads
                    proof = await read_recorded(journal, binding, entry_id)
                    reads += 1
                    if reads == 1 or change == "cache_repeatedly":
                        persist_pair_cache(
                            self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                            field=CONF_LAST_DEVICE_STATUS, value={"revision": reads},
                        )
                        if change == "pairing_token":
                            self.entry.data = {**self.entry.data, "device_token": "ROTATED"}
                            self.runtime.device_token = "ROTATED"
                        elif change == "install_options":
                            self.entry.options = {**self.entry.options, "djconnect_install_token": "ROTATED"}
                        elif change == "owner_removed":
                            del self.hass.data["djconnect"][self.entry.entry_id]
                        elif change == "pairing_fence":
                            self.runtime.surface_registration_retirement.retire()
                    return proof

                with patch.object(PairJournal, "read_recorded", read_then_update):
                    await async_restore_pair_registration(self.hass, self.runtime)
                self.assertEqual(reads, expected_reads)
                self.entry.state.value = "loaded"
                restored = getattr(self.runtime, "surface_pair_registration", None)
                if change == "cache_once":
                    self.assertEqual(restored.acknowledgement, original.acknowledgement)
                    self.assertFalse(restored.widget_only)
                    self.assertTrue(restored.current())
                else:
                    self.assertIsNone(restored)
                self.assertEqual(await self.rows(), persisted)

    async def test_install_credential_reload_restores_the_original_widget_consent(self):
        from custom_components.djconnect.central_api import _persist_install_settings
        from custom_components.djconnect.direct_rich_pair import capture_pair
        from custom_components.djconnect.http import _persist_runtime_device_status
        from custom_components.djconnect.native_widget_consent import read_widget_consent, write_widget_consent

        self.configure_runtime()
        def update_entry(entry, **changes):
            for field, value in changes.items():
                setattr(entry, field, value)

        self.hass.config_entries.async_update_entry = update_entry
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        original_acknowledgement = original.acknowledgement
        original_rows = await self.rows()
        device = self.runtime.pairing_device_id
        headers = {"Authorization": "Bearer " + self.runtime.device_token,
                   "X-DJConnect-Device-ID": device, "X-DJConnect-Client-Type": "ios"}
        capture = capture_pair(self.hass, headers, device_id=device, client_type="ios")
        consent = await write_widget_consent(
            capture, enabled=True, operation_id=str(uuid.uuid4()), expected_revision=0)

        _persist_install_settings(self.hass, self.runtime, install_id="synthetic-ha", token="djci_" + "A" * 43)
        self.runtime.device_status = {"playback_state": "playing"}
        _persist_runtime_device_status(self.hass, self.runtime)
        retire_runtime(self.runtime, credential_reload=True)
        self.assertFalse(capture.current())
        await self.settle(original)
        self.assertEqual(await self.rows(), original_rows)

        options = self.entry.options
        self.configure_runtime()
        self.entry.options = options
        await async_restore_pair_registration(self.hass, self.runtime)
        current = capture_pair(self.hass, headers, device_id=device, client_type="ios")
        self.assertEqual(current.acknowledgement, original_acknowledgement)
        self.assertEqual(await read_widget_consent(current), consent)

    async def test_credential_reload_with_unrelated_data_changed_retires_the_pair(self):
        from custom_components.djconnect.const import CONF_DJCONNECT_INSTALL_TOKEN

        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        self.entry.options = {CONF_DJCONNECT_INSTALL_TOKEN: "djci_" + "A" * 43}
        self.entry.data = {**self.entry.data, "profile_id": "changed"}
        retire_runtime(self.runtime, credential_reload=True)
        await self.settle(original)
        self.assertEqual((await self.rows())[0][2], "retired")

    async def test_credential_reload_with_the_api_origin_changed_retires_the_pair(self):
        from custom_components.djconnect.const import CONF_API_BASE_URL, CONF_DJCONNECT_INSTALL_TOKEN

        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        self.entry.options = {
            CONF_API_BASE_URL: "https://other.example",
            CONF_DJCONNECT_INSTALL_TOKEN: "djci_" + "A" * 43,
        }
        retire_runtime(self.runtime, credential_reload=True)
        await self.settle(original)
        self.assertEqual((await self.rows())[0][2], "retired")

    async def test_cache_writers_keep_consent_and_fence_original_captures(self):
        from custom_components.djconnect.direct_rich_pair import capture_pair
        from custom_components.djconnect.http import _persist_paired_device
        from custom_components.djconnect.http import _persist_runtime_device_status as persist_http_status
        from custom_components.djconnect.native_widget_consent import read_widget_consent, write_widget_consent
        from custom_components.djconnect.push import _persist_push_status
        from custom_components.djconnect.spotify_backend import _persist_runtime_device_status as persist_spotify_status

        self.configure_runtime()
        self.hass.config_entries.async_update_entry = lambda entry, *, data: setattr(entry, "data", data)
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        previous_rows = await self.rows()
        device = self.runtime.pairing_device_id
        headers = {"Authorization": "Bearer " + self.runtime.device_token,
                   "X-DJConnect-Device-ID": device, "X-DJConnect-Client-Type": "ios"}
        current = capture_pair(self.hass, headers, device_id=device, client_type="ios")
        consent = await write_widget_consent(
            current, enabled=True, operation_id=str(uuid.uuid4()), expected_revision=0)

        def persist_status_poll(hass, runtime):
            _persist_paired_device(hass, runtime, device, None, runtime.device_token, "ios")

        self.runtime.push_status = {device + "|ios": {"push_registered": True}}
        for write_status, status in (
            (_persist_push_status, {}),
            (persist_spotify_status, {"available_outputs": [{"name": "Synthetic speaker"}]}),
            (persist_http_status, {"playback_state": "paused"}),
            (persist_status_poll, {"playback_state": "playing"}),
        ):
            with self.subTest(writer=f"{write_status.__module__}.{write_status.__name__}"):
                self.runtime.device_status = status
                write_status(self.hass, self.runtime)
                self.assertFalse(current.current())
                current = capture_pair(self.hass, headers, device_id=device, client_type="ios")
                self.assertEqual(current.registration.binding, original.binding)
                self.assertIs(current.acknowledgement, original.acknowledgement)
                self.assertEqual(await read_widget_consent(current), consent)

        self.assertEqual(await self.rows(), previous_rows)

    async def test_paired_device_writer_retires_the_original_token(self):
        from custom_components.djconnect.http import _persist_paired_device

        self.configure_runtime()
        self.hass.config_entries.async_update_entry = lambda entry, *, data: setattr(entry, "data", data)
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)

        _persist_paired_device(self.hass, self.runtime, self.runtime.pairing_device_id,
                               None, "SYNTHETIC-REPLACEMENT", "ios")

        self.assertIs(self.runtime.surface_pair_registration, original)
        self.assertTrue(original.retired)
        self.assertFalse(original.current())
        await self.settle(original)
        self.assertEqual((await self.rows())[0][2], "retired")

    async def test_owned_cache_update_cannot_carry_a_surprise_authority_change(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)

        def update(entry, *, data):
            data["profile_id"] = "changed"
            entry.data = data

        persist_pair_cache(self.runtime, update, field=CONF_LAST_DEVICE_STATUS, value={})
        self.assertIs(self.runtime.surface_pair_registration, original)
        self.assertFalse(original.current())

    async def test_owned_cache_update_preserves_capture_when_no_config_change_occurs(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        self.configure_runtime()
        self.entry.data[CONF_LAST_DEVICE_STATUS] = {}
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)

        def update(entry, *, data):
            self.assertEqual(entry.data, data)

        persist_pair_cache(self.runtime, update, field=CONF_LAST_DEVICE_STATUS, value={})
        self.assertIs(self.runtime.surface_pair_registration, original)
        self.assertTrue(original.current())

    async def test_push_status_write_cannot_restore_an_already_stale_pair(self):
        from custom_components.djconnect.push import _persist_push_status

        self.configure_runtime()
        self.hass.config_entries.async_update_entry = lambda entry, *, data: setattr(entry, "data", data)
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        self.entry.data = {**self.entry.data, "profile_id": "changed"}
        self.runtime.push_status = {"fixture": {"push_registered": True}}
        _persist_push_status(self.hass, self.runtime)
        self.assertIs(self.runtime.surface_pair_registration, original)
        self.assertFalse(original.current())

    async def test_setup_does_not_restore_a_retired_pair(self):
        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        original = self.runtime.surface_pair_registration
        await self.settle(original)
        retire_runtime(self.runtime)
        await self.settle(original)
        self.configure_runtime()
        await async_restore_pair_registration(self.hass, self.runtime)
        self.assertIsNone(getattr(self.runtime, "surface_pair_registration", None))
        self.assertEqual((await self.rows())[0][2], "retired")

    async def test_cancel_during_thread_stage_has_no_late_ack(self):
        self.configure_runtime()
        entered, release = threading.Event(), threading.Event()
        original = self.provider._async_guarded_transaction
        async def held(operation, authorize):
            def stage(tx):
                result = operation(tx)
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release timeout")
                return result
            return await original(stage, authorize)
        self.provider._async_guarded_transaction = held
        schedule_pair_registration(self.hass, self.runtime)
        record = self.runtime.surface_pair_registration
        await asyncio.to_thread(entered.wait, 5)
        self.assertTrue(entered.is_set())
        task = next(iter(record.tasks))
        task.cancel()
        release.set()
        await self.settle(record)
        self.assertIsNone(record.acknowledgement)
        self.assertNotEqual(record.phase, "recorded")
        self.assertEqual(await self.rows(), [])

    async def test_postcommit_retirement_suppresses_late_storage_ack(self):
        self.configure_runtime()
        original = self.provider._async_guarded_transaction
        async def retired_after_commit(operation, authorize):
            result = await original(operation, authorize)
            retire_runtime(self.runtime)
            return result
        self.provider._async_guarded_transaction = retired_after_commit
        schedule_pair_registration(self.hass, self.runtime)
        record = self.runtime.surface_pair_registration
        await self.settle(record)
        self.assertTrue(record.retired)
        self.assertIsNone(record.acknowledgement)
        self.assertEqual((await self.rows())[0][2], "retired")

    async def test_replaced_entry_mapping_before_first_await_never_records(self):
        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        record = self.runtime.surface_pair_registration
        self.entry.data = dict(self.entry.data)
        await self.settle(record)
        self.assertIsNone(record.acknowledgement)
        self.assertEqual(await self.rows(), [])

    async def test_old_retired_observer_stays_retired_after_local_data_ack(self):
        self.configure_runtime()
        self.runtime.surface_registration_retirement.retire()
        schedule_pair_registration(self.hass, self.runtime)
        record = self.runtime.surface_pair_registration
        await self.settle(record)
        self.assertEqual(record.phase, "recorded")
        self.assertTrue(self.runtime.surface_registration_retirement.retired)
        self.assertFalse(hasattr(record, "authority"))

    async def test_retire_during_thread_stage_cannot_publish_or_restore(self):
        self.configure_runtime()
        schedule_pair_registration(self.hass, self.runtime)
        record = self.runtime.surface_pair_registration
        retire_runtime(self.runtime)
        await self.settle(record)
        self.assertIsNone(record.acknowledgement)
        self.assertEqual((await self.rows())[0][2], "retired")
