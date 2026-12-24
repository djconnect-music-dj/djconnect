"""Opening through real settings, Runtime, SQLite, Flow and speech owners.

Expression outputs are fixtures; these tests do not qualify generated prose or
native/audible playback.
"""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
import importlib
import sqlite3
import unittest

from tests import test_session_conversation_history as history_fixtures
from tests.test_profile_dj_settings_persistence import operation


class SessionOpeningTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        history_fixtures.SessionConversationHistoryTest.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        history_fixtures.SessionConversationHistoryTest.tearDownClass.__func__(cls)

    async def asyncSetUp(self):
        await history_fixtures.SessionConversationHistoryTest.asyncSetUp(self)
        from custom_components.djconnect.persistence.dj_settings import ProfileDJSettingsRepository
        self.settings = ProfileDJSettingsRepository(self.service)
        self.manager._settings_repository = self.settings
        self.counter = 0

    async def asyncTearDown(self):
        await history_fixtures.SessionConversationHistoryTest.asyncTearDown(self)

    async def start(self, *, mood='energy', persona='home_dj', presence='balanced', locale='nl', history=True):
        from custom_components.djconnect.domain.profile.dj_settings import DJSettings
        self.counter += 1
        owner = 'opening-owner-'+str(self.counter)
        now = int(datetime.now(UTC).timestamp()*1000)
        await self.settings.async_accept_user_choice(owner,
            operation_id=operation(now, self.counter), binding='a'*64,
            patch=DJSettings(mood=mood, persona=persona, presence=presence).as_dict(),
            expected_defaults_revision=0, now_ms=now, authorize=lambda: True)
        return await self.manager.async_start(owner_profile_id=owner, locale=locale,
            history_enabled=history, inherit_settings=True)

    async def open(self, session):
        return await self.manager.async_open_session(owner_profile_id=session.owner_profile_id,
                                                     session_id=session.session_id)

    async def test_widget_observes_committed_persona_and_mood_without_playback(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from custom_components.djconnect.passive_session import SurfaceGrant, projection
        from custom_components.djconnect.surface_push_events import WidgetSignals
        from custom_components.djconnect.surface_push_registry import SurfaceRegistration
        from custom_components.djconnect.surface_push_service import SurfacePushService, _online_retained_widget_frame

        session = await self.start()
        await self.open(session)
        owner = session.owner_profile_id
        broadcast = session.broadcast
        grant = SurfaceGrant("grant", "binding", "generation", "phone", "widget", False, lambda: True, 4)
        broadcast.passive_grants[("phone", "widget")] = grant
        project = _online_retained_widget_frame(session, "phone", lambda: self.manager._active_by_profile[owner],
            lambda: True, lambda: self.fail("unexpected loss of v4 grant"), projection, False)
        admission = SimpleNamespace(is_current=lambda: True, online_widget_projection=project)
        row = SurfaceRegistration("r", "g", 1, "key", admission, {"platform": "ios"}, 100, "test",
                                  phase="registered", online_widget=True)
        registry = SimpleNamespace(_entries={"r": row}, journal=SimpleNamespace(now_ms=lambda: 1), signal_widget=AsyncMock())
        service = SurfacePushService(SimpleNamespace(), SimpleNamespace(), None)
        service.registry = registry
        service.spawn = asyncio.create_task
        signal = WidgetSignals(service, row, broadcast)
        async def cleanup():
            signal.stop()
        self.addAsyncCleanup(cleanup)
        original = broadcast.state.playback
        await self.manager.async_update_persona(owner_profile_id=owner, session_id=session.session_id, dj_persona="festival_dj")
        await signal.task
        self.assertEqual(project()["persona"], "festival_dj")
        self.assertEqual(registry.signal_widget.await_count, 1)
        await self.manager.async_update_mood(owner_profile_id=owner, session_id=session.session_id, selected_mood="chill")
        await signal.task
        self.assertEqual(project()["mood"]["value"], "chill")
        self.assertEqual(registry.signal_widget.await_count, 2)
        self.assertIs(broadcast.state.playback, original)

    async def test_watch_handoff_requires_original_retained_publication(self):
        deliveries = []
        self.manager._watch_moment_delivery = lambda event, verify: deliveries.append((event, verify))
        session = await self.start(persona='festival_dj')
        self.assertEqual(deliveries, [])
        moment = await self.open(session)
        self.assertIsNotNone(moment)
        self.assertIs(await self.open(session), moment)
        [(event, verify_current)] = deliveries
        self.assertEqual((event.session_id, event.moment_id, event.locale),
                         (session.session_id, moment.moment_id, "nl"))
        self.assertTrue(await verify_current())
        self.assertEqual(event.created_at_ms, int(datetime.fromisoformat(moment.created_at).timestamp() * 1000))
        self.assertEqual(event.expires_at_ms, event.created_at_ms + 300_000)
        self.assertFalse(await self.repo.async_has_committed_moment(
            event.owner_profile_id, event.session_id, event.moment_id, occurred_at="2000-01-01T00:00:00+00:00"
        ))
        for platform in ("ios", "macos", "watchos"):
            with self.subTest(platform=platform):
                target = f"djconnect-{platform}-ABCDEF123456"
                envelope = event.envelope(
                    ha_install_id="ha-test", ha_user_hash="a" * 64, device_id=target
                )
                self.assertEqual(set(envelope), {"version", "event_type", "event_id", "ha_install_id",
                                 "ha_user_hash", "device_id", "session_id", "moment_id",
                                 "created_at_ms", "expires_at_ms", "locale", "moment_title_kind", "dj_persona"})
                self.assertEqual(envelope["event_type"], "dj_moment_published")
                self.assertEqual(envelope["moment_title_kind"], "music_announcement")
                self.assertEqual(envelope["dj_persona"], "festival_dj")
                self.assertEqual(envelope["device_id"], target)
                self.assertEqual(envelope["event_id"], event.event_id)
                self.assertEqual(envelope["expires_at_ms"], event.expires_at_ms)
        for target in ("djconnect-raspberry-pi-ABCDEF123456", "djconnect-ios-short"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                event.envelope(ha_install_id="ha-test", ha_user_hash="a" * 64, device_id=target)
        self.assertFalse(await self.repo.async_has_committed_moment(
            'other-owner', event.session_id, event.moment_id
        ))
        self.assertFalse(await self.repo.async_has_committed_moment(
            event.owner_profile_id, event.session_id, 'other-moment'
        ))
        self.assertFalse(await self.repo.async_has_committed_moment(
            event.owner_profile_id, 'other-session', event.moment_id
        ))
        await self.service.async_in_transaction(lambda tx: tx.execute(
            "UPDATE djconnect_session_entries SET revoked_at=? WHERE session_id=? AND reference_id=?",
            (datetime.now(UTC).isoformat(), event.session_id, event.moment_id),
        ))
        self.assertIn(moment, session.broadcast.state.dj_moments)
        self.assertFalse(await verify_current())
        session.publish_moment(moment)
        self.assertEqual(len(deliveries), 1)
        await self.manager.async_end(owner_profile_id=session.owner_profile_id, session_id=session.session_id)
        self.assertFalse(await verify_current())
        private_session = await self.start(history=False)
        self.assertIsNotNone(await self.open(private_session))
        self.assertEqual(len(deliveries), 1)

    async def test_watch_handoff_does_not_renew_publication_deadline(self):
        from unittest.mock import patch

        deliveries = []
        self.manager._watch_moment_delivery = lambda event, verify: deliveries.append((event, verify))
        session = await self.start()
        moment = await self.open(session)
        [(event, verify_current)] = deliveries
        self.assertTrue(await verify_current())

        target = 'custom_components.djconnect.session_runtime.time.time_ns'
        with patch(target, return_value=event.expires_at_ms * 1_000_000):
            self.assertFalse(await verify_current())
            session.watch_moment_published(moment)
        with patch(target, return_value=(event.created_at_ms + 1_000) * 1_000_000):
            session.watch_moment_published(moment)
        self.assertEqual(len(deliveries), 1)

        from custom_components.djconnect import session_runtime
        captured = session.broadcast._moment_delivery_boundaries[event.moment_id]
        with patch.object(session_runtime.time, "monotonic", return_value=captured.published_monotonic + 300):
            self.assertFalse(await verify_current())

    async def test_watch_handoff_rechecks_runtime_after_storage_verification(self):
        from unittest.mock import patch

        deliveries = []
        self.manager._watch_moment_delivery = lambda _, verify: deliveries.append(verify)
        session = await self.start()
        self.assertIsNotNone(await self.open(session))
        [verify_current] = deliveries
        read = self.repo.async_has_committed_moment

        async def read_then_end(owner, session_id, moment_id, *, occurred_at):
            self.assertTrue(await read(owner, session_id, moment_id, occurred_at=occurred_at))
            await self.manager.async_end(owner_profile_id=owner, session_id=session_id)
            return True

        with patch.object(self.repo, 'async_has_committed_moment', side_effect=read_then_end):
            self.assertFalse(await verify_current())

    async def test_watch_handoff_signs_only_while_original_is_retained(self):
        from hashlib import sha256
        import json
        import time

        deliveries = []
        self.manager._watch_moment_delivery = lambda event, verify: deliveries.append((event, verify))
        session = await self.start()
        self.assertIsNotNone(await self.open(session))
        [(event, verify_current)] = deliveries
        installed = dict(ha_install_id="original-ha", ha_user_hash="a" * 64,
                         device_id="djconnect-ios-ABCDEF123456")
        deadline = time.time_ns() // 1_000_000 + 3000
        encoded = json.dumps(event.envelope(**installed), sort_keys=True, separators=(",", ":")).encode()
        expected = ["DJC-MOMENT-CORE-PUBLICATION-V1", "test-core", sha256(encoded).hexdigest(),
                    "b" * 43, "send", deadline]

        async def sign(payload):
            self.assertEqual(json.loads(payload), expected)
            return b"s" * 64

        async def sign_then_end(payload):
            await sign(payload)
            await self.manager.async_end(owner_profile_id=session.owner_profile_id, session_id=session.session_id)
            return b"s" * 64

        arguments = dict(audience="test-core", challenge="b" * 43, action="send",
                         deadline_ms=deadline, verify_current=verify_current, **installed)
        self.assertEqual(await event.sign_core_challenge(**arguments, sign=sign), b"s" * 64)
        with self.assertRaises(PermissionError):
            await event.sign_core_challenge(**arguments, sign=sign_then_end)

    async def test_app_moment_requires_exact_receipt_before_claiming_acceptance(self):
        import json
        from types import SimpleNamespace
        from custom_components.djconnect.moment_app_relay import _moment_outcome

        from custom_components.djconnect.session_runtime import WatchMomentPublication
        publication = WatchMomentPublication("owner", "session", "moment", "original", 1000, 9000, "nl")
        valid = dict(version="djc-watch-moment/1", event_id="original", state="provider_accepted",
                     provider_status=200, transport_expires_at_ms=9000, retry_at_ms=None)
        for status, raw, expected in (
            (200, json.dumps(valid), ("provider_accepted", 200)),
            (200, json.dumps(valid | dict(state="provider_rejected", provider_status=410)), ("provider_rejected", 410)),
            (202, json.dumps(valid), ("unknown", None)),
            (200, json.dumps(valid | dict(event_id="another")), ("unknown", None)),
            (200, json.dumps(valid | dict(transport_expires_at_ms=9001)), ("unknown", None)),
            (200, json.dumps(valid | dict(transport_expires_at_ms=1000)), ("unknown", None)),
            (200, json.dumps(valid | dict(state="retryable", provider_status=429, retry_at_ms=4000)), ("unknown", None)),
            (202, json.dumps(valid | dict(state="retryable", provider_status=410, retry_at_ms=4000)), ("unknown", None)),
            (202, json.dumps(valid | dict(state="retryable", provider_status=503, retry_at_ms=9000)), ("unknown", None)),
            (200, json.dumps(valid)[:-1] + ', "provider_status":200}', ("unknown", None)),
            (200, " " * 8192 + json.dumps(valid), ("unknown", None)),
        ):
            async def chunks(size):
                for offset in range(0, len(raw), size):
                    yield raw[offset:offset + size].encode()
            response = SimpleNamespace(status=status, content_type="application/json",
                                       content=SimpleNamespace(iter_chunked=chunks))
            self.assertEqual(await _moment_outcome(response, publication, publication.expires_at_ms), (*expected, None))

    async def test_app_moment_retries_only_the_same_proven_rejection_with_live_consent(self):
        import json
        import time
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from custom_components.djconnect.moment_app_relay import AppMomentRelay
        from custom_components.djconnect.session_runtime import WatchMomentPublication

        now = time.time_ns() // 1_000_000
        publication = WatchMomentPublication("owner", "session", "moment", "original", now - 1000, now + 9000, "nl")
        pending = SimpleNamespace(transport=("https://relay.example", "install", "test"), event={"event_id": "original"},
                                  platform="ios", publication=publication)
        relay = AppMomentRelay(SimpleNamespace(data={}))

        class Reply:
            content_type = "application/json"

            def __init__(inner, index):
                inner.index = index
                inner.status = 202 if index == 0 else 200
                inner.content = inner

            async def __aenter__(inner):
                return inner

            async def __aexit__(inner, *_error):
                return None

            async def iter_chunked(inner, _size):
                retry = inner.index == 0
                yield json.dumps(dict(version="djc-watch-moment/1", event_id="original",
                    state="retryable" if retry else "provider_accepted",
                    provider_status=503 if retry else 200, retry_at_ms=now if retry else None,
                    transport_expires_at_ms=now + (8000 if retry or not extend else 8500))).encode()

        for consent, extend, result in ((True, False, "provider_accepted"), (False, False, "provider_rejected"),
                                        (True, True, "unknown")):
            calls = []
            pending.verify_original = AsyncMock(side_effect=[True, consent])

            def post(url, **options):
                calls.append((url, options["json"]))
                return Reply(len(calls) - 1)

            with (patch.object(relay, "_recipient_is_current", return_value=True),
                  patch("custom_components.djconnect.moment_app_relay.async_get_clientsession",
                        return_value=SimpleNamespace(post=post)),
                  patch("custom_components.djconnect.moment_app_relay.log_push_evidence") as evidence):
                await relay._send("digest", pending, object())
            self.assertEqual(len(calls), 2 if consent else 1)
            self.assertTrue(all(event is pending.event for _, event in calls))
            self.assertEqual(evidence.call_args.args[3], result)

    async def test_app_moment_relay_sends_and_rechecks_the_exact_paired_recipient(self):
        import base64
        from hashlib import sha256
        import json
        from types import SimpleNamespace
        import time
        from unittest.mock import patch
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        from custom_components.djconnect.domain.device.models import Device, DevicePairingState
        from custom_components.djconnect.domain.profile.models import Profile
        from custom_components.djconnect.domain.storage import STORE_KEY
        from custom_components.djconnect.moment_app_relay import AppMomentRelay
        from custom_components.djconnect.moment_app_proof_http import (
            AppMomentProducerAuthority, AppMomentProducerEnrollment, AppMomentProofView, CALLBACK_DOMAIN,
        )

        profile = Profile("opening-owner-" + str(self.counter + 1), "Session owner")
        device_id = "djconnect-ios-ABCDEF123456"
        device = Device(device_id, "ios", linked_profile_id=profile.profile_id,
                        pairing_state=DevicePairingState.PAIRED, binding_generation="a" * 32)
        devices = {device_id: device}
        storage = SimpleNamespace(household=SimpleNamespace(devices=devices),
            resolver=lambda: SimpleNamespace(resolve_bound_device=lambda _: profile))
        entry = SimpleNamespace(entry_id="entry", data={}, options={
            "ha_install_id": "original-ha", "djconnect_install_token": "djci_" + "a" * 43})
        runtime = SimpleNamespace(entry=entry, pairing_device_id=device_id)
        tasks = []
        hass = SimpleNamespace(data={"djconnect": {"entry": runtime, STORE_KEY: storage}},
            async_create_task=lambda coroutine: tasks.append(asyncio.create_task(coroutine)))
        relay = AppMomentRelay(hass)
        calls = []

        async def sign(transcript):
            self.assertIn(b"DJC-MOMENT-CORE-PUBLICATION-V1", transcript)
            return b"s" * 64

        callback_key = ec.generate_private_key(ec.SECP256R1())
        spki = callback_key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        enrollment = AppMomentProducerEnrollment(
            "entry", "original-ha", "https://api.djconnect.dev", "test-core", 1,
            time.time_ns() // 1_000_000 + 60000,
            sha256(entry.options["djconnect_install_token"].encode()).hexdigest(), spki, sign,
        )
        authority = AppMomentProducerAuthority((enrollment,))
        hass.data["djconnect"].update(app_moment_relay=relay, app_moment_producer_authority=authority)
        self.manager._watch_moment_delivery = relay.publish
        view = AppMomentProofView(hass)

        async def callback(event, challenge, *, valid=True):
            raw = json.dumps({"event": event, "challenge": challenge, "action": "send",
                              "deadline_ms": time.time_ns() // 1_000_000 + 3000, "generation": 1}).encode()
            der = callback_key.sign(CALLBACK_DOMAIN + raw, ec.ECDSA(hashes.SHA256()))
            r, s = utils.decode_dss_signature(der)
            encoded = base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode().rstrip("=")
            async def chunks(_size):
                yield raw if valid else raw + b" "
            return await view.post(SimpleNamespace(raw_path=view.url, content_length=len(raw),
                headers={"Content-Type": "application/json", "X-DJConnect-Moment-Callback": encoded},
                content=SimpleNamespace(iter_chunked=chunks)))

        class RelayReply:
            async def __aenter__(inner):
                event = calls[-1][1]["json"]
                accepted = await callback(event, "b" * 43)
                self.assertEqual(accepted.status, 200)
                self.assertEqual(base64.urlsafe_b64decode(json.loads(accepted.body)["signature"] + "=="), b"s" * 64)
                self.assertEqual((await callback(event, "c" * 43, valid=False)).status, 403)
                devices[device_id] = replace(device, binding_generation="b" * 32)
                self.assertEqual((await callback(event, "d" * 43)).status, 403)

            async def __aexit__(inner, *_error):
                return None

        def post(url, **kwargs):
            calls.append((url, kwargs))
            return RelayReply()

        def json_response(value, *, headers, status=200):
            return SimpleNamespace(status=status, headers=headers, body=json.dumps(value).encode())

        with (self.assertLogs("custom_components.djconnect.moment_app_relay", "DEBUG") as logs,
              patch("custom_components.djconnect.moment_app_relay.async_get_clientsession",
                    return_value=SimpleNamespace(post=post)),
              patch("custom_components.djconnect.moment_app_proof_http.web",
                    SimpleNamespace(json_response=json_response))):
            session = await self.start()
            self.assertIsNotNone(await self.open(session))
            await asyncio.gather(*tasks)
        self.assertIn("channel=moments route=relay_ios state=unknown provider_status=None", logs.output[-1])
        self.assertNotIn(device_id, repr(logs.output))
        [(route, options)] = calls
        self.assertEqual(route, "https://api.djconnect.dev/v1/push/moments/ios")
        self.assertFalse(options["allow_redirects"])
        self.assertEqual(options["json"]["device_id"], device_id)
        self.assertEqual(relay.pending, {})

    async def test_app_moment_assignment_rotates_without_reviving_an_old_producer(self):
        import base64
        from hashlib import sha256
        import json
        from pathlib import Path
        import tempfile
        import time
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        from custom_components.djconnect.moment_app_producer_runtime import select_app_moment_producer_authority

        core, callback = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
        der = core.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        spki = callback.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        fingerprint = sha256(b"original-installation-credential").hexdigest()
        deadline = time.time_ns() // 1_000_000 + 60000
        row = {"entry_id": "entry", "installation": "installation", "api_origin": "https://api.djconnect.dev",
               "audience": "test-core", "generation": 1, "expires_at_ms": deadline,
               "credential_fingerprint": fingerprint, "core_signing_key_der_b64": base64.b64encode(der).decode(),
               "callback_public_spki_b64": base64.b64encode(spki).decode()}
        peer_row = {**row, "entry_id": "peer", "installation": "peer-installation"}
        async def execute(function, *parameters):
            return function(*parameters)
        hass = SimpleNamespace(data={}, async_add_executor_job=execute, is_stopping=False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "producers.json"

            def replace_assignment(*producers):
                next_file = path.with_suffix(".new")
                next_file.write_text(json.dumps({"purpose": "app-moment-core-producers-v1", "producers": producers}))
                next_file.chmod(0o600)
                next_file.replace(path)

            replace_assignment(row, peer_row)
            timer = Mock()
            with (
                patch.dict("os.environ", {"DJCONNECT_APP_MOMENT_PRODUCERS_FILE": str(path)}),
                patch.dict("sys.modules", {"homeassistant.helpers.event": SimpleNamespace(async_track_time_interval=timer)}),
            ):
                path.chmod(0o644)
                await select_app_moment_producer_authority(hass)
                domain = hass.data["djconnect"]
                key = "app_moment_producer_authority"
                self.assertNotIn(key, domain)
                timer.assert_called_once()
                refresh = timer.call_args.args[1]
                path.chmod(0o600)
                await refresh(None)
                original = domain[key]
                replace_assignment(row, peer_row)
                await refresh(None)
                self.assertIs(original, domain[key])

                def current(producer):
                    return domain[key].current_enrollment(
                        producer["entry_id"], producer["installation"], producer["api_origin"], fingerprint,
                    )

                peer = current(peer_row)
                self.assertIsNotNone(peer)
                second = {**row, "generation": 2}
                replace_assignment(second, peer_row)
                await refresh(None)
                self.assertIsNot(original, domain[key])
                self.assertEqual(current(row).generation, 2)
                self.assertIs(current(peer_row), peer)

                expired = {**row, "generation": 3, "expires_at_ms": deadline - 120000}
                replace_assignment(expired, peer_row)
                await refresh(None)
                self.assertIsNone(current(row))
                self.assertIs(current(peer_row), peer)

                for retired in (row, second, {**expired, "expires_at_ms": deadline}):
                    replace_assignment(retired, peer_row)
                    await refresh(None)
                    self.assertIsNone(current(row))
                    self.assertIs(current(peer_row), peer)

                fourth = {**row, "generation": 4}
                replace_assignment(fourth, peer_row)
                await refresh(None)
                self.assertEqual(current(row).generation, 4)
                replace_assignment(peer_row)
                await refresh(None)
                self.assertIsNone(current(row))
                self.assertIs(current(peer_row), peer)
                replace_assignment(fourth, peer_row)
                await refresh(None)
                self.assertIsNone(current(row))
                self.assertIs(current(peer_row), peer)

                replace_assignment({**expired, "callback_public_spki_b64": "invalid"}, peer_row)
                await refresh(None)
                self.assertNotIn(key, domain)
                replace_assignment(peer_row)
                await refresh(None)
                self.assertNotIn(key, domain)
                replace_assignment({**row, "generation": 5}, {**peer_row, "generation": 2})
                await refresh(None)
                authority = domain[key]
        self.assertEqual(authority.current_enrollment("entry", "installation", row["api_origin"], fingerprint).generation, 5)
        self.assertIsNone(authority.current_enrollment("entry", "installation", row["api_origin"], "a" * 64))
        enrollment = authority.current_enrollment("entry", "installation", row["api_origin"], fingerprint)
        signature = await enrollment.sign(b"original-proof")
        core.public_key().verify(utils.encode_dss_signature(
            int.from_bytes(signature[:32]), int.from_bytes(signature[32:]),
        ), b"original-proof", ec.ECDSA(hashes.SHA256()))

    async def test_all_start_choices_are_confirmed_localized_retained_and_reopened_once(self):
        from custom_components.djconnect.session_opening import COPY, MOODS, PERSONAS, PRESENCES
        for locale in COPY:
            if locale != next(iter(COPY)):
                # Each language is a fresh household fixture: do not bypass the
                # real global limit on unexpired settings-operation receipts.
                await self.asyncTearDown()
                await self.asyncSetUp()
            for mood in MOODS:
                for persona in PERSONAS:
                    for presence in PRESENCES:
                        with self.subTest(locale=locale, mood=mood, persona=persona, presence=presence):
                            session = await self.start(mood=mood, persona=persona, presence=presence, locale=locale)
                            moment = await self.open(session)
                            self.assertIsNotNone(moment)
                            self.assertIs(await self.open(session), moment)
                            self.assertEqual(len(session.broadcast.state.dj_moments), 1)
                            self.assertEqual(session.broadcast.state.dj_moments[0].moment_id, moment.moment_id)
                            values = session.opening_context.values()
                            for key in ('mood', 'persona', 'presence', 'mood_meaning', 'persona_meaning', 'presence_meaning'):
                                self.assertIn(values[key], moment.content)
                            self.assertEqual(moment.as_dict()['type'], 'session')
                            self.assertEqual(moment.as_dict()['generation_metadata']['start_presence'], presence)
                            self.assertEqual(moment.actions, ())
                            native = session.broadcast.native_delivery()['admissions']
                            self.assertEqual(native[0]['qualification'], 'qualified')
                            self.assertTrue(native[0]['active_flow_display_allowed'])
                            await self.manager.async_end(owner_profile_id=session.owner_profile_id,
                                                         session_id=session.session_id)
                            page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
                            retained = [e for e in page['entries'] if e['kind'] == 'dj_moment']
                            self.assertEqual(len(retained), 1)
                            self.assertEqual(retained[0]['text'], moment.content)
                            self.assertEqual(retained[0]['generation_metadata']['start_mood'], mood)
        await self.service.async_close()
        await self.service.async_initialize()
        page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
        self.assertEqual(next(e['text'] for e in page['entries'] if e['kind'] == 'dj_moment'), moment.content)

    async def test_concurrent_start_and_retries_use_one_expression_outside_lock(self):
        session = await self.start()
        briefs = importlib.import_module('custom_components.djconnect.narration_brief')
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def provider(brief, guard):
            self.assertFalse(self.manager._lock.locked())
            self.assertFalse(session.allows_proactive())
            guard()
            calls.append(brief)
            entered.set()
            await release.wait()
            frame = ('Welkom! Als {persona} ben ik je warme gezelschap. Met {mood} vertel ik vlot en levendig. '
                     'Bij {presence} wissel ik bijdragen af met ruimte voor de muziek. Veel luisterplezier!')
            return briefs.NarratedText(brief.render(frame), frame)
        self.manager.connect_narration(session.owner_profile_id, session.session_id, provider, lambda: None)
        tasks = [asyncio.create_task(self.open(session)) for _ in range(12)]
        await asyncio.wait_for(entered.wait(), 2)
        with self.assertRaises(self.runtime.ActiveSessionExistsError):
            await self.manager.async_start(owner_profile_id=session.owner_profile_id)
        tasks[0].cancel()
        with self.assertRaises(asyncio.CancelledError):
            await tasks[0]
        release.set()
        moments = await asyncio.gather(*tasks[1:])
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(m is moments[0] for m in moments))
        self.assertEqual(moments[0].content, briefs.qualify_runtime_moment(moments[0], locale='nl').render(moments[0].narration_acceptance.frame))
        self.assertNotIn(session.owner_profile_id, calls[0].prompt())
        self.assertNotIn(session.session_id, calls[0].prompt())
        self.assertIn('all three confirmed start choices', calls[0].prompt())
        self.assertEqual(len(session.broadcast.state.dj_moments), 1)
        page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
        self.assertEqual(sum(e['kind'] == 'dj_moment' for e in page['entries']), 1)

    async def test_inflight_setting_change_keeps_start_snapshot_and_disallows_automatic_speech(self):
        session = await self.start(presence='presenter')
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(brief, guard):
            entered.set()
            await release.wait()
            return brief.seed
        self.manager.connect_narration(session.owner_profile_id, session.session_id, provider, lambda: None)
        task = asyncio.create_task(self.open(session))
        await asyncio.wait_for(entered.wait(), 2)
        await self.manager.async_update_mood(owner_profile_id=session.owner_profile_id,
            session_id=session.session_id, selected_mood='chill')
        await self.manager.async_update_presence(owner_profile_id=session.owner_profile_id,
            session_id=session.session_id, selected_presence='music_only')
        release.set()
        moment = await task
        self.assertEqual(moment.content, session.opening_context.seed())
        self.assertEqual(moment.presentation_intent.source_session_mood, 'energy')
        self.assertEqual(dict(moment.generation_metadata)['start_presence'], 'presenter')
        current = self.manager.current_active(session.owner_profile_id)
        from custom_components.djconnect.session_speech import moment_projection
        self.assertFalse(moment_projection(current.broadcast, moment, autoplay=True)['autoplay_eligible'])
        await self.manager.async_end(owner_profile_id=session.owner_profile_id, session_id=session.session_id)
        page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
        self.assertEqual(next(e['text'] for e in page['entries'] if e['kind'] == 'dj_moment'), moment.content)

    async def test_music_only_has_manual_replay_but_no_automatic_client_or_speaker_work(self):
        from unittest.mock import patch
        from custom_components.djconnect import speaker_delivery
        from custom_components.djconnect.session_speech import moment_projection
        session = await self.start(presence='music_only')
        moment = await self.open(session)
        descriptor = moment_projection(session.broadcast, moment, autoplay=True)
        self.assertTrue(descriptor['manual_allowed'])
        self.assertFalse(descriptor['autoplay_eligible'])
        from types import SimpleNamespace
        hass = SimpleNamespace(async_create_task=lambda *args: self.fail('Music-only scheduled speech'))
        with (patch.object(speaker_delivery, 'output_policy', side_effect=AssertionError('Music-only accessed speaker')),
                patch.object(self.runtime, 'session_runtime_manager', return_value=self.manager)):
            speaker_delivery.connect_automatic(hass, None, session, {}, {})
            session.broadcast.owner_moment_speech_delivery(moment)

    async def test_end_and_owner_revocation_during_generation_never_publish(self):
        for change in ('end', 'owner'):
            session = await self.start()
            entered, release = asyncio.Event(), asyncio.Event()
            valid = [True]
            def authorize():
                if not valid[0]:
                    raise PermissionError('withdrawn')
            async def provider(brief, guard):
                entered.set()
                await release.wait()
                return brief.seed
            self.manager.connect_narration(session.owner_profile_id, session.session_id, provider, authorize)
            task = asyncio.create_task(self.open(session))
            await asyncio.wait_for(entered.wait(), 2)
            if change == 'end':
                await self.manager.async_end(owner_profile_id=session.owner_profile_id, session_id=session.session_id)
            else:
                valid[0] = False
            release.set()
            self.assertIsNone(await task)
            page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
            self.assertFalse(any(e['kind'] == 'dj_moment' for e in page['entries']))

    async def test_real_sql_failure_cannot_leave_a_live_only_welcome(self):
        from custom_components.djconnect.persistence.service import PersistenceError
        session = await self.start()
        calls = []
        async def provider(brief, guard):
            calls.append(brief)
            return brief.seed
        self.manager.connect_narration(session.owner_profile_id, session.session_id, provider, lambda: None)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER reject_opening BEFORE INSERT ON djconnect_session_entries "
                       "WHEN NEW.kind='dj_moment' BEGIN SELECT RAISE(ABORT,'synthetic opening failure'); END")
        with self.assertRaises(PersistenceError):
            await self.open(session)
        self.assertEqual(session.broadcast.state.dj_moments, ())
        self.assertEqual(session.moment_engine.moments, ())
        record = await self.repo.async_session_record(session.session_id)
        self.assertEqual(record['summary']['moments_published']['value'], 0)
        page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
        self.assertFalse(any(e['kind'] == 'dj_moment' for e in page['entries']))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('DROP TRIGGER reject_opening')
        accepted = await self.open(session)
        self.assertIsNotNone(accepted)
        self.assertIs(await self.open(session), accepted)
        self.assertEqual(len(calls), 1)
        page = await self.queries.async_timeline_page(session.owner_profile_id, session.session_id)
        self.assertEqual(sum(e['kind'] == 'dj_moment' for e in page['entries']), 1)

    async def test_settings_changed_before_opening_cannot_replace_original_persona(self):
        session = await self.start()
        await self.manager.async_update_persona(owner_profile_id=session.owner_profile_id,
            session_id=session.session_id, dj_persona=self.runtime.DJPersona.RADIO_DJ)
        await self.manager.async_update_mood(owner_profile_id=session.owner_profile_id,
            session_id=session.session_id, selected_mood='party')
        moment = await self.open(session)
        self.assertIsNotNone(moment)
        self.assertIn('Home DJ', moment.content)
        self.assertEqual(moment.presentation_intent.dj_persona, self.runtime.DJPersona.HOME_DJ)
        self.assertEqual(moment.presentation_intent.source_session_mood, 'energy')

    async def test_history_opt_out_does_not_store_welcome_and_tampering_is_denied(self):
        session = await self.start(history=False)
        moment = await self.open(session)
        self.assertIsNotNone(moment)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM djconnect_session_entries WHERE session_id=?',
                                       (session.session_id,)).fetchone()[0], 0)
        forged = replace(moment, content='I have started your favourite recording.')
        self.assertFalse(await self.manager._async_persist_moment(session, forged))
        from custom_components.djconnect.session_opening import admitted_opening
        self.assertFalse(admitted_opening(forged))
        self.assertFalse(admitted_opening(replace(moment, session_opening=replace(moment.session_opening, mood='party'))))
