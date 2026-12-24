"""Private Watch recipient, Core transcript and consent ordering on a real pair journal."""
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_native_pair_enrollment as enrollment
from tests import test_push_channel_status as status_fixture

from custom_components.djconnect.direct_rich_pair import capture_committed_watch_moment_pair
from custom_components.djconnect.moment_app_relay import AppMomentRelay
from custom_components.djconnect.push_evidence import PushOutcome
from custom_components.djconnect.session_runtime import WatchMomentPublication
from custom_components.djconnect.surface_pair_journal import schedule_pair_registration
from custom_components.djconnect.watch_moment_owner import (
    WATCH_MOMENT_OWNER,
    WATCH_PUBLICATION_AUDIENCE,
    WatchMomentAuthority,
    WatchMomentEvidence,
    WatchMomentOwner,
    WatchPreferenceEnrollment,
    _now_ms,
    _scope,
)
from custom_components.djconnect.watch_preference_client import EnrolledWatchReceiver, WatchPreferenceIntent

_DEVICE = "djconnect-watchos-ABCDEF123458"
_B64_CHALLENGE = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")


class SyntheticWatchOwnerAuthority(WatchMomentAuthority):
    """Test adapter only; nothing is mounted or sent to real HA/API/APNs."""

    def __init__(self):
        self.evidence = None
        self.preference = None
        self.claims = set()
        self.offered = []
        self.signed = []
        self.dispatches = []
        self.provider_effects = 0
        self.deadline_ms = None
        self.challenge_overrides = {}
        self.receipt_overrides = {}
        self.signature_started = None
        self.signature_release = None
        self.dispatch_started = None
        self.dispatch_release = None
        self.intent = None
        self.frames = []
        self.preference_commands = []
        self.claim_active = True

    def current_evidence(self, scope):
        return self.evidence

    def preference_enrollment(self, scope):
        return self.preference

    async def claim_once(self, preference_coordinate, event_id, expires_at_ms):
        claim = preference_coordinate, event_id
        if not self.claim_active or claim in self.claims:
            return False
        self.claims.add(claim)
        return True

    async def challenge(self, event):
        self.offered.append(event)
        self.deadline_ms = _now_ms() + 4_000
        challenge = base64.urlsafe_b64encode(bytes(range(len(self.offered)-1, len(self.offered)+31))).decode().rstrip("=")
        return {"version": "djc-watch-moment/1", "audience": WATCH_PUBLICATION_AUDIENCE,
                "challenge": challenge, "deadline_ms": self.deadline_ms,
                "event_sha256": hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                **self.challenge_overrides}

    async def dispatch(self, command):
        self.dispatches.append(command)
        if self.dispatch_started is not None:
            self.dispatch_started.set()
            await self.dispatch_release.wait()
        self.provider_effects += 1
        return {"version": "djc-watch-moment/1", "event_id": command["event"]["event_id"],
                "state": "provider_accepted", "provider_status": 200,
                "transport_expires_at_ms": self.deadline_ms,
                "retry_at_ms": None, **self.receipt_overrides}

    async def sign_publication(self, receiver, transcript):
        self.signed.append((receiver, transcript))
        if self.signature_started is not None:
            self.signature_started.set()
            await self.signature_release.wait()
        return bytes(range(64))

    async def stage_preference(self, scope, enrollment, intent):
        self.intent = intent
        return True

    def preference_is_current(self, enrollment, intent):
        return self.intent is intent

    async def sign_preference(self, receiver, frame):
        self.frames.append((receiver, frame))
        return bytes(range(64))

    async def post_preference(self, receiver, body, signature):
        command = json.loads(body)
        self.preference_commands.append((receiver, command, signature))
        return {"revision": command["expected_version"] + 1, "operation": command["operation"],
                "enabled": int(command["enabled"]), "sealed": 0, "incarnation": receiver.incarnation}


