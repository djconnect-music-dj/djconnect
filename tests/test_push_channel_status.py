"""Authenticated local readback for the five Apple push channels."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from multidict import CIMultiDict

from tests import test_native_pair_enrollment as enrollment
from custom_components.djconnect.domain.device.models import DevicePairingState
from custom_components.djconnect.domain.storage import STORE_KEY
from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.surface_pair_journal import schedule_pair_registration

_CHANNELS = ["ask_dj", "moments", "widgetkit", "live_activity", "watch_smart_stack"]


class PushChannelStatusTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = enrollment.NativePairEnrollmentTests.asyncSetUp
    asyncTearDown = enrollment.NativePairEnrollmentTests.asyncTearDown
    save_credential = enrollment.NativePairEnrollmentTests.save_credential
    save_install = enrollment.NativePairEnrollmentTests.save_install
    select = enrollment.NativePairEnrollmentTests.select
    upstream = enrollment.NativePairEnrollmentTests.upstream
    issue_token = enrollment.NativePairEnrollmentTests.issue_token
    issue_proof = enrollment.NativePairEnrollmentTests.issue_proof
    publish = enrollment.NativePairEnrollmentTests.publish
    settle = enrollment.NativePairEnrollmentTests.settle
    widget_consent = enrollment.NativePairEnrollmentTests.widget_consent
    live_activity_consent = enrollment.NativePairEnrollmentTests.live_activity_consent

    def _bind(self, devices):
        owner = SimpleNamespace(profile_id="SYNTHETIC-only-owner")
        store = SimpleNamespace(authority_revision=1, household=SimpleNamespace(devices={
            device: SimpleNamespace(client_type=client, pairing_state=DevicePairingState.PAIRED,
                binding_generation="c" * 32, linked_profile_id=owner.profile_id)
            for device, client in devices
        }), resolver=lambda: SimpleNamespace(resolve_bound_device=lambda _: owner))
        self.domain[STORE_KEY] = store
        return store

    async def _get(self, headers=None, *, extra="", body=False):
        view, = (view for view in native_pair_enrollment_views(self.hass)
                 if view.name == "api:djconnect:push:channel-status")
        self.assertEqual(view.url, "/api/djconnect/v1/push/channel-status")
        request = SimpleNamespace(raw_path=view.url + extra, can_read_body=body,
                                  headers=CIMultiDict(self.headers if headers is None else headers))
        response = await view.get(request)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertLess(len(response.body), 4096)
        response_text = response.body.decode("utf-8") if isinstance(response.body, bytes) else response.body
        self.assertNotIn("SYNTHETIC", response_text)
        self.assertNotIn("synthetic-ha", response_text)
        return response.status, json.loads(response_text)

    async def _database_snapshot(self):
        return await self.persistence.async_in_transaction(lambda tx: [
            tuple(tuple(row) for row in tx.fetchall("SELECT * FROM " + table))
            for table in (
                "djconnect_surface_pair_store",
                "djconnect_surface_pairs",
                "djconnect_native_widget_consent",
                "djconnect_native_live_activity_consent",
            )
        ])

    async def test_ios_get_reports_explicit_local_facts_without_provider_or_mutation(self):
        self._bind([(self.runtime.pairing_device_id, "ios")])
        self.assertEqual((await self.live_activity_consent(enabled=False, expected_revision=0))[0], 200)
        storage_before = await self._database_snapshot()
        file_before = self.path.read_bytes()
        registration = self.runtime.surface_pair_registration
        with (
            patch("custom_components.djconnect.native_pair_enrollment.async_ensure_install_token",
                  side_effect=AssertionError("GET must not bootstrap")),
            patch("custom_components.djconnect.push.async_central_post",
                  side_effect=AssertionError("GET must not call relay")),
            patch.object(self.service.transport, "post_first_key",
                         side_effect=AssertionError("GET must not enroll")),
        ):
            status, body = await self._get()
            self.assertEqual(await self._get(), (status, body))
        self.assertEqual(status, 200)
        self.assertEqual(body["contract_version"], 1)
        self.assertEqual([row["channel"] for row in body["channels"]], _CHANNELS)
        self.assertEqual([(row["state"], row["first_missing_evidence"]) for row in body["channels"]], [
            ("unknown", "alert_consent_receipt"), ("unknown", "alert_consent_receipt"),
            ("unknown", "widget_registration"), ("consent_off", "live_activity_consent"),
            ("unsupported", "native_platform"),
        ])
        self.assertIs(registration, self.runtime.surface_pair_registration)
        self.assertEqual(await self._database_snapshot(), storage_before)
        self.assertEqual(self.path.read_bytes(), file_before)
        self.assertFalse(self.calls)
        self.assertFalse(self.publications)

    async def test_lost_owner_session_or_foreign_token_cannot_read(self):
        self.assertEqual((await self._get())[0], 403)
        self._bind([(self.runtime.pairing_device_id, "ios")])
        other = {**self.headers, "Authorization": "Bearer unrelated"}
        self.assertEqual(await self._get(other), (401, {"error": "unauthorized"}))
        self.assertEqual((await self._get(extra="?device=different"))[0], 400)
        self.assertEqual((await self._get(body=True))[0], 400)
        self.assertEqual((await self._get({**self.headers, "Cookie": "unrelated"}))[0], 400)

        tx = self.persistence.async_in_transaction
        async def change_owner_after_read(operation, **kwargs):
            result = await tx(operation, **kwargs)
            self.domain[STORE_KEY].authority_revision += 1
            return result
        with patch.object(self.persistence, "async_in_transaction", side_effect=change_owner_after_read):
            self.assertEqual(await self._get(), (403, {"error": "push_status_unavailable"}))

    async def test_mac_and_watch_own_separate_scope_and_no_inherited_ios_choice(self):
        entries = [self.entry]
        self.hass.config_entries.async_entries = lambda _: entries
        header_sets = []
        devices = [(self.runtime.pairing_device_id, "ios")]
        for client, suffix in (("macos", "ABCDEF123457"), ("watchos", "ABCDEF123458")):
            device = "djconnect-" + client + "-" + suffix
            entry = SimpleNamespace(entry_id=client, disabled_by=None, options={"ha_install_id": "other-ha"},
                state=SimpleNamespace(value="loaded"),
                data={"device_id": device, "client_type": client, "device_token": "SYNTHETIC-" + client})
            runtime = enrollment.fixtures.Runtime()
            runtime.entry = entry
            runtime.device_token = entry.data["device_token"]
            runtime.pairing_device_id = device
            runtime.surface_registration_retirement = enrollment.fixtures.PairingRetirement()
            entries.append(entry)
            self.domain[entry.entry_id] = runtime
            schedule_pair_registration(self.hass, runtime)
            tasks = runtime.surface_pair_registration.tasks
            while tasks:
                await asyncio.gather(*tuple(tasks))
            devices.append((device, client))
            header_sets.append({"Authorization": "Bearer " + runtime.device_token,
                "X-DJConnect-Device-ID": device, "X-DJConnect-Client-Type": client})
        self._bind(devices)
        self.path.write_text(json.dumps({"data": {"entries": [
            {"entry_id": item.entry_id, "domain": "djconnect", "data": item.data, "options": item.options}
            for item in entries
        ]}}))
        mac_headers, watch_headers = header_sets
        status, body = await self._get(mac_headers)
        self.assertEqual(status, 200)
        self.assertEqual([row["state"] for row in body["channels"]],
                         ["unknown", "unknown", "unknown", "unsupported", "unsupported"])
        self.assertEqual(body["channels"][2]["first_missing_evidence"], "widget_consent")
        status, body = await self._get(watch_headers)
        self.assertEqual(status, 200)
        self.assertEqual([row["state"] for row in body["channels"]],
                         ["unsupported", "unsupported", "unsupported", "unsupported", "unknown"])
        self.assertEqual(body["channels"][4]["first_missing_evidence"], "widget_consent")
        watch_id = watch_headers["X-DJConnect-Device-ID"]
        watch = next(item for item in entries if item.data["device_id"] == watch_id)
        binding = self.domain[watch.entry_id].surface_pair_registration.binding
        await self.persistence.async_in_transaction(lambda tx: tx.execute(
            "INSERT INTO djconnect_native_widget_consent(local_binding,operation_id,enabled,revision) "
            "VALUES (?,?,1,1)", (binding, str(uuid.uuid4()))))
        self.assertEqual((await self._get(watch_headers))[1]["channels"][4]["first_missing_evidence"],
                         "watch_widget_grant")
