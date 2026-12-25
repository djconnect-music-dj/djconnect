"""Exercise the registered views against a real local pair journal and fake API."""
import asyncio
import base64
import hashlib
import json
import sys
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from tests import test_direct_rich_pair as fixtures
from custom_components.djconnect.native_pair_enrollment import KEY, NativePairEnrollment
from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.surface_push_contract import SurfacePushError
from custom_components.djconnect.native_pair_retirement import NativePairRetirementJournal


class Body:
    def __init__(self, raw):
        self.raw = raw

    async def iter_chunked(self, size):
        for offset in range(0, len(self.raw), size):
            yield self.raw[offset:offset + size]


class NativePairEnrollmentTests(unittest.IsolatedAsyncioTestCase):
    settle = fixtures.DirectRichPairTests.settle
    asyncTearDown = fixtures.DirectRichPairTests.asyncTearDown

    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        directory = Path(self.temp.name)
        self.persistence = fixtures.PersistenceService(
            directory / "pair.sqlite", fixtures.SQLitePersistenceProvider())
        await self.persistence.async_initialize()
        self.entry = SimpleNamespace(entry_id="synthetic-entry", disabled_by=None,
            state=SimpleNamespace(value="loaded"),
            data={"device_id": "djconnect-ios-ABCDEF123456", "client_type": "ios",
                  "device_token": "SYNTHETIC-ONLY-PAIR"},
            options={"ha_install_id": "synthetic-ha"})
        self.runtime = fixtures.Runtime()
        self.runtime.entry = self.entry
        self.runtime.device_token = self.entry.data["device_token"]
        self.runtime.pairing_device_id = self.entry.data["device_id"]
        self.runtime.surface_registration_retirement = fixtures.PairingRetirement()
        self.domain = {self.entry.entry_id: self.runtime, fixtures.PERSISTENCE_SERVICE_KEY: self.persistence}
        self.path = directory / "core.config_entries"
        self.hass = SimpleNamespace(is_stopping=False, data={"djconnect": self.domain},
            config_entries=SimpleNamespace(async_entries=lambda _: [self.entry]),
            async_create_task=asyncio.create_task, config=SimpleNamespace(path=lambda *_: self.path),
            async_add_executor_job=lambda fn, *args: asyncio.to_thread(fn, *args))
        self.headers = fixtures.Headers({"Authorization": "Bearer " + self.runtime.device_token,
            "X-DJConnect-Device-ID": self.runtime.pairing_device_id, "X-DJConnect-Client-Type": "ios"})
        self.save_credential()
        fixtures.schedule_pair_registration(self.hass, self.runtime)
        self.registration = self.runtime.surface_pair_registration
        await self.settle()
        self.calls = []
        self.consent = True
        self.challenge_reply = None
        self.lose_receipt = False
        self.corrupt_status = False
        self.saved_receipt = None
        transport = SimpleNamespace(origin="https://ha-dev.example.com", post_first_key=self.upstream,
                                    post_install_token=self.issue_token, post_bootstrap_proof=self.issue_proof)
        self.publications = []
        self.publisher = SimpleNamespace(origin="https://publisher.example.com", publish=self.publish)
        self.service = NativePairEnrollment(self.hass, transport, SimpleNamespace(capture=self.select),
                                            publisher=self.publisher)
        self.install_path = directory / "native-install"
        self.install_key = "synthetic-install-store"
        self.acknowledge_save = True
        store = SimpleNamespace(path=self.install_path, key=self.install_key, async_save=self.save_install)
        override = patch("custom_components.djconnect.native_pair_enrollment._install_store", return_value=store)
        override.start()
        self.addCleanup(override.stop)
        pair = fixtures.pair.capture_pair(self.hass, self.headers,
            device_id=self.runtime.pairing_device_id, client_type="ios")
        await self.save_install({**self.service.install_binding(pair), "install_token": "djci_synthetic",
                                 "credential_id": "credential"})
        self.domain[KEY] = self.service
        self.views = {getattr(view, "operation", view.name.rsplit(":", 1)[-1]): view
                      for view in native_pair_enrollment_views(self.hass)}
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": False, "revision": 0}))
        self.assertEqual((await self.widget_consent(enabled=True, expected_revision=0))[0], 200)

    def save_credential(self):
        self.path.write_text(json.dumps({"data": {"entries": [{
            "entry_id": self.entry.entry_id, "domain": "djconnect",
            "data": dict(self.entry.data), "options": dict(self.entry.options),
        }]}}))

    async def save_install(self, data):
        if self.acknowledge_save:
            self.install_path.write_text(json.dumps({"key": self.install_key, "version": 1, "data": data}))

    async def publish(self, action, body, *, guard, deadline):
        guard()
        self.publications.append((action, body))

    async def issue_proof(self, body, *, guard, deadline):
        guard()
        self.assertEqual(set(body), {"ha_install_id", "integration", "integration_version", "device_id", "client_type"})
        self.issued_identity = body
        self.calls.append("issue_proof")
        expires = datetime.fromtimestamp(self.service.wall() + 59, tz=UTC).isoformat()
        return SimpleNamespace(body={"ok": True, "bootstrap_proof": "synthetic-short-lived-proof",
                                    "expires_at": expires})

    async def issue_token(self, body, *, guard, deadline):
        guard()
        self.assertEqual(body["bootstrap_proof"], "synthetic-short-lived-proof")
        self.assertEqual({key: value for key, value in body.items() if key != "bootstrap_proof"}, self.issued_identity)
        self.assertEqual(body["ha_install_id"], "synthetic-ha")
        self.calls.append("issue_token")
        return SimpleNamespace(body={"success": True, "install_token": "djci_synthetic", "id": "credential"})

    async def use_fresh_pair(self):
        self.install_path.unlink()

    async def select(self, pair, *, channel):
        self.assertEqual(channel, "widgetkit")
        self.assertIs(pair.acknowledgement, self.registration.acknowledgement)
        return SimpleNamespace(current=lambda: self.consent, public_key_spki=b"synthetic-key",
            bindings={"pairing_generation": "opaque", "pair_binding": "a" * 64,
                      "owner_binding": "b" * 64, "device_binding": "c" * 64},
            sign=self.sign)

    def sign(self, statement):
        self.statement = statement
        return bytes(64)

    async def upstream(self, action, body, token, *, currentness, guard, deadline):
        guard()
        self.assertEqual(token, "djci_synthetic")
        self.calls.append(action)
        self.assertEqual(currentness["action"], action)
        self.assertEqual(currentness["install_credential_id"], "credential")
        self.assertEqual(currentness["operation_id"], body["operation_id"])
        encoded = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        self.assertEqual(currentness["request_sha256"], hashlib.sha256(encoded).hexdigest())
        self.assertLessEqual(currentness["expires_at_ms"] - currentness["issued_at_ms"], 10_000)
        if action == "status":
            self.assertLessEqual(currentness["expires_at_ms"], body["status_nonce_expires_at_ms"])
        if action == "challenge":
            self.assertIsNone(currentness["operation_expires_at_ms"])
            reply = {"contract_version": 1, "operation_id": body["operation_id"],
                     "api_audience": "djc-native-push-ha-dev/1", "api_installation_id": "api-install",
                     "install_credential_id": "credential", "challenge_id": "challenge",
                     "challenge_nonce": "A" * 43, "expected_key_revision": 0,
                     "expires_at_ms": int(self.service.wall() * 1000) + 60_000}
            self.challenge_reply = reply
        elif action == "status/challenge":
            receipt = self.saved_receipt
            reply = {**body, "api_audience": self.challenge_reply["api_audience"],
                     **{key: receipt[key] for key in ("install_credential_id", "pairing_generation",
                         "core_key_thumbprint", "expires_at_ms")},
                     "status_nonce_id": "status-challenge", "status_nonce": "B" * 42 + "A",
                     "status_nonce_expires_at_ms": int(self.service.wall() * 1000) + 10_000}
            if self.corrupt_status:
                reply["pairing_generation"] = "foreign"
        elif action == "status":
            self.assertEqual(body["status_nonce_id"], "status-challenge")
            self.assertIn(b"djc-native-first-key-status/1", self.statement)
            reply = self.saved_receipt
        else:
            self.assertEqual(len(base64.b64decode(body["apple_proof"]["proof_b64"])), 16_384)
            reply = {key: body[key] for key in ("contract_version", "operation_id", "api_installation_id",
                      "install_credential_id", "expires_at_ms", "pairing_generation", "core_key_thumbprint")}
            reply.update(registry_generation="registered", key_revision=1, state="registered",
                         transcript_sha256=hashlib.sha256(self.statement).hexdigest())
            self.saved_receipt = reply
            if self.lose_receipt:
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
        return SimpleNamespace(body=reply)

    async def post(self, operation, *, request_headers=None, **extra):
        view = self.views[operation]
        raw = json.dumps({"contract_version": 1, "device_id": self.runtime.pairing_device_id,
                          "client_type": "ios", **extra}).encode()
        headers = fixtures.Headers({**self.headers, "Content-Type": "application/json", **(request_headers or {})})
        response = await view.post(SimpleNamespace(raw_path=view.url, headers=headers,
            content=Body(raw), content_length=len(raw)))
        return response.status, json.loads(response.body)

    async def widget_consent(self, *, enabled=None, expected_revision=None, operation_id=None, headers=None):
        view = self.views["widgetkit"]
        headers = self.headers if headers is None else headers
        if enabled is None:
            response = await view.get(SimpleNamespace(raw_path=view.url, headers=headers, can_read_body=False))
        else:
            raw = json.dumps({"contract_version": 1, "enabled": enabled, "expected_revision": expected_revision,
                              "operation_id": operation_id or str(uuid.uuid4())}).encode()
            response = await view.post(SimpleNamespace(raw_path=view.url,
                headers=fixtures.Headers({**headers, "Content-Type": "application/json"}),
                content=Body(raw), content_length=len(raw)))
        return response.status, json.loads(response.body)

    async def live_activity_consent(self, *, enabled=None, expected_revision=None, operation_id=None, headers=None):
        view = self.views["live-activity"]
        headers = self.headers if headers is None else headers
        if enabled is None:
            response = await view.get(SimpleNamespace(raw_path=view.url, headers=headers, can_read_body=False))
        else:
            raw = json.dumps({"contract_version": 1, "enabled": enabled, "expected_revision": expected_revision,
                              "operation_id": operation_id or str(uuid.uuid4())}).encode()
            response = await view.post(SimpleNamespace(raw_path=view.url,
                headers=fixtures.Headers({**headers, "Content-Type": "application/json"}),
                content=Body(raw), content_length=len(raw)))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.status, json.loads(response.body)

    async def test_live_activity_choice_is_independent_and_revocation_blocks_stale_replay(self):
        self.assertEqual(await self.live_activity_consent(),
                         (200, {"contract_version": 1, "enabled": False, "revision": 0}))
        original = str(uuid.uuid4())
        enabled = (200, {"contract_version": 1, "enabled": True, "revision": 1, "operation_id": original})
        self.assertEqual(await self.live_activity_consent(enabled=True, expected_revision=0, operation_id=original),
                         enabled)
        self.assertEqual(await self.live_activity_consent(enabled=True, expected_revision=0, operation_id=original),
                         enabled)
        self.assertEqual((await self.live_activity_consent(enabled=False, expected_revision=1))[0], 200)
        stale_status, stale = await self.live_activity_consent(enabled=True, expected_revision=0,
                                                               operation_id=original)
        self.assertEqual(stale_status, 409)
        self.assertEqual(stale["error"], "native_live_activity_consent_conflict")
        self.assertEqual(await self.live_activity_consent(),
                         (200, {"contract_version": 1, "enabled": False, "revision": 2}))
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": True, "revision": 1}))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.publications, [])

    async def test_live_activity_choice_needs_the_original_pair_and_serializes_writes(self):
        headers = fixtures.Headers({**self.headers, "Authorization": "Bearer incorrect"})
        self.assertIn((await self.live_activity_consent(headers=headers))[0], (401, 403))
        results = await asyncio.gather(
            self.live_activity_consent(enabled=True, expected_revision=0),
            self.live_activity_consent(enabled=False, expected_revision=0),
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409])
        self.registration.retire()
        await self.settle()
        self.assertEqual(await self.live_activity_consent(), (503, {"error": "rich_unavailable"}))

    async def activity_v2(self, *, extra_headers=None, **intent):
        view = self.views["live-activity"]
        headers = fixtures.Headers({**self.headers, "X-DJConnect-Live-Activity-Consent-Contract": "2",
                                    **(extra_headers or {})})
        if intent:
            raw = json.dumps({"contract_version": 2, "operation_id": str(uuid.uuid4()), **intent}).encode()
            headers["Content-Type"] = "application/json"
            response = await view.post(SimpleNamespace(raw_path=view.url, headers=headers,
                content=Body(raw), content_length=len(raw)))
        else:
            response = await view.get(SimpleNamespace(raw_path=view.url, headers=headers, can_read_body=False))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.status, json.loads(response.body)

    async def test_activity_v2_ordinary_choice_has_exact_operation_and_no_version_downgrade(self):
        status, initial = await self.activity_v2()
        self.assertEqual(status, 200)
        epoch = initial["consent_epoch"]
        self.assertRegex(epoch, "^[a-f0-9]{64}$")
        self.assertEqual(initial, {"contract_version": 2, "enabled": False, "revision": 0, "consent_epoch": epoch})
        key = "X-DJConnect-Live-Activity-Consent-Contract"
        selection = dict(enabled=True, expected_revision=0, expected_epoch=epoch, operation_id=str(uuid.uuid4()))
        for headers in ({key: ["2", "2"]}, {key: "3"}, {key: "1"}):
            self.assertEqual((await self.activity_v2(extra_headers=headers, **selection))[0], 400)
        for invalid in ({"contract_version": 1}, {"expected_epoch": "Z" * 64}, {"expected_epoch": None},
                        {"operation_id": "INVALID"}, {"operation_id": "00000000-0000-1000-8000-000000000001"}, {"unknown": 1}):
            self.assertEqual((await self.activity_v2(**(selection | invalid)))[0], 400)
        self.assertEqual((await self.activity_v2(enabled=True, expected_revision=0))[0], 400)
        self.assertEqual((await self.activity_v2(extra_headers={"Authorization": "Bearer wrong"}))[0], 401)
        expected = 200, {**initial, "enabled": True, "revision": 1, "operation_id": selection["operation_id"]}
        self.assertEqual(await self.activity_v2(**selection), expected)
        self.assertEqual(await self.activity_v2(), expected)
        self.assertEqual(await self.activity_v2(**selection), expected)
        self.assertEqual(await self.live_activity_consent(), (200, {"contract_version": 1, "enabled": True, "revision": 1}))
        self.assertEqual((await self.live_activity_consent(enabled=False, expected_revision=1))[0], 200)
        self.assertEqual((await self.activity_v2(**selection))[0], 409)

    async def test_activity_v2_requires_new_choice_after_widget_recovery_and_never_promotes_widget(self):
        from custom_components.djconnect.direct_rich_wire import RichError
        from custom_components.djconnect.surface_pair_journal import async_restore_pair_registration

        old_operation = str(uuid.uuid4())
        self.assertEqual((await self.live_activity_consent(enabled=True, expected_revision=0,
            operation_id=old_operation))[0], 200)
        old = (await self.activity_v2())[1]["consent_epoch"]
        previous, terminal = await self.retire_widget_for_v2()
        widget = await self.widget_consent_v2(enabled=True, expected_revision=0, expected_epoch=terminal)
        self.assertEqual(widget[0], 200)
        self.assertEqual((await self.live_activity_consent())[0], 503)
        status, initial = await self.activity_v2()
        self.assertEqual(status, 200)
        epoch = initial["consent_epoch"]
        self.assertNotIn(epoch, (old, terminal, widget[1]["consent_epoch"]))
        self.assertEqual(initial, {"contract_version": 2, "enabled": False, "revision": 0, "consent_epoch": epoch,
                                   "activity_transport_epoch": epoch})
        for stale in (old, terminal, widget[1]["consent_epoch"]):
            self.assertEqual(await self.activity_v2(enabled=True, expected_revision=0, expected_epoch=stale),
                             (409, {"error": "native_live_activity_consent_epoch_changed"}))
        selection = dict(enabled=True, expected_revision=0, expected_epoch=epoch)
        self.assertEqual((await self.activity_v2(**selection, activity_transport_epoch=epoch))[0], 400)
        self.assertEqual((await self.activity_v2(**selection, operation_id=old_operation))[0], 409)
        results = await asyncio.gather(self.activity_v2(**selection), self.activity_v2(**selection))
        self.assertEqual(sorted(status for status, _ in results), [200, 409])
        winner = next(r for r in results if r[0] == 200)
        self.assertEqual(winner[1]["activity_transport_epoch"], epoch)
        self.assertEqual(await self.activity_v2(), winner)
        self.assertTrue(self.runtime.surface_pair_registration.widget_only)
        self.assertEqual((await self.live_activity_consent(enabled=False, expected_revision=1))[0], 503)
        with self.assertRaises(RichError):
            fixtures.pair.capture_pair(self.hass, self.headers, device_id=self.runtime.pairing_device_id, client_type="ios")
        self.assertIsNone(await previous.journal.read_recorded(previous.binding, self.entry.entry_id))
        self.runtime.surface_pair_registration = None
        await async_restore_pair_registration(self.hass, self.runtime)
        self.assertEqual(await self.activity_v2(), winner)
        off = await self.activity_v2(enabled=False, expected_revision=1, expected_epoch=epoch)
        self.assertEqual(off[0], 200)
        self.assertEqual(off[1]["activity_transport_epoch"], epoch)
        self.assertEqual(await self.activity_v2(), off)
        self.assertEqual((await self.activity_v2(**selection, operation_id=winner[1]["operation_id"]))[0], 409)
        self.assertEqual(await self.widget_consent_v2(), (200, {k: v for k, v in widget[1].items() if k != "operation_id"}))
        self.assertEqual((self.calls, self.publications), ([], []))

    async def test_activity_v2_rechecks_widget_relation_for_consent_status_and_withdrawal(self):
        from custom_components.djconnect.native_live_activity_consent import (
            live_activity_consent_generation, live_activity_withdrawn_generation, require_live_activity_withdrawal,
        )
        from custom_components.djconnect.push_channel_status import read_live_activity_choice

        _, terminal = await self.retire_widget_for_v2()
        self.assertEqual((await self.widget_consent_v2(enabled=True, expected_revision=0, expected_epoch=terminal))[0], 200)
        epoch = (await self.activity_v2())[1]["consent_epoch"]
        pair = fixtures.pair.capture_widget_pair(self.hass, self.headers,
            device_id=self.runtime.pairing_device_id, client_type="ios")
        self.addCleanup(pair.retire)
        with self.assertRaises(SurfacePushError):
            await live_activity_consent_generation(pair, service_current=pair.current)
        self.assertEqual((await self.activity_v2(enabled=True, expected_revision=0, expected_epoch=epoch))[0], 200)
        original = await live_activity_consent_generation(pair, service_current=pair.current)
        status, off = await self.activity_v2(enabled=False, expected_revision=1, expected_epoch=epoch)
        self.assertEqual(status, 200)
        intent = {"operation_id": off["operation_id"], "revision": 2, "service_current": pair.current}
        self.assertEqual(await live_activity_withdrawn_generation(pair, **intent), original)
        await require_live_activity_withdrawal(pair, original, off["operation_id"], service_current=pair.current)

        def detach(tx):
            tx.execute("UPDATE djconnect_native_widget_epochs SET ordinary_binding=? WHERE entry_id=?",
                       ("0" * 64, self.entry.entry_id))

        await self.persistence.async_in_transaction(detach)
        self.assertTrue(pair.current())
        self.assertEqual(await self.activity_v2(), (403, {"error": "native_pair_changed"}))
        self.assertEqual((await self.activity_v2(enabled=True, expected_revision=2, expected_epoch=epoch))[0], 403)
        with self.assertRaises(SurfacePushError):
            await self.persistence.async_in_transaction(lambda tx: read_live_activity_choice(tx, pair))
        with self.assertRaises(SurfacePushError):
            await live_activity_withdrawn_generation(pair, **intent)
        with self.assertRaises(SurfacePushError):
            await require_live_activity_withdrawal(pair, original, off["operation_id"], service_current=pair.current)

    async def test_activity_v2_rechecks_durable_ordinary_pair_before_widget_only_write(self):
        _, terminal = await self.retire_widget_for_v2()
        self.assertEqual((await self.widget_consent_v2(enabled=True, expected_revision=0, expected_epoch=terminal))[0], 200)
        initial = await self.activity_v2()
        self.path.write_text(json.dumps({"data": {"entries": []}}))
        self.assertEqual((await self.activity_v2())[0], 503)
        self.assertEqual((await self.activity_v2(enabled=True, expected_revision=0,
            expected_epoch=initial[1]["consent_epoch"]))[0], 503)
        self.save_credential()
        self.assertEqual(await self.activity_v2(), initial)

    async def widget_consent_v2(self, *, enabled=None, expected_revision=None, expected_epoch=None,
                                operation_id=None, extra_headers=None):
        view = self.views["widgetkit"]
        headers = fixtures.Headers({**self.headers, "X-DJConnect-Widget-Consent-Contract": "2", **(extra_headers or {})})
        if enabled is None:
            response = await view.get(SimpleNamespace(raw_path=view.url, headers=headers, can_read_body=False))
        else:
            value = {"contract_version": 2, "enabled": enabled, "operation_id": operation_id or str(uuid.uuid4()),
                     "expected_revision": expected_revision, "expected_epoch": expected_epoch}
            raw = json.dumps(value).encode()
            response = await view.post(SimpleNamespace(raw_path=view.url,
                headers=fixtures.Headers({**headers, "Content-Type": "application/json"}),
                content=Body(raw), content_length=len(raw)))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.status, json.loads(response.body)

    async def retire_widget_for_v2(self):
        original = self.runtime.surface_pair_registration
        original.retire()
        await self.settle()
        self.runtime.surface_registration_retirement.retire()
        status, terminal = await self.widget_consent_v2()
        self.assertEqual(status, 409)
        self.assertEqual(set(terminal), {"error", "contract_version", "consent_epoch"})
        self.assertEqual(terminal["error"], "native_widget_registration_revoked")
        self.assertEqual(terminal["contract_version"], 2)
        self.assertRegex(terminal["consent_epoch"], "^[a-f0-9]{64}$")
        return original, terminal["consent_epoch"]

    async def test_widget_v2_retirement_rejects_delayed_intent_and_preserves_exact_pending_acceptance(self):
        _, old = await self.widget_consent_v2()
        old_epoch = old["consent_epoch"]
        operation = str(uuid.uuid4())
        original, terminal = await self.retire_widget_for_v2()
        self.assertNotEqual(old_epoch, terminal)
        self.assertEqual(await self.widget_consent_v2(enabled=True, expected_revision=0, expected_epoch=old_epoch),
                         (409, {"error": "native_widget_consent_epoch_changed"}))
        selection = {"enabled": True, "expected_revision": 0, "expected_epoch": terminal, "operation_id": operation}
        accepted = await self.widget_consent_v2(**selection)
        status, new = accepted
        self.assertEqual(status, 200)
        self.assertNotIn(new["consent_epoch"], {old_epoch, terminal})
        self.assertEqual({key: new[key] for key in ("operation_id", "enabled", "revision", "contract_version")},
                         {"operation_id": operation, "enabled": True, "revision": 1, "contract_version": 2})
        self.assertEqual(await self.widget_consent_v2(**selection), accepted)  # Lost fresh ACK.
        self.assertIsNone(await original.journal.read_recorded(original.binding, self.entry.entry_id))
        self.assertEqual(await self.widget_consent_v2(enabled=False, expected_revision=1, expected_epoch=old_epoch),
                         (409, {"error": "native_widget_consent_epoch_changed"}))
        self.assertEqual(await self.widget_consent(enabled=False, expected_revision=1),
                         (409, {"error": "native_widget_consent_epoch_required"}))
        self.assertEqual((await self.widget_consent_v2())[1]["revision"], 1)
        self.assertEqual((await self.widget_consent_v2(enabled=False, expected_revision=1,
                                                    expected_epoch=new["consent_epoch"]))[0], 200)
        self.assertEqual(await self.widget_consent_v2(**selection), (409, {"error": "native_widget_consent_epoch_changed"}))
        self.assertEqual(self.calls, [])

    async def test_widget_only_setup_restores_recorded_epoch_across_status_cache_write(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.native_widget_reenrollment import read_widget_epoch
        from custom_components.djconnect.surface_pair_journal import (
            async_restore_pair_registration,
            persist_pair_cache,
        )

        _, terminal = await self.retire_widget_for_v2()
        status, choice = await self.widget_consent_v2(
            enabled=True, expected_revision=0, expected_epoch=terminal,
        )
        self.assertEqual(status, 200)
        original = self.runtime.surface_pair_registration
        self.runtime.surface_pair_registration = None
        self.runtime.surface_registration_retirement = fixtures.PairingRetirement()
        self.entry.state.value = "setup_in_progress"
        reads = 0

        async def read_then_update(ordinary):
            nonlocal reads
            restored = await read_widget_epoch(ordinary)
            reads += 1
            if reads == 1:
                persist_pair_cache(
                    self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                    field=CONF_LAST_DEVICE_STATUS, value={"revision": reads},
                )
                self.save_credential()
            return restored

        with patch("custom_components.djconnect.native_widget_reenrollment.read_widget_epoch",
                   side_effect=read_then_update):
            await async_restore_pair_registration(self.hass, self.runtime)
        self.entry.state.value = "loaded"

        self.assertEqual(reads, 2)
        restored = self.runtime.surface_pair_registration
        self.assertTrue(restored.widget_only)
        self.assertEqual(restored.binding, original.binding)
        self.assertEqual(restored.acknowledgement, original.acknowledgement)
        self.assertEqual((await self.widget_consent_v2())[1], {
            "contract_version": 2, "enabled": True, "revision": 1,
            "consent_epoch": choice["consent_epoch"],
        })
        self.assertEqual((await self.live_activity_consent())[0], 503)

        # A concurrent consent route may restore the same record and commit OFF
        # while startup is still reading. Startup must leave that winner intact.
        self.runtime.surface_pair_registration = None
        winner = None

        async def read_then_withdraw(ordinary):
            nonlocal winner
            previous = await read_widget_epoch(ordinary)
            self.assertEqual((await self.widget_consent_v2())[0], 200)
            winner = self.runtime.surface_pair_registration
            status, withdrawn = await self.widget_consent_v2(
                enabled=False, expected_revision=1, expected_epoch=choice["consent_epoch"],
            )
            self.assertEqual(status, 200)
            self.assertFalse(withdrawn["enabled"])
            return previous

        with patch("custom_components.djconnect.native_widget_reenrollment.read_widget_epoch",
                   side_effect=read_then_withdraw):
            await async_restore_pair_registration(self.hass, self.runtime)
        self.assertIs(self.runtime.surface_pair_registration, winner)
        _, withdrawn = await self.widget_consent_v2()
        self.assertEqual((withdrawn["enabled"], withdrawn["revision"]), (False, 2))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.publications, [])

    async def test_widget_v2_ordinary_same_generation_atomic_cas_and_restart(self):
        from custom_components.djconnect.surface_pair_journal import async_restore_pair_registration

        _, consent = await self.widget_consent_v2()
        epoch = consent["consent_epoch"]
        original = self.runtime.surface_pair_registration
        args = {"enabled": True, "expected_revision": 1, "expected_epoch": epoch, "operation_id": str(uuid.uuid4())}
        status, write = await self.widget_consent_v2(**args)
        self.assertEqual(status, 200)
        self.assertEqual(write["consent_epoch"], epoch)
        self.assertEqual(write["revision"], 2)
        token = self.entry.options.get("djconnect_install_token")
        suffix = "B" if token == "djci_" + "A" * 43 else "A"
        self.entry.options = {**self.entry.options, "djconnect_install_token": "djci_" + suffix * 43}
        self.save_credential()
        self.assertTrue(original.suspend_for_credential_reload())
        self.runtime.surface_registration_retirement = fixtures.PairingRetirement()
        self.runtime.surface_pair_registration = None
        self.service = NativePairEnrollment(self.hass, self.service.transport, self.service.selection, publisher=self.publisher)
        self.domain[KEY] = self.service
        await async_restore_pair_registration(self.hass, self.runtime)
        self.assertEqual((await self.widget_consent_v2())[1], {"contract_version": 2, "enabled": True, "revision": 2,
                                                              "consent_epoch": epoch})
        self.assertEqual(await self.widget_consent_v2(**args), (status, write))
        self.assertEqual(await self.widget_consent(enabled=False, expected_revision=2),
                         (409, {"error": "native_widget_consent_epoch_required"}))
        pending = str(uuid.uuid4())
        self.assertEqual((await self.widget_consent_v2(enabled=False, expected_revision=2, expected_epoch=epoch,
                                                    operation_id=pending))[0], 200)
        self.assertEqual(await self.widget_consent_v2(**args), (409, {"error": "native_widget_consent_conflict"}))
        self.assertEqual(self.calls, [])

    async def test_widget_v2_wrong_request_or_unavailable_owner_never_gets_epoch(self):
        self.assertEqual(await self.widget_consent_v2(extra_headers={"X-DJConnect-Widget-Consent-Contract": ["2", "2"]}),
                         (400, {"error": "invalid_request"}))
        stranger = "djconnect-ios-XXXXXXXXXXXX"
        self.assertEqual((await self.widget_consent_v2(extra_headers={"X-DJConnect-Device-ID": stranger}))[0], 401)
        self.domain.pop(KEY)
        self.assertEqual(await self.widget_consent_v2(), (503, {"error": "native_pair_enrollment_unavailable"}))

    async def test_widget_consent_replay_and_stale_enable_cannot_undo_withdrawal(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        operation = str(uuid.uuid4())
        result = await self.widget_consent(enabled=False, expected_revision=1, operation_id=operation)
        self.assertEqual(result, (200, {"contract_version": 1, "enabled": False,
                                        "revision": 2, "operation_id": operation}))
        self.assertEqual(await self.widget_consent(enabled=False, expected_revision=1, operation_id=operation), result)
        self.assertEqual((await self.widget_consent(enabled=True, expected_revision=1, operation_id=operation))[0], 409)
        self.assertEqual((await self.widget_consent(enabled=True, expected_revision=1))[0], 409)
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": False, "revision": 2}))
        self.assertEqual((await self.post("register", operation_id=challenge["operation_id"],
                                          apple_proof=self.proof()))[0], 403)
        self.assertEqual(self.calls, ["challenge"])

    async def test_widget_consent_cannot_be_read_by_another_device(self):
        foreign = fixtures.Headers({**self.headers, "X-DJConnect-Device-ID": "djconnect-ios-FOREIGN12345"})
        self.assertEqual((await self.widget_consent(headers=foreign))[0], 401)
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": True, "revision": 1}))

    async def test_widget_consent_is_durable_and_a_new_pair_starts_off(self):
        self.service = NativePairEnrollment(self.hass, self.service.transport, self.service.selection,
                                            publisher=self.publisher)
        self.domain[KEY] = self.service
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": True, "revision": 1}))

        old_headers = self.headers
        self.registration.retire()
        await self.settle()
        new_token = "SYNTHETIC-NEW-PAIR"
        self.entry.data = {**self.entry.data, "device_token": new_token}
        self.runtime.device_token = new_token
        self.runtime.surface_registration_retirement = fixtures.PairingRetirement()
        self.save_credential()
        fixtures.schedule_pair_registration(self.hass, self.runtime)
        self.registration = self.runtime.surface_pair_registration
        await self.settle()
        self.headers = fixtures.Headers({**self.headers, "Authorization": "Bearer " + new_token})
        self.assertEqual((await self.widget_consent(headers=old_headers))[0], 401)
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": False, "revision": 0}))

    async def test_own_api_credential_reload_retains_original_pair_on_already_fenced_runtime(self):
        from custom_components.djconnect.surface_pair_journal import async_restore_pair_registration
        from custom_components.djconnect.surface_registration import retire_runtime

        async def restore_loaded_pair():
            initial = fixtures.PairingRetirement()
            initial.retire()  # Ordinary token assignment has already fenced the passive family.
            self.runtime.surface_registration_retirement = initial
            self.runtime.surface_pair_registration = None
            await async_restore_pair_registration(self.hass, self.runtime)
            return self.runtime.surface_pair_registration

        def update_own_credential():
            old = self.entry.options.get("djconnect_install_token")
            suffix = "B" if old == "djci_" + "A" * 43 else "A"
            self.entry.options = {**self.entry.options, "djconnect_install_token": "djci_" + suffix * 43}
            self.save_credential()

        original = await restore_loaded_pair()
        self.assertEqual(original.binding, self.registration.binding)
        self.assertTrue(original.current() and original.fence.retired)
        self.assertEqual(await self.widget_consent(), (200, {"contract_version": 1, "enabled": True, "revision": 1}))
        update_own_credential()
        retire_runtime(self.runtime, credential_reload=True)
        await asyncio.gather(*tuple(original.tasks))
        self.assertEqual(original.phase, "suspended")
        self.assertIsNotNone(await original.journal.read_recorded(original.binding, self.entry.entry_id))

        restored = await restore_loaded_pair()
        self.assertEqual(restored.acknowledgement.auth_generation, original.generation)
        self.assertEqual(await self.widget_consent(), (200, {"contract_version": 1, "enabled": True, "revision": 1}))

        # A fresh invalidation must be noticed even after the historical
        # passive bit was already true and the public revision stays equal.
        revision = restored.fence.revision
        restored.fence.retire()
        self.assertEqual(restored.fence.revision, revision)
        update_own_credential()
        retire_runtime(self.runtime, credential_reload=True)
        await asyncio.gather(*tuple(restored.tasks))
        self.assertEqual(restored.phase, "retired")
        self.assertIsNone(await restored.journal.read_recorded(restored.binding, self.entry.entry_id))

    async def test_definitely_retired_widget_explicitly_reenrolls_without_repairing_device(self):
        from custom_components.djconnect.direct_rich_pair import capture_pair
        from custom_components.djconnect.direct_rich_wire import RichError
        from custom_components.djconnect.surface_pair_journal import async_restore_pair_registration

        original = self.registration
        original_binding = original.binding
        original.retire()
        await self.settle()
        self.runtime.surface_registration_retirement.retire()
        self.entry.options = {**self.entry.options, "ha_install_id": "current-ordinary-install-after-old-row"}
        self.save_credential()
        entry_data, entry_options = self.entry.data, self.entry.options
        previous_token = self.runtime.device_token

        self.assertEqual(await self.widget_consent(),
                         (409, {"error": "native_widget_registration_revoked"}))
        self.assertEqual(await self.widget_consent(enabled=False, expected_revision=0),
                         (409, {"error": "native_widget_registration_revoked"}))
        self.assertIs(self.runtime.surface_pair_registration, original)
        operation = str(uuid.uuid4())
        first = await self.widget_consent(enabled=True, expected_revision=0, operation_id=operation)
        self.assertEqual(first, (200, {"contract_version": 1, "enabled": True, "revision": 1,
                                       "operation_id": operation}))
        self.assertIs(self.entry.data, entry_data)
        self.assertIs(self.entry.options, entry_options)
        self.assertEqual(self.runtime.device_token, previous_token)
        replacement = self.runtime.surface_pair_registration
        replacement_binding = replacement.binding
        self.assertTrue(replacement.widget_only)
        self.assertNotEqual(original_binding, replacement_binding)
        self.assertIsNone(await original.journal.read_recorded(original_binding, self.entry.entry_id))
        with self.assertRaises(RichError):
            capture_pair(self.hass, self.headers, device_id=self.runtime.pairing_device_id, client_type="ios")
        self.assertEqual(await self.widget_consent(enabled=True, expected_revision=0, operation_id=operation), first)

        previous_install_token = self.entry.options.get("djconnect_install_token")
        new_suffix = "B" if previous_install_token == "djci_" + "A" * 43 else "A"
        self.entry.options = {**self.entry.options, "djconnect_install_token": "djci_" + new_suffix * 43}
        self.save_credential()
        self.assertTrue(replacement.suspend_for_credential_reload())
        self.runtime.surface_registration_retirement = fixtures.PairingRetirement()
        self.runtime.surface_pair_registration = None
        await async_restore_pair_registration(self.hass, self.runtime)
        self.assertEqual(self.runtime.surface_pair_registration.binding, replacement_binding)
        self.assertEqual(await self.widget_consent(),
                         (200, {"contract_version": 1, "enabled": True, "revision": 1}))
        restored = self.runtime.surface_pair_registration
        release_retirement = asyncio.Event()
        journal_retire = restored.journal.retire

        async def delay_journal_retirement(*arguments):
            await release_retirement.wait()
            await journal_retire(*arguments)

        with patch.object(restored.journal, "retire", side_effect=delay_journal_retirement):
            restored.retire()
            tasks = tuple(restored.tasks)
            try:
                self.assertEqual((await self.widget_consent())[0], 503)
                self.assertIs(self.runtime.surface_pair_registration, restored)
            finally:
                release_retirement.set()
                await asyncio.gather(*tasks)
        self.assertEqual(await self.widget_consent(), (409, {"error": "native_widget_registration_revoked"}))
        self.assertEqual(await self.widget_consent(enabled=True, expected_revision=0, operation_id=operation),
                         (409, {"error": "native_widget_consent_conflict"}))
        self.assertEqual((await self.widget_consent(enabled=True, expected_revision=0))[0], 200)
        self.assertNotEqual(self.runtime.surface_pair_registration.binding, replacement_binding)
        self.assertIsNone(await original.journal.read_recorded(replacement_binding, self.entry.entry_id))

    async def test_widget_withdrawal_blocks_status_of_a_registered_key(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200)
        operation = {"operation_id": challenge["operation_id"]}
        self.assertEqual((await self.post("register", **operation, apple_proof=self.proof()))[0], 200)
        self.assertEqual((await self.widget_consent(enabled=False, expected_revision=1))[0], 200)
        self.assertEqual((await self.post("status", **operation))[0], 403)
        self.assertEqual(self.calls, ["challenge", "register"])

    def proof(self):
        return {"kind": "attestation", "key_id_b64": base64.b64encode(bytes(32)).decode(),
                "proof_b64": base64.b64encode(bytes(16_384)).decode()}

    async def test_paired_challenge_register_and_replay(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        data = {"operation_id": challenge["operation_id"], "apple_proof": self.proof()}
        status, receipt = await self.post("register", **data)
        self.assertEqual(status, 200, receipt)
        self.assertEqual(base64.b64decode(challenge["client_data_hash_b64"]),
                         hashlib.sha256(self.statement).digest())
        self.assertEqual((await self.post("register", **data))[0], 409)
        self.assertEqual(self.calls, ["challenge", "register"])

    async def test_no_consent_or_disk_ack_means_no_api_call(self):
        self.consent = False
        self.assertEqual((await self.post("challenge"))[0], 403)
        self.consent = True
        saved = json.loads(self.path.read_text())
        saved["data"]["entries"][0]["data"]["device_token"] = "STALE-PAIR"
        self.path.write_text(json.dumps(saved))
        self.assertEqual((await self.post("challenge"))[0], 503)
        self.path.unlink()
        self.assertEqual((await self.post("challenge"))[0], 503)
        self.assertEqual(self.calls, [])

    async def test_registration_refuses_an_unregistered_worker_receipt(self):
        upstream = self.service.transport.post_first_key

        async def wrong_state(action, *args, **kwargs):
            reply = await upstream(action, *args, **kwargs)
            if action == "register":
                reply.body = {**reply.body, "state": "pending"}
            return reply

        self.service.transport.post_first_key = wrong_state
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        self.assertEqual(await self.post("register", operation_id=challenge["operation_id"],
                                         apple_proof=self.proof()),
                         (502, {"error": "native_pair_receipt_invalid"}))
        self.assertEqual((await self.post("status", operation_id=challenge["operation_id"]))[0], 200)

    async def test_consent_revoked_after_challenge_blocks_register(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        self.consent = False
        self.assertEqual((await self.post("register", operation_id=challenge["operation_id"],
                                          apple_proof=self.proof()))[0], 403)
        self.assertEqual(self.calls, ["challenge"])

    async def test_fresh_pair_bootstraps_once_and_waits_for_channel_consent(self):
        await self.use_fresh_pair()
        self.consent = False
        self.assertEqual(await self.post("bootstrap"), (200, {"contract_version": 1, "ready": True}))
        self.assertEqual((await self.post("bootstrap"))[0], 200)
        self.assertEqual((await self.post("challenge"))[0], 403)
        self.assertEqual(self.calls, ["issue_proof", "issue_token"])
        self.consent = True
        self.assertEqual((await self.post("challenge"))[0], 200)
        self.assertEqual(self.calls, ["issue_proof", "issue_token", "challenge"])

    async def test_bootstrap_rechecks_original_disk_pair_before_token_exchange(self):
        await self.use_fresh_pair()

        async def replace_disk_pair(body, *, guard, deadline):
            reply = await self.issue_proof(body, guard=guard, deadline=deadline)
            saved = json.loads(self.path.read_text())
            saved["data"]["entries"][0]["data"]["device_token"] = "replaced-on-disk"
            self.path.write_text(json.dumps(saved))
            return reply

        self.service.transport.post_bootstrap_proof = replace_disk_pair
        self.assertEqual((await self.post("bootstrap"))[0], 503)
        self.assertFalse(self.install_path.exists())
        self.assertEqual(self.calls, ["issue_proof"])

    async def test_failed_install_store_write_never_unlocks_challenge(self):
        await self.use_fresh_pair()
        self.acknowledge_save = False
        self.assertEqual((await self.post("bootstrap"))[0], 503)
        self.assertEqual((await self.post("challenge"))[0], 503)
        self.assertEqual(self.calls, ["issue_proof", "issue_token"])

    async def test_replaced_install_credential_cannot_use_original_challenge(self):
        await self.use_fresh_pair()
        self.assertEqual((await self.post("bootstrap"))[0], 200)
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        saved = json.loads(self.install_path.read_text())
        saved["data"]["install_token"] = "djci_replaced"
        self.install_path.write_text(json.dumps(saved))
        self.assertEqual((await self.post("register", operation_id=challenge["operation_id"],
                                          apple_proof=self.proof()))[0], 403)
        self.assertEqual(self.calls, ["issue_proof", "issue_token", "challenge"])

    async def test_lost_register_response_recovers_only_original_signed_receipt(self):
        self.lose_receipt = True
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        identity = {"operation_id": challenge["operation_id"]}
        self.assertEqual((await self.post("register", **identity, apple_proof=self.proof()))[0], 502)
        self.assertEqual((await self.post("register", **identity, apple_proof=self.proof()))[0], 409)
        self.corrupt_status = True
        self.assertEqual((await self.post("status", **identity))[0], 502)
        self.corrupt_status = False
        self.assertEqual(await self.post("status", **identity), (200, self.saved_receipt))
        self.assertEqual(await self.post("status", **identity), (200, self.saved_receipt))
        self.assertEqual(self.calls, ["challenge", "register", "status/challenge",
                                     "status/challenge", "status", "status/challenge", "status"])

    async def test_pair_retirement_keeps_exact_remote_event_pending_until_acknowledged(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        journal = NativePairRetirementJournal(self.persistence)
        origin = self.service.transport.origin
        self.assertEqual(await journal.pending(origin), [])
        self.registration.retire()
        await self.settle()
        [event] = await journal.pending(origin)
        self.assertEqual(event.body()["pair_binding"], challenge["pair_binding"])
        self.assertEqual(event.body()["install_credential_id"], "credential")
        self.assertEqual(event.event_id, challenge["operation_id"])
        self.assertEqual(await journal.pending("https://other.example.com"), [])
        self.assertFalse(await journal.acknowledge(replace(event, origin="https://other.example.com")))
        reopened = fixtures.PersistenceService(
            Path(self.temp.name) / "pair.sqlite", fixtures.SQLitePersistenceProvider())
        await reopened.async_initialize()
        self.addAsyncCleanup(reopened.async_close)
        after_restart = NativePairRetirementJournal(reopened)
        [retried] = await after_restart.pending(origin)
        self.assertEqual(retried, event)
        good_ack = {"contract_version": 1, "api_audience": "djc-native-push-ha-dev/1",
                    "event_id": event.event_id, "pair_binding": event.body()["pair_binding"],
                    "event_sha256": hashlib.sha256(event.original.encode()).hexdigest(), "state": "retired"}
        deliveries = []

        async def deliver(body, *, guard, deadline):
            self.assertEqual(body, event.body())
            deliveries.append(body)
            ack = {**good_ack, "event_sha256": "0" * 64} if len(deliveries) == 1 else good_ack
            return SimpleNamespace(status=200, body=ack)

        transport = SimpleNamespace(origin=origin, post_retirement=deliver)
        with self.assertRaisesRegex(SurfacePushError, "native_retirement_ack_invalid"):
            await after_restart.deliver(transport, guard=lambda: None, deadline=10)
        self.assertEqual(await after_restart.pending(origin), [event])
        self.assertEqual(await after_restart.deliver(transport, guard=lambda: None, deadline=10), 1)
        self.assertEqual(await journal.pending(origin), [])

    async def test_publisher_binds_and_publishes_before_challenge(self):
        await self.use_fresh_pair()
        self.assertEqual((await self.post("bootstrap"))[0], 200)
        self.assertEqual(self.publications, [("bind", {
            "contract_version": 1, "ha_install_id": "synthetic-ha",
            "device_id": self.runtime.pairing_device_id,
        })])
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        [_, (action, publication)] = self.publications
        self.assertEqual(action, "operation")
        self.assertEqual(publication["operation_id"], challenge["operation_id"])
        self.assertEqual(publication["consent_revision"], 1)
        self.assertNotIn("api_audience", publication)
        self.assertNotIn("event_id", publication)
        self.assertNotIn("install_token", publication)

    async def test_failed_withdrawal_retries_without_disabling_fresh_revision(self):
        self.assertEqual((await self.post("challenge"))[0], 200)
        self.assertEqual((await self.widget_consent(enabled=False, expected_revision=1))[0], 200)
        self.assertEqual((await self.widget_consent(enabled=True, expected_revision=2))[0], 200)
        self.assertEqual((await self.post("challenge"))[0], 200)
        journal = NativePairRetirementJournal(self.persistence)
        origin = self.service.transport.origin

        async def unavailable(action, body, *, guard, deadline):
            raise SurfacePushError("native_publisher_ack_invalid", 502)

        with self.assertRaisesRegex(SurfacePushError, "native_publisher_ack_invalid"):
            await journal.deliver_withdrawals(
                SimpleNamespace(origin=self.publisher.origin, publish=unavailable),
                origin, guard=lambda: None, deadline=10)
        await journal.deliver_withdrawals(self.publisher, origin, guard=lambda: None, deadline=10)
        await journal.deliver_withdrawals(self.publisher, origin, guard=lambda: None, deadline=10)
        withdrawals = [body for action, body in self.publications if action == "withdraw"]
        self.assertEqual(withdrawals, [{
            "contract_version": 1, "pair_binding": "a" * 64, "consent_revision": 1,
        }])

    async def test_persisted_consent_revision_is_checked_in_the_stage_transaction(self):
        from custom_components.djconnect.native_widget_consent import write_widget_consent

        stage = NativePairRetirementJournal.stage

        async def withdraw_before_stage(journal, pair, *args):
            await write_widget_consent(pair, enabled=False, operation_id=str(uuid.uuid4()),
                                       expected_revision=1)
            await stage(journal, pair, *args)

        with patch.object(NativePairRetirementJournal, "stage", withdraw_before_stage):
            self.assertEqual(await self.post("challenge"),
                             (403, {"error": "native_widget_consent_changed"}))
        self.assertEqual(self.calls, [])
        rows = await self.persistence.async_in_transaction(lambda tx:
            tx.fetchall("SELECT consent_revision FROM djconnect_native_pair_retirements"))
        self.assertEqual(rows, [])

    async def test_pair_retired_after_durable_stage_never_reaches_api(self):
        stage = NativePairRetirementJournal.stage

        async def retire_after_stage(journal, *args):
            await stage(journal, *args)
            self.registration.retire()
            await self.settle()

        with patch.object(NativePairRetirementJournal, "stage", retire_after_stage):
            self.assertEqual((await self.post("challenge"))[0], 403)
        self.assertEqual(self.calls, [])
        pending = await NativePairRetirementJournal(self.persistence).pending(self.service.transport.origin)
        self.assertEqual(len(pending), 1)

    async def test_selected_service_retries_on_ha_schedule_until_confirmed(self):
        self.assertEqual((await self.post("challenge"))[0], 200)
        self.registration.retire()
        await self.settle()
        scheduler = []
        stopped = []

        def schedule(hass, callback, interval):
            self.assertIs(hass, self.hass)
            self.assertEqual(interval.total_seconds(), 30)
            scheduler.append(callback)
            return lambda: stopped.append(True)

        module = SimpleNamespace(async_track_time_interval=schedule)
        with patch.dict(sys.modules, {"homeassistant.helpers.event": module}):
            self.service.start_retirement_delivery()
            self.service.start_retirement_delivery()
        self.assertEqual(len(scheduler), 1)
        journal = NativePairRetirementJournal(self.persistence)
        [event] = await journal.pending(self.service.transport.origin)
        attempts = []

        async def deliver(body, *, guard, deadline):
            guard()
            attempts.append(body)
            if len(attempts) == 1:
                raise SurfacePushError("api_unavailable", 503)
            return SimpleNamespace(status=200, body={"contract_version": 1, "state": "retired",
                "api_audience": body["api_audience"], "event_id": event.event_id,
                "pair_binding": body["pair_binding"],
                "event_sha256": hashlib.sha256(event.original.encode()).hexdigest()})

        self.service.transport.post_retirement = deliver
        await scheduler[0](None)
        self.assertEqual(await journal.pending(self.service.transport.origin), [event])
        await scheduler[0](None)
        self.assertEqual(attempts, [event.body(), event.body()])
        self.assertEqual(await journal.pending(self.service.transport.origin), [])
        self.service.stop_retirement_delivery()
        self.assertEqual(stopped, [True])
        await scheduler[0](None)
        self.assertEqual(len(attempts), 2)

    async def test_apple_can_recover_lost_core_response_after_successful_register(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        identity = {"operation_id": challenge["operation_id"]}
        self.assertEqual((await self.post("register", **identity, apple_proof=self.proof()))[0], 200)
        self.assertEqual(await self.post("status", **identity), (200, self.saved_receipt))
        self.assertEqual(self.calls, ["challenge", "register", "status/challenge", "status"])
        self.registration.retire()
        await self.settle()
        self.assertEqual((await self.post("status", **identity))[0], 503)
        self.assertEqual(len(self.calls), 4)


    async def registered_winner(self):
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        operation = challenge["operation_id"]
        status, receipt = await self.post("register", operation_id=operation, apple_proof=self.proof())
        self.assertEqual(status, 200, receipt)
        return operation, receipt

    async def test_registered_winner_handoff_is_once_only_opaque_and_bound(self):
        import copy
        import pickle
        from custom_components.djconnect.native_enrollment_handoff import RegisteredEnrollmentWitness
        with self.assertRaises(TypeError):
            RegisteredEnrollmentWitness()
        fake = object.__new__(RegisteredEnrollmentWitness)
        with self.assertRaises(SurfacePushError):
            await fake.validate()
        operation, receipt = await self.registered_winner()
        original = self.service.pending[self.runtime.pairing_device_id][1]
        witness = await self.service.take_registered_enrollment(operation)
        self.assertIs(witness.original_pair, original.pair)
        self.assertEqual(witness.public_key_spki, original.spki)
        self.assertEqual(dict(witness.receipt), receipt)
        with self.assertRaises(TypeError):
            witness.receipt["registry_generation"] = "forged"
        for encode in (copy.copy, copy.deepcopy, pickle.dumps, json.dumps):
            with self.assertRaises(TypeError):
                encode(witness)
        self.assertEqual(await witness.sign(b"synthetic internal custody check"), "A" * 86)
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)
        self.assertEqual((await self.post("register", operation_id=operation, apple_proof=self.proof()))[0], 409)
        self.assertEqual((await self.post("status", operation_id=operation))[0], 200)
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)

    async def test_unknown_then_registered_status_never_mints_winner(self):
        _, challenge = await self.post("challenge")
        operation = challenge["operation_id"]
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)
        self.lose_receipt = True
        self.assertEqual((await self.post("register", operation_id=operation, apple_proof=self.proof()))[0], 502)
        self.lose_receipt = False
        self.assertEqual((await self.post("status", operation_id=operation))[0], 200)
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)

    async def test_winner_revoked_before_and_after_take_loses_signer_custody(self):
        for take_first in (False, True):
            with self.subTest(take_first=take_first):
                operation, _ = await self.registered_winner()
                witness = await self.service.take_registered_enrollment(operation) if take_first else None
                current = await self.widget_consent()
                await self.widget_consent(enabled=False, expected_revision=current[1]["revision"])
                with self.assertRaises(SurfacePushError):
                    if witness is None:
                        await self.service.take_registered_enrollment(operation)
                    else:
                        await witness.sign(b"must not sign")
                current = await self.widget_consent()
                await self.widget_consent(enabled=True, expected_revision=current[1]["revision"])
                self.service.pending.clear()

    async def test_late_withdrawal_and_owner_stop_before_ack_create_no_winner(self):
        for mutation in ("withdraw", "stop", "pending_aba"):
            with self.subTest(mutation=mutation):
                self.service.pending.clear()
                current = await self.widget_consent()
                if not current[1]["enabled"]:
                    await self.widget_consent(enabled=True, expected_revision=current[1]["revision"])
                original_transport = self.upstream
                async def late(action, *args, **kwargs):
                    reply = await original_transport(action, *args, **kwargs)
                    if action == "register":
                        if mutation == "withdraw":
                            current = await self.widget_consent()
                            await self.widget_consent(enabled=False, expected_revision=current[1]["revision"])
                        elif mutation == "stop":
                            self.service.stop_retirement_delivery()
                        else:
                            self.service.pending[self.runtime.pairing_device_id] = tuple(list(self.service.pending[self.runtime.pairing_device_id]))
                    return reply
                self.service.transport.post_first_key = late
                _, challenge = await self.post("challenge")
                operation = challenge["operation_id"]
                self.assertEqual((await self.post("register", operation_id=operation, apple_proof=self.proof()))[0], 403)
                with self.assertRaises(SurfacePushError):
                    await self.service.take_registered_enrollment(operation)

    async def test_cancelled_register_cannot_publish_winner(self):
        original_transport = self.service.transport.post_first_key
        async def cancelled(action, *args, **kwargs):
            reply = await original_transport(action, *args, **kwargs)
            if action == "register":
                asyncio.current_task().cancel()
            return reply
        self.service.transport.post_first_key = cancelled
        _, challenge = await self.post("challenge")
        operation = challenge["operation_id"]
        task = asyncio.create_task(self.post("register", operation_id=operation, apple_proof=self.proof()))
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)

    async def test_original_clock_bounds_cannot_be_renewed_or_replaced(self):
        wall, mono = [100000.0], [1000.0]
        self.service.wall, self.service.monotonic = lambda: wall[0], lambda: mono[0]
        operation, receipt = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        deadline = self.service.pending[self.runtime.pairing_device_id][0]
        mono[0] = deadline
        with self.assertRaises(SurfacePushError):
            await witness.validate()
        mono[0] = 1000.0
        with self.assertRaises(SurfacePushError):
            await witness.validate()  # Clock rollback never restores a closed winner.
        self.assertEqual(receipt["expires_at_ms"], 100060000)

    async def test_credential_rotation_and_parallel_take_fail_closed(self):
        operation, _ = await self.registered_winner()
        results = await asyncio.gather(self.service.take_registered_enrollment(operation),
            self.service.take_registered_enrollment(operation), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, SurfacePushError) for result in results), 1)
        witness = next(result for result in results if not isinstance(result, BaseException))
        saved = json.loads(self.install_path.read_text())
        saved["data"]["credential_id"] = "rotated-credential"
        self.install_path.write_text(json.dumps(saved))
        with self.assertRaises(SurfacePushError):
            await witness.sign(b"old credential may not sign")
        saved["data"]["credential_id"] = "credential"
        self.install_path.write_text(json.dumps(saved))
        with self.assertRaises(SurfacePushError):
            await witness.validate()


    async def test_taken_winner_invalidates_on_service_replacement(self):
        operation, _ = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        self.domain[KEY] = object()
        with self.assertRaises(SurfacePushError):
            await witness.validate()
        self.domain[KEY] = self.service
        with self.assertRaises(SurfacePushError):
            await witness.validate()  # Restoring a service pointer does not resurrect custody.

    async def test_late_revocation_during_take_consumes_without_returning_witness(self):
        operation, _ = await self.registered_winner()
        credential = self.service.original_credential
        async def paused(original):
            result = await credential(original)
            await self.widget_consent(enabled=False, expected_revision=1)
            return result
        self.service.original_credential = paused
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)

    async def test_winner_ack_and_original_signer_are_not_mutable_substitutions(self):
        operation, receipt = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        receipt["registry_generation"] = "caller-mutated"
        self.assertEqual(witness.receipt["registry_generation"], "registered")
        original = self.service.pending[self.runtime.pairing_device_id][1]
        original.authority.sign = lambda message: bytes(64)
        with self.assertRaises(SurfacePushError):
            await witness.sign(b"replacement signer is not the original custodian")

    async def test_signer_replacement_during_register_await_cannot_mint_winner(self):
        transport = self.service.transport.post_first_key
        async def replaced(action, *args, **kwargs):
            reply = await transport(action, *args, **kwargs)
            if action == "register":
                # This is the actual captured authority, not a caller JSON field.
                for attempt in self.service._registered_handoffs._attempts:
                    attempt.original.authority.sign = lambda statement: bytes(64)
            return reply
        self.service.transport.post_first_key = replaced
        _, challenge = await self.post("challenge")
        operation = challenge["operation_id"]
        self.assertEqual((await self.post("register", operation_id=operation, apple_proof=self.proof()))[0], 403)
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)

    async def test_reentrant_withdrawal_inside_guard_cannot_return_live_custody(self):
        operation, _ = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        original = self.service.pending[self.runtime.pairing_device_id][1]
        current = original.authority.current
        def withdraw():
            self.service._registered_handoffs.withdraw_pair(original.pair.registration)
            return current()
        original.authority.current = withdraw
        with self.assertRaises(SurfacePushError):
            await witness.sign(b"withdrawn inside original currentness callback")

    async def test_replacement_clock_cannot_extend_original_custody(self):
        operation, _ = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        mono = self.service.monotonic
        self.service.monotonic = lambda: mono() - 100
        with self.assertRaises(SurfacePushError):
            await witness.validate()
        self.service.monotonic = mono
        with self.assertRaises(SurfacePushError):
            await witness.validate()

    async def test_transport_replacement_after_take_permanently_closes_winner(self):
        operation, _ = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        transport = self.service.transport
        self.service.transport = SimpleNamespace(origin=transport.origin)
        with self.assertRaises(SurfacePushError):
            await witness.validate()
        self.service.transport = transport
        with self.assertRaises(SurfacePushError):
            await witness.validate()

    async def test_pair_retirement_closes_already_taken_winner(self):
        operation, _ = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        self.registration.retire()
        with self.assertRaises(SurfacePushError):
            await witness.sign(b"retired original pair cannot sign")

    async def test_reentrant_signer_swap_never_invokes_replacement_custodian(self):
        operation, _ = await self.registered_winner()
        witness = await self.service.take_registered_enrollment(operation)
        original = self.service.pending[self.runtime.pairing_device_id][1]
        current = original.authority.current
        called = []
        def replacement(statement):
            called.append(statement)
            return bytes(64)
        def swap():
            original.authority.sign = replacement
            return current()
        original.authority.current = swap
        with self.assertRaises(SurfacePushError):
            await witness.sign(b"only the original captured signer may be invoked")
        self.assertEqual(called, [])