class WatchMomentOwnerTests(unittest.IsolatedAsyncioTestCase):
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
    _bind = status_fixture.PushChannelStatusTests._bind
    _get = status_fixture.PushChannelStatusTests._get
    _database_snapshot = status_fixture.PushChannelStatusTests._database_snapshot

    async def asyncSetUp(self):
        await enrollment.NativePairEnrollmentTests.asyncSetUp(self)
        self.watch_entry = SimpleNamespace(entry_id="watch-entry", disabled_by=None,
            options={"ha_install_id": "SYNTHETIC-watch-installation"}, state=SimpleNamespace(value="loaded"),
            data={"device_id": _DEVICE, "client_type": "watchos", "device_token": "SYNTHETIC-watch-bearer"})
        self.watch_runtime = enrollment.fixtures.Runtime()
        self.watch_runtime.entry = self.watch_entry
        self.watch_runtime.device_token = self.watch_entry.data["device_token"]
        self.watch_runtime.pairing_device_id = _DEVICE
        self.watch_runtime.surface_registration_retirement = enrollment.fixtures.PairingRetirement()
        self.watch_runtime.push_status = {_DEVICE + "|watchos": {
            "push_registered": True, "push_environment": "development", "registration_id": "SYNTHETIC-watch-apns",
        }}
        entries = [self.entry, self.watch_entry]
        self.hass.config_entries.async_entries = lambda _: entries
        self.domain[self.watch_entry.entry_id] = self.watch_runtime
        schedule_pair_registration(self.hass, self.watch_runtime)
        while self.watch_runtime.surface_pair_registration.tasks:
            await asyncio.gather(*tuple(self.watch_runtime.surface_pair_registration.tasks))
        store = self._bind([(self.runtime.pairing_device_id, "ios"), (_DEVICE, "watchos")])
        for device_id, device in store.household.devices.items():
            device.device_id = device_id
        self.path.write_text(json.dumps({"data": {"entries": [
            {"entry_id": item.entry_id, "domain": "djconnect", "data": item.data, "options": item.options}
            for item in entries
        ]}}))
        self.watch_headers = {"Authorization": "Bearer " + self.watch_runtime.device_token,
                            "X-DJConnect-Device-ID": _DEVICE, "X-DJConnect-Client-Type": "watchos"}
        self.authority = SyntheticWatchOwnerAuthority()
        self.owner = WatchMomentOwner(self.hass, self.authority)
        self.relay = AppMomentRelay(self.hass)
        self.domain["app_moment_relay"] = self.relay
        self.original = self.event("event-alpha")
        pair = self._pair()
        try:
            self.scope = _scope(pair)[0]
            self.assertEqual(self.scope.apns_environment, "sandbox")
        finally:
            pair.retire()
        receiver = EnrolledWatchReceiver("watch-lifecycle", self.scope.installation,
                                         "receiver", "incarnation", 3, "a" * 64)
        self.evidence = WatchMomentEvidence(self.scope, receiver, "b" * 64, "c" * 64, "d" * 64, "e" * 64,
            1, "ON-original", "f" * 64, self.original.created_at_ms - 1, True, False, _now_ms() + 20_000)
        self.authority.evidence = self.evidence
        self.authority.preference = WatchPreferenceEnrollment(self.scope, receiver, 1, False, _now_ms() + 20_000)

    def _pair(self):
        return capture_committed_watch_moment_pair(self.hass, self.watch_runtime, _DEVICE)

    def event(self, identity):
        now_ms = _now_ms()
        return WatchMomentPublication("SYNTHETIC-only-owner", "session", "moment",
                                      identity, now_ms, now_ms + 100_000, "nl-NL")

    async def _verified(self):
        return True

    async def _send(self, event=None):
        return await self.owner.send_once(self.watch_runtime, _DEVICE, event or self.original, self._verified)

    async def _moment_channel(self, headers=None):
        response, body = await self._get(self.watch_headers if headers is None else headers)
        self.assertEqual(response, 200)
        return body["channels"][1]

    def _intent(self, enabled, expected_version=1):
        return WatchPreferenceIntent("switch-on" if enabled else "switch-off",
                                     expected_version, enabled, _now_ms() // 1000 + 20)

    async def test_real_authenticated_status_only_reports_exact_current_watch_ack(self):
        before = await self._database_snapshot()
        self.assertEqual((await self._moment_channel())["state"], "unsupported")
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.evidence = None
        self.assertEqual((await self._moment_channel())["state"], "unknown")
        self.authority.evidence = self.evidence
        self.assertEqual(await self._moment_channel(),
                         {"channel": "moments", "state": "eligible", "first_missing_evidence": None})
        self.assertEqual((await self._moment_channel(self.headers))["state"], "unknown")
        self.authority.evidence = replace(self.evidence, enabled=False)
        self.assertEqual((await self._moment_channel())["state"], "consent_off")
        self.authority.evidence = replace(self.evidence, sealed=True)
        self.assertEqual((await self._moment_channel())["state"], "unknown")
        self.authority.evidence = replace(self.evidence, expires_at_ms=_now_ms() - 1)
        self.assertEqual((await self._moment_channel())["state"], "unknown")
        self.assertEqual(await self._database_snapshot(), before)
        self.assertFalse(self.calls)
        self.assertFalse(self.authority.offered)
        self.assertFalse(self.authority.preference_commands)

    async def test_profile_broadcast_reaches_each_exact_apple_pair_despite_unfinished_pairing(self):
        from custom_components.djconnect.domain.storage import STORE_KEY
        from custom_components.djconnect.native_pair_enrollment import KEY

        profile = self.original.owner_profile_id
        devices = self.domain[STORE_KEY].household.devices
        targets = {self.runtime.pairing_device_id: "ios", _DEVICE: "watchos"}
        for suffix, kind, owner in (
            ("IPADMINI0001", "ios", profile),
            ("IPADPRO00002", "ios", profile),
            ("MACBOOK00001", "macos", profile),
            ("MACMINI00001", "macos", profile),
            ("OTHERUSER001", "ios", "another-profile"),
            ("MOMENTSOPT00", "ios", profile),
        ):
            identifier = f"djconnect-{kind}-{suffix}"
            entry = SimpleNamespace(entry_id=identifier, data={"device_id": identifier}, options={})
            self.domain[identifier] = SimpleNamespace(entry=entry)
            devices[identifier] = SimpleNamespace(device_id=identifier, client_type=kind, linked_profile_id=owner)
            if owner == profile and suffix != "MOMENTSOPT00":
                targets[identifier] = kind
        pending = SimpleNamespace(entry_id="unfinished", data={"device_id": "djconnect-123456"}, options={})
        self.domain[pending.entry_id] = SimpleNamespace(entry=pending)
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        service = self.domain[KEY]
        attempts = []
        tasks = []

        async def consent(_runtime, device_id, channel):
            self.assertEqual(channel, "dj_moments_v1")
            return not device_id.endswith("MOMENTSOPT00")

        async def restore(*_):
            pass

        async def send(_runtime, device_id, event, verify, *, client_type):
            self.assertIs(event, self.original)
            self.assertTrue(await verify())
            attempts.append((device_id, client_type))
            return {"state": PushOutcome.PROVIDER_ACCEPTED, "provider_status": 200}

        async def send_watch(_runtime, device_id, event, verify):
            await send(_runtime, device_id, event, verify, client_type="watchos")
            return PushOutcome.PROVIDER_ACCEPTED, 200

        service._ordinary_alert_consent = SimpleNamespace(has_channel_claim=consent)
        service._paired_transport = SimpleNamespace(restore_committed_alert_recipient=restore)
        service._portable_moments = SimpleNamespace(send_once=send)
        self.hass.async_create_task = lambda work: tasks.append(asyncio.create_task(work))
        with patch.object(self.owner, "send_once", side_effect=send_watch):
            self.relay.publish(self.original, self._verified)
            self.relay.publish(self.original, self._verified)
            await asyncio.gather(*tasks)
        self.assertCountEqual(attempts, list(targets.items()))

    async def test_declined_task_does_not_reserve_alert_slots_or_hide_other_recipients(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        attempts = []
        def reject(work):
            attempts.append(work)
            raise RuntimeError("scheduler unavailable")
        self.hass.async_create_task = reject
        with self.assertLogs("custom_components.djconnect.moment_app_relay", "DEBUG") as evidence:
            self.relay.publish(self.original, self._verified)
        self.assertFalse(self.relay._ordinary_pending)
        self.assertFalse(self.relay._watch_pending)
        self.assertFalse(self.relay.pending)
        self.assertFalse(self.authority.dispatches)
        self.assertEqual(len(attempts), 2)
        self.assertIn("route=ordinary_ios state=withheld", repr(evidence.output))
        self.assertTrue(all(coro.cr_frame is None for coro in attempts))
        self.assertIn("route=watch_moment_owned state=withheld", repr(evidence.output))
        self.assertNotIn("scheduler unavailable", repr(evidence.output))

    async def test_committed_event_uses_watch_route_once_and_never_legacy(self):
        with patch.object(self.relay, "_enqueue", side_effect=AssertionError("not a legacy lane")):
            self.relay.publish(self.original, self._verified)
            self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
            self.domain[WATCH_MOMENT_OWNER] = self.owner
            pending = []
            def schedule(coro):
                pending.append(asyncio.create_task(coro))
            self.hass.async_create_task = schedule
            self.relay.publish(self.original, self._verified)
            self.relay.publish(self.original, self._verified)
            self.assertEqual(len(pending), 1)
            await asyncio.gather(*pending)
            self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertEqual(len(self.authority.dispatches), 1)
        envelope = self.authority.offered[0]
        self.assertEqual(envelope, self.original.envelope(ha_install_id=self.scope.installation,
                                                          ha_user_hash="b" * 64, device_id=_DEVICE))
        transcript = ["DJC-MOMENT-CORE-PUBLICATION-V1", WATCH_PUBLICATION_AUDIENCE,
                      hashlib.sha256(json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                      _B64_CHALLENGE, "send", self.authority.deadline_ms]
        self.assertEqual(self.authority.signed[0], (self.evidence.receiver,
                         json.dumps(transcript, separators=(",", ":")).encode()))
        self.assertEqual(set(self.authority.dispatches[0]), {"event", "challenge", "signature"})
        self.assertNotIn("bearer", str(self.authority.dispatches[0]))

    async def test_committed_event_survives_status_cache_write_before_claim(self):
        await self._assert_cache_write_during_verification(change_recipient=False)

    async def test_status_cache_write_cannot_recover_changed_moment_recipient(self):
        await self._assert_cache_write_during_verification(change_recipient=True)

    async def _assert_cache_write_during_verification(self, *, change_recipient):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        self.domain[WATCH_MOMENT_OWNER] = self.owner
        original = self.watch_runtime.surface_pair_registration
        persistence = original.journal.persistence
        transaction = persistence.async_in_transaction

        async def cache_write(read, *args, **kwargs):
            result = await transaction(read, *args, **kwargs)
            if (read.__qualname__.endswith("_durable_pair.<locals>.read")
                    and self.watch_runtime.surface_pair_registration is original):
                persist_pair_cache(
                    self.watch_runtime, lambda entry, *, data: setattr(entry, "data", data),
                    field=CONF_LAST_DEVICE_STATUS, value={"ready": True},
                )
                if change_recipient:
                    key = _DEVICE + "|watchos"
                    status = self.watch_runtime.push_status[key]
                    self.watch_runtime.push_status[key] = {**status, "registration_id": "replacement"}
            return result

        outcome = (PushOutcome.WITHHELD, None) if change_recipient else (PushOutcome.PROVIDER_ACCEPTED, 200)
        with patch.object(persistence, "async_in_transaction", side_effect=cache_write):
            self.assertEqual(await self._send(), outcome)
            self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertIsNot(self.watch_runtime.surface_pair_registration, original)
        count = 0 if change_recipient else 1
        self.assertEqual(len(self.authority.offered), count)
        self.assertEqual(len(self.authority.dispatches), count)

    async def test_foreign_stale_or_unqualified_evidence_cannot_offer(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        invalid = (
            replace(self.evidence, scope=replace(self.scope, device=self.runtime.pairing_device_id)),
            replace(self.evidence, scope=replace(self.scope, apns_environment="production")),
            replace(self.evidence, scope=replace(self.scope, pair_generation="different")),
            replace(self.evidence, scope=replace(self.scope, registration="different")),
            replace(self.evidence, receiver=replace(self.evidence.receiver, installation="another-install")),
            replace(self.evidence, native_release_sha256=""),
            replace(self.evidence, first_key_sha256=""),
            replace(self.evidence, preference_body_sha256=""),
            replace(self.evidence, consent_committed_at_ms=self.original.created_at_ms + 1),
            replace(self.evidence, enabled=False),
        )
        for evidence in invalid:
            with self.subTest(evidence=evidence):
                self.authority.evidence = evidence
                self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.authority.evidence = self.evidence
        self.assertEqual(await self._send(replace(self.original, owner_profile_id="other-owner")),
                         (PushOutcome.WITHHELD, None))
        self.authority.claim_active = False
        self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertFalse(self.authority.offered)
        self.assertFalse(self.authority.signed)
        self.assertFalse(self.authority.dispatches)

    async def test_closed_challenge_and_unknown_provider_results_do_not_retry(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        for index, invalid in enumerate((
            {"audience": "djconnect-watch-lifecycle"},
            {"event_sha256": "a" * 64},
            {"challenge": "A" * 42 + "B"},
            {"deadline_ms": _now_ms() - 1},
            {"deadline_ms": _now_ms() + 30_000},
            {"unexpected": True},
        )):
            with self.subTest(invalid=invalid):
                self.authority.challenge_overrides = invalid
                self.assertEqual(await self._send(self.event("invalid-" + str(index))), (PushOutcome.WITHHELD, None))
        self.assertFalse(self.authority.signed)
        self.assertFalse(self.authority.dispatches)
        self.authority.challenge_overrides = {}
        self.authority.receipt_overrides = {"state": "unknown", "provider_status": 503, "retry_at_ms": _now_ms() + 20}
        self.assertEqual(await self._send(), (PushOutcome.UNKNOWN, None))
        self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertEqual(len(self.authority.dispatches), 1)
        self.authority.receipt_overrides = {}
        self.assertEqual(await self._send(self.event("next")), (PushOutcome.PROVIDER_ACCEPTED, 200))

    async def test_explicit_rejections_get_new_challenges_same_original_and_one_claim(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        dispatch = self.authority.dispatch

        async def respond(command):
            receipt = await dispatch(command)
            receipt["transport_expires_at_ms"] = self.original.expires_at_ms
            if len(self.authority.dispatches) < 3:
                return {**receipt, "state": "retryable", "retry_at_ms": _now_ms() + 10,
                        "provider_status": 429 if len(self.authority.dispatches) == 1 else 503}
            return receipt

        with patch.object(self.authority, "dispatch", side_effect=respond):
            self.assertEqual(await self._send(), (PushOutcome.PROVIDER_ACCEPTED, 200))
        self.assertEqual(len(self.authority.claims), 1)
        self.assertEqual(len(self.authority.dispatches), 3)
        self.assertEqual(len({command["challenge"] for command in self.authority.dispatches}), 3)
        self.assertEqual(self.authority.offered, [self.authority.offered[0]] * 3)
        self.assertEqual(len(self.authority.signed), 3)
        self.assertGreater(self.original.expires_at_ms, self.authority.deadline_ms)
        self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertEqual(self.authority.provider_effects, 3)

    async def test_rejection_retry_budget_is_bounded_and_replay_stays_consumed(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.receipt_overrides = {"state": "retryable", "provider_status": 503,
            "transport_expires_at_ms": self.original.expires_at_ms, "retry_at_ms": _now_ms()}
        self.assertEqual(await self._send(), (PushOutcome.PROVIDER_REJECTED, 503))
        self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertEqual(self.authority.provider_effects, 3)

    async def test_retry_rechecks_original_and_stops_on_withdrawal_or_repeated_challenge(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.receipt_overrides = {"state": "retryable", "provider_status": 429,
            "transport_expires_at_ms": self.original.expires_at_ms, "retry_at_ms": _now_ms() + 5}

        async def withdrawn_original():
            return not self.authority.dispatches

        result = await self.owner.send_once(self.watch_runtime, _DEVICE, self.original, withdrawn_original)
        self.assertEqual(result, (PushOutcome.PROVIDER_REJECTED, 429))
        self.assertEqual(len(self.authority.offered), 1)
        second = self.event("second")
        self.authority.receipt_overrides.update(retry_at_ms=_now_ms())
        self.authority.challenge_overrides = {"challenge": _B64_CHALLENGE}
        self.assertEqual(await self._send(second), (PushOutcome.WITHHELD, None))
        self.assertEqual(len(self.authority.offered), 3)
        self.assertEqual(len(self.authority.dispatches), 2)
        self.authority.challenge_overrides = {}
        third = self.event("third")
        self.authority.receipt_overrides.update(retry_at_ms=_now_ms())
        dispatch = self.authority.dispatch

        async def off(command):
            receipt = await dispatch(command)
            self.authority.evidence = replace(self.evidence, enabled=False)
            return receipt

        with patch.object(self.authority, "dispatch", side_effect=off):
            self.assertEqual(await self._send(third), (PushOutcome.PROVIDER_REJECTED, 429))
        self.assertEqual(len(self.authority.dispatches), 3)
        self.assertEqual(len(self.authority.offered), 4)

    async def test_malformed_or_ambiguous_retry_receipts_cannot_grant_a_second_attempt(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        for index, invalid in enumerate((
            {"state": "unknown"}, {"state": "provider_accepted", "provider_status": 200},
            {"provider_status": 400}, {"provider_status": True}, {"provider_status": 600},
            {"event_id": "different"}, {"retry_at_ms": None}, {"retry_at_ms": True},
            {"retry_at_ms": self.original.expires_at_ms}, {"transport_expires_at_ms": self.original.expires_at_ms + 90000},
        )):
            with self.subTest(invalid=invalid):
                event = self.event("malformed-" + str(index))
                self.authority.receipt_overrides = {"state": "retryable", "provider_status": 503,
                    "retry_at_ms": _now_ms(), **invalid}
                self.assertEqual(await self._send(event), (PushOutcome.UNKNOWN, None))
                self.assertEqual(self.authority.provider_effects, index + 1)

    async def test_off_during_signing_wins_before_preference_transport_starts(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.signature_started, self.authority.signature_release = asyncio.Event(), asyncio.Event()
        send = asyncio.create_task(self._send())
        await asyncio.wait_for(self.authority.signature_started.wait(), 2)
        pair = self._pair()
        intent = self._intent(False)
        try:
            save = self.owner.begin_preference(pair, intent)
            self.assertIsNone(self.authority.intent)
            self.assertEqual((await self._moment_channel())["state"], "unknown")
            with self.assertRaises(PermissionError):
                self.owner.begin_preference(pair, self._intent(True))
            self.authority.signature_release.set()
            self.assertNotEqual(await send, (PushOutcome.PROVIDER_ACCEPTED, 200))
            self.assertFalse(self.authority.dispatches)
            self.assertEqual(await save, "confirmed")
            receiver, command, signature = self.authority.preference_commands[0]
            self.assertEqual(receiver, self.evidence.receiver)
            self.assertEqual(command["action"], "preference-write")
            self.assertIs(command["enabled"], False)
            self.assertEqual(len(signature), 86)
            self.assertEqual((await self._moment_channel())["state"], "unknown")
            self.authority.evidence = replace(self.evidence, enabled=False, preference_revision=2,
                                              preference_operation=intent.operation)
            self.assertEqual((await self._moment_channel())["state"], "unknown")  # Wrong signed command digest.
            body_sha256 = hashlib.sha256(json.dumps(command, separators=(",", ":")).encode()).hexdigest()
            self.authority.evidence = replace(self.authority.evidence, preference_body_sha256=body_sha256)
            self.assertEqual((await self._moment_channel())["state"], "consent_off")
        finally:
            pair.retire()

    async def test_off_aborts_dispatch_that_has_not_reached_provider(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.dispatch_started, self.authority.dispatch_release = asyncio.Event(), asyncio.Event()
        send = asyncio.create_task(self._send())
        await asyncio.wait_for(self.authority.dispatch_started.wait(), 2)
        pair = self._pair()
        try:
            save = self.owner.begin_preference(pair, self._intent(False))
            self.assertEqual(await send, (PushOutcome.UNKNOWN, None))
            self.assertEqual(self.authority.provider_effects, 0)
            self.assertEqual(await save, "confirmed")
            self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        finally:
            pair.retire()

    async def test_unconfirmed_off_keeps_token_rotation_and_evidence_recovery_closed(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.evidence = None
        self.authority.preference = None
        self.watch_runtime.push_status = {}
        pair = self._pair()
        try:
            self.assertEqual(await self.owner.begin_preference(pair, self._intent(False)), "unknown")
            self.assertFalse(self.authority.preference_commands)
            self.assertIsNotNone(self.authority.intent)  # Durable local intent port still receives OFF.
            self.watch_runtime.push_status[_DEVICE + "|watchos"] = {
                "push_registered": True, "push_environment": "production", "registration_id": "SYNTHETIC-token-rotated",
            }
            scope = _scope(pair)[0]
            self.assertNotEqual(scope, self.scope)
            self.assertEqual(scope.preference_coordinate(), self.scope.preference_coordinate())
            self.authority.evidence = replace(self.evidence, scope=scope)
            self.assertEqual((await self._moment_channel())["state"], "unknown")
            self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
            self.assertFalse(self.authority.offered)
        finally:
            pair.retire()

    async def test_preexisting_claim_survives_token_rotation_or_owner_adapter_replacement(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.receipt_overrides = {"state": "unknown", "provider_status": None}
        self.assertEqual(await self._send(), (PushOutcome.UNKNOWN, None))
        self.watch_runtime.push_status[_DEVICE + "|watchos"] = {
            "push_registered": True, "push_environment": "production", "registration_id": "SYNTHETIC-token-rotated",
        }
        pair = self._pair()
        try:
            self.authority.evidence = replace(self.evidence, scope=_scope(pair)[0])
        finally:
            pair.retire()
        # A new Core composition uses the same durable owner port; unknown is not retried.
        self.owner = WatchMomentOwner(self.hass, self.authority)
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
        self.assertEqual(len(self.authority.offered), 1)
        self.assertEqual(len(self.authority.dispatches), 1)

    async def test_first_signed_on_does_not_depend_on_or_create_qualified_alert_proof(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.evidence = None  # The first-key grant needs the exact committed ON.
        self.authority.preference = replace(self.authority.preference, revision=0)
        pair = self._pair()
        try:
            intent = self._intent(True, expected_version=0)
            self.assertEqual(await self.owner.begin_preference(pair, intent), "confirmed")
            _, command, _ = self.authority.preference_commands[0]
            self.assertIs(command["enabled"], True)
            self.assertEqual(command["expected_version"], 0)
            self.assertEqual((await self._moment_channel())["state"], "unknown")
            self.assertEqual(await self._send(), (PushOutcome.WITHHELD, None))
            self.authority.evidence = replace(self.evidence, preference_operation=intent.operation,
                preference_body_sha256=hashlib.sha256(json.dumps(command, separators=(",", ":")).encode()).hexdigest())
            self.assertEqual((await self._moment_channel())["state"], "eligible")
        finally:
            pair.retire()

    async def test_old_watch_generation_is_not_adopted_during_signing_or_status(self):
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.authority.signature_started, self.authority.signature_release = asyncio.Event(), asyncio.Event()
        send = asyncio.create_task(self._send())
        await asyncio.wait_for(self.authority.signature_started.wait(), 2)
        store = self.domain[status_fixture.STORE_KEY]
        store.household.devices[_DEVICE].binding_generation = "d" * 32
        store.authority_revision += 1
        self.authority.signature_release.set()
        self.assertNotEqual(await send, (PushOutcome.PROVIDER_ACCEPTED, 200))
        self.assertFalse(self.authority.dispatches)
        self.assertEqual((await self._moment_channel())["state"], "unknown")
        pair = self._pair()
        try:
            with self.assertRaises(PermissionError):
                self.owner.begin_preference(pair, self._intent(True))
        finally:
            pair.retire()
