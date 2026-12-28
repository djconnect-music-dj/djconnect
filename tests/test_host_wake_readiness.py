"""Committed Core pairing and consent with synthetic API transport only."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl
from unittest.mock import MagicMock, patch

from tests import test_direct_rich_context as fixture
from tests.test_host_wake_api import Reply, Session
from tests.test_direct_rich_pair import Headers

from custom_components.djconnect import host_wake_readiness as readiness
from custom_components.djconnect.direct_rich_context import capture_context
from custom_components.djconnect.native_live_activity_consent import live_activity_consent
from custom_components.djconnect.native_pair_enrollment import KEY, NativePairEnrollment
from custom_components.djconnect.native_pair_enrollment_http import NativeLiveActivityReadinessView


class ReadinessSession(Session):
    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.reply


class ReadinessTests(fixture.DirectRichContextTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.entry.options["djconnect_install_token"] = "djci_" + "A" * 43
        directory = Path(self.temp.name)
        store = directory / "core.config_entries"
        store.write_text(json.dumps({"data": {"entries": [{
            "entry_id": self.entry.entry_id, "domain": "djconnect", "data": self.entry.data,
            "options": self.entry.options,
        }]}}))
        self.hass.config = type("Config", (), {"path": lambda *_: store})()
        self.hass.async_add_executor_job = asyncio.to_thread
        self.service_owner = NativePairEnrollment(self.hass, None, selection=object())
        self.domain[KEY] = self.service_owner
        self.view = NativeLiveActivityReadinessView(self.hass)
        self.scope = {
            "session_id": self.active.session_id, "platform": "ipados", "apns_environment": "production",
        }
        self.reply = {"contract_version": 1, "ready": True, "installation_id": "synthetic-ha",
                      "platform": "ipados", "apns_environment": "production"}
        self.api_headers = {"Content-Type": "application/json", "Cache-Control": "no-store"}

    def get(self, *, query=None, headers=None):
        query = query if query is not None else "&".join(f"{key}={value}" for key, value in self.scope.items())
        return self.view.get(SimpleNamespace(
            rel_url=SimpleNamespace(raw_path=self.view.url, raw_query_string=query),
            can_read_body=False, query=SimpleNamespace(items=lambda: parse_qsl(query)),
            headers=self.headers if headers is None else Headers(headers),
        ))

    @contextmanager
    def transport(self, session=None):
        constructor = MagicMock(return_value=session)
        module = SimpleNamespace(ClientSession=constructor, DummyCookieJar=object,
                                 ClientTimeout=SimpleNamespace, ClientError=OSError)
        with patch.object(readiness, "aiohttp", module):
            yield constructor

    async def consent(self, enabled, revision):
        context = capture_context(self.hass, self.headers, device_id=self.device,
                                  client_type="ios", session_id=self.active.session_id)
        try:
            return await live_activity_consent(
                context.pair, service_current=lambda: True, enabled=enabled,
                operation_id=f"00000000-0000-4000-8000-{revision + 1:012d}", expected_revision=revision,
            )
        finally:
            context.retire()

    def reply_session(self, *, value=None, headers=None, status=200, raw=None, before=None, before_headers=None):
        value = value if value is not None else self.reply
        body = raw if raw is not None else json.dumps(value).encode()

        class ReadinessReply(Reply):
            async def __aenter__(self):
                if before_headers is not None:
                    await before_headers()
                return await super().__aenter__()

        response = ReadinessReply(body, status, Headers(self.api_headers if headers is None else headers), before)
        return ReadinessSession(response)

    async def test_paired_request_uses_exact_fresh_core_authority_without_creating_child(self):
        await self.consent(True, 0)
        session = self.reply_session()
        with self.transport(session) as constructor:
            response = await self.get()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.body), {"contract_version": 1, "ready": True, **self.scope})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(len(session.calls), 1)
        route, arguments = session.calls[0]
        self.assertEqual(route, "https://api.djconnect.dev/v1/push/host-app-wake/enrollment/readiness")
        self.assertEqual(arguments["params"], {"platform": "ipados", "apns_environment": "production"})
        self.assertFalse(arguments["allow_redirects"])
        self.assertFalse(constructor.call_args.kwargs["trust_env"])
        self.assertEqual(arguments["headers"], {"Authorization": "Bearer djci_" + "A" * 43,
                                               "Cache-Control": "no-store", "Accept-Encoding": "identity"})
        rows = await self.service.async_in_transaction(lambda tx: tx.fetchall(
            "SELECT enabled, revision FROM djconnect_native_live_activity_consent"))
        self.assertEqual([tuple(row) for row in rows], [(1, 1)])
        for table in ("djconnect_host_wake_children", "djconnect_host_wake_attempts"):
            rows = await self.service.async_in_transaction(lambda tx: tx.fetchall(f"SELECT 1 FROM {table}"))
            self.assertEqual(len(rows), 0)

    async def test_readiness_distinguishes_cached_profile_reads_from_writes_before_relay_headers(self):
        await self.consent(True, 0)
        for access, expected in ((self.storage.async_load, 200), (self.storage.async_save, 503)):
            with self.subTest(access=access.__name__):
                session = self.reply_session(before_headers=access)
                with self.transport(session):
                    response = await self.get()
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(response.status, expected, response.body)
                self.assertEqual("ready" in json.loads(response.body), expected == 200)

    async def test_cached_read_continuity_is_exclusive_to_the_original_readiness_attempt(self):
        context = self.capture()
        try:
            attempt, source = readiness._readiness_attempt(context)
            await self.storage.async_load()
            self.assertTrue(attempt.session_current(source=source))
            self.assertFalse(attempt.session_current())
            self.assertFalse(context.attempt().session_current(source=source))
            self.assertFalse(attempt.current())
            self.assertFalse(attempt.session_current(source=source))
        finally:
            context.retire()

    async def test_diagnostic_pair_recapture_does_not_adopt_a_profile_write(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.consent(True, 0)
        for access, expected, calls in ((self.storage.async_load, 200, 2), (self.storage.async_save, 503, 1)):
            with self.subTest(access=access.__name__):
                initial = self.runtime.surface_pair_registration

                async def before_headers():
                    await access()
                    if self.runtime.surface_pair_registration is initial:
                        persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                           field=CONF_LAST_DEVICE_STATUS, value={"ready": expected == 200})

                session = self.reply_session(before_headers=before_headers)
                with self.transport(session):
                    response = await self.get()
                self.assertIsNot(self.runtime.surface_pair_registration, initial)
                self.assertEqual(len(session.calls), calls)
                self.assertEqual(response.status, expected, response.body)

    async def test_playback_observation_during_readiness_keeps_the_same_session_eligible(self):
        await self.consent(True, 0)

        def observe_playback():
            self.active.broadcast.passive_observation_serial += 1

        with self.transport(self.reply_session(before=observe_playback)):
            response = await self.get()
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.body)["ready"])

        async def recapture_after_observation(_pair, recapture):
            observe_playback()
            return recapture()

        async def evidence_current():
            return None

        async def direct_evidence(pair, operation, environment, *, resolved):
            self.assertIs(pair, resolved)
            self.assertEqual(operation, "00000000-0000-4000-8000-000000000001")
            self.assertEqual(environment, "production")
            return None, 100, evidence_current

        direct_reply = {
            **self.reply, "version": 1, "token_role": "live_activity_update", "terminal_end_only": True,
        }
        del direct_reply["contract_version"]
        neutral = SimpleNamespace(
            custody=SimpleNamespace(credential_for_status_read=recapture_after_observation),
            direct_activity_evidence=direct_evidence, _wall_ms=lambda: 1,
        )
        with self.transport(self.reply_session(value=direct_reply, before=observe_playback)):
            result = await readiness.read_live_activity_readiness(
                self.hass, self.headers, **self.scope, service_current=lambda: True, neutral=neutral,
                transport_operation_id="00000000-0000-4000-8000-000000000001", consent_revision=1,
            )
        self.assertTrue(result["ready"])
        self.assertEqual(result["token_role"], "live_activity_update")

    async def test_live_activity_readiness_survives_pending_playback_content(self):
        await self.consent(True, 0)
        async def make_content_pending():
            self.active.broadcast.content_pending = True
        with self.transport(self.reply_session(before_headers=make_content_pending)):
            response = await self.get()
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.body)["ready"])

    async def test_durable_preflight_rechecks_after_diagnostic_config_cache_write(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.native_pair_enrollment import _read_entry
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.consent(True, 0)
        initial = self.runtime.surface_pair_registration
        reads = 0

        async def executor(function, *args):
            nonlocal reads
            if function is _read_entry:
                reads += 1
                if reads == 1:
                    persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                       field=CONF_LAST_DEVICE_STATUS, value={"ready": True})
            return await asyncio.to_thread(function, *args)

        self.hass.async_add_executor_job = executor
        with self.transport(self.reply_session()):
            response = await self.get()
        self.assertIsNot(self.runtime.surface_pair_registration, initial)
        self.assertIs(self.runtime.surface_pair_registration.acknowledgement, initial.acknowledgement)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(reads, 3)

    async def test_readiness_recovers_cache_only_replacement_during_consent_read(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        for field in (CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS):
            with self.subTest(field=field):
                if field == CONF_LAST_DEVICE_STATUS:
                    await self.consent(True, 0)
                initial = self.runtime.surface_pair_registration
                original = self.service.async_in_transaction
                changed = False

                async def transaction(operation, **kwargs):
                    nonlocal changed
                    if not changed and kwargs.get("finalize_authorize") is not None:
                        changed = True
                        persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                           field=field, value={"ready": True})
                    return await original(operation, **kwargs)

                session = self.reply_session()
                with patch.object(self.service, "async_in_transaction", side_effect=transaction), self.transport(session):
                    response = await self.get()
                self.assertTrue(changed)
                self.assertIsNot(self.runtime.surface_pair_registration, initial)
                cache_only = field == CONF_LAST_DEVICE_STATUS
                self.assertEqual(len(session.calls), int(cache_only))
                self.assertEqual(response.status, 200 if cache_only else 503, response.body)

    async def test_durable_preflight_rejects_replaced_pair_authority(self):
        from custom_components.djconnect.const import CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.native_pair_enrollment import _read_entry
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.consent(True, 0)
        initial = self.runtime.surface_pair_registration

        async def executor(function, *args):
            if function is _read_entry:
                persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                   field=CONF_LAST_PUSH_STATUS, value={})
            return await asyncio.to_thread(function, *args)

        self.hass.async_add_executor_job = executor
        with self.transport(self.reply_session()) as transport:
            response = await self.get()
        self.assertIsNot(self.runtime.surface_pair_registration, initial)
        self.assertFalse(initial.current_widget_pair())
        self.assertEqual(response.status, 503)
        transport.assert_not_called()

    async def test_direct_readiness_rechecks_consent_and_evidence_after_relay_cache_write(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.consent(True, 0)
        initial = self.runtime.surface_pair_registration
        evidence_reads = []

        async def credential(pair, recapture):
            return pair

        async def evidence(pair, operation, environment, *, resolved):
            self.assertIs(pair, resolved)
            evidence_reads.append(pair.registration)

            async def current():
                self.assertTrue(pair.current())

            return None, 100, current

        def cache_write_once():
            if self.runtime.surface_pair_registration is initial:
                persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                   field=CONF_LAST_DEVICE_STATUS, value={"ready": True})

        relay = {**self.reply, "version": 1, "token_role": "live_activity_update", "terminal_end_only": True}
        del relay["contract_version"]
        session = self.reply_session(value=relay, before=cache_write_once)
        neutral = SimpleNamespace(custody=SimpleNamespace(credential_for_status_read=credential),
                                  direct_activity_evidence=evidence, _wall_ms=lambda: 1)
        with self.transport(session):
            result = await readiness.read_live_activity_readiness(
                self.hass, self.headers, **self.scope, service_current=lambda: True, neutral=neutral,
                transport_operation_id="00000000-0000-4000-8000-000000000001", consent_revision=1,
            )
        self.assertTrue(result["ready"])
        self.assertEqual(len(session.calls), 2)
        successor = self.runtime.surface_pair_registration
        self.assertIs(initial.acknowledgement, successor.acknowledgement)
        self.assertEqual(evidence_reads, [initial, successor])

    async def test_old_positive_readback_cannot_survive_live_activity_off_then_on(self):
        first = await self.consent(True, 0)
        entered, release = asyncio.Event(), asyncio.Event()

        class HeldReply(Reply):
            async def iter_chunked(self, size):
                entered.set()
                await release.wait()
                async for chunk in super().iter_chunked(size):
                    yield chunk

        with self.transport(ReadinessSession(HeldReply(
            json.dumps(self.reply).encode(), headers=Headers(self.api_headers),
        ))):
            pending = asyncio.create_task(self.get())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await self.consent(False, 1)
                latest = await self.consent(True, 2)
            finally:
                release.set()
            stale = await asyncio.wait_for(pending, 1)
        self.assertNotEqual(first["operation_id"], latest["operation_id"])
        self.assertEqual(stale.status, 403)
        self.assertEqual(json.loads(stale.body), {"error": "native_live_activity_consent_required"})
        with self.transport(self.reply_session()):
            self.assertEqual((await self.get()).status, 200)

    async def test_bad_pair_wrong_session_uncommitted_consent_and_duplicate_query_do_not_call_api(self):
        with self.transport() as transport:
            self.assertEqual((await self.get()).status, 403)
            await self.consent(True, 0)
            for query, headers in (
                ("session_id=other&platform=ios&apns_environment=production", None),
                ("session_id=one&session_id=two&platform=ios&apns_environment=production", None),
                (None, {**self.headers, "Authorization": "Bearer NOT-THE-PAIR"}),
                (None, {**self.headers, "X-DJConnect-Client-Type": "watchos"}),
            ):
                with self.subTest(query=query, headers=headers):
                    self.assertIn((await self.get(query=query, headers=headers)).status, {400, 401, 403})
            transport.assert_not_called()

    async def test_authority_must_be_semantically_ready_and_bound_to_install_platform_and_environment(self):
        await self.consent(True, 0)
        for session in (
            self.reply_session(status=404),
            self.reply_session(status=503),
            self.reply_session(headers={"Content-Type": "application/json"}),
            self.reply_session(headers={**self.api_headers, "Content-Encoding": "zstd"}),
            self.reply_session(raw=b'{"ready":true}'),
            self.reply_session(raw=b'{"ready":false,"ready":true}'),
            *(self.reply_session(value={**self.reply, key: value}) for key, value in (
                ("ready", 1), ("installation_id", "other"), ("platform", "ios"),
                ("apns_environment", "sandbox"), ("contract_version", True), ("key", "invalid"),
            )),
        ):
            with self.subTest(reply=session.reply.body):
                with self.transport(session):
                    result = await self.get()
                self.assertEqual(result.status, 503)
                self.assertNotIn("ready", json.loads(result.body))
                self.assertEqual(len(session.calls), 1)

    async def test_local_changes_while_api_is_in_flight_close_positive_reply(self):
        for changed, expected_status in (("consent", 403), ("installation_credential", 503), ("session", 503)):
            with self.subTest(changed=changed):
                if changed == "consent":
                    await self.consent(True, 0)
                else:
                    await self.consent(True, 2 if changed == "installation_credential" else 4)
                entered, release = asyncio.Event(), asyncio.Event()

                class HeldReply(Reply):
                    async def iter_chunked(self, size):
                        entered.set()
                        await release.wait()
                        async for chunk in super().iter_chunked(size):
                            yield chunk

                session = ReadinessSession(HeldReply(
                    json.dumps(self.reply).encode(), headers=Headers(self.api_headers),
                ))
                with self.transport(session):
                    pending = asyncio.create_task(self.get())
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        if changed == "consent":
                            await self.consent(False, 1)
                        elif changed == "installation_credential":
                            self.entry.options["djconnect_install_token"] = "djci_" + "B" * 43
                        else:
                            await self.manager.async_end(
                                owner_profile_id="synthetic-owner", session_id=self.active.session_id,
                            )
                    finally:
                        release.set()
                    result = await asyncio.wait_for(pending, 1)
                self.assertEqual(result.status, expected_status)
                self.assertNotIn("ready", json.loads(result.body))
                if changed == "installation_credential":
                    self.entry.options["djconnect_install_token"] = "djci_" + "A" * 43
                    await self.consent(False, 3)
