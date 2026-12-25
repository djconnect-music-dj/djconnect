"""Automatic Core source join: real pair/consent/crypto, declared fake TLS API.

API replies here are fixtures, never native/provider admission evidence.
"""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import time
from unittest.mock import AsyncMock, patch

from tests import test_native_installation_key_custody as fixture
from tests import test_native_pair_enrollment as pair_fixture
from custom_components.djconnect.native_pair_enrollment import KEY
from custom_components.djconnect.native_pair_retirement import NativePairRetirementJournal
from custom_components.djconnect.native_installation_runtime import create_installation_service
from custom_components.djconnect.surface_pair_journal import async_restore_pair_registration
from custom_components.djconnect.surface_push_contract import SurfacePushError
from custom_components.djconnect.surface_push_wire import canonical

TOKEN = "djci_" + "A" * 43  # Synthetic ordinary credential, never an actual token.
PROOF = "djcboot_" + "B" * 43
MAC_PROFILE = "macos_project_release_v1"
MAC_PROFILE_FIELDS = {"attestation_profile": MAC_PROFILE}


class ConfiguredHass(fixture.HassFixture):
    def __init__(self, **kwargs):
        if kwargs.get("entry_id") == "synthetic-entry":
            kwargs["options"] = {**kwargs["options"], "djconnect_install_token": TOKEN}
        super().__init__(**kwargs)


class NativeInstallationRuntimeTests(fixture.NativeInstallationCustodyTests):
    async def asyncSetUp(self):
        maintenance = patch("custom_components.djconnect.session_history_maintenance.schedule_history_maintenance")
        maintenance.start()
        self.addCleanup(maintenance.stop)
        with patch.object(pair_fixture, "SimpleNamespace", ConfiguredHass):
            await pair_fixture.NativePairEnrollmentTests.asyncSetUp(self)

    async def production(self, *, client_type="ios"):
        if client_type in ("macos", "watchos"):
            await self.prepare_mac_alert_runtime(client_type)
        else:
            await self.prepare_custodian()
        self.service = create_installation_service(self.hass)
        self.domain[KEY] = self.service
        self.negative_store = fixture.PrivateStore(Path(self.temp.name) / "negative", "synthetic-negative", 2)
        self.service._installation.store = lambda: self.negative_store
        self.production_calls = []
        self.resolve_override = None
        self.service.transport._post = self.production_api
        return self.service

    async def prepare_mac_alert_runtime(self, platform="macos"):
        """Switch the fixture to a real committed Mac or Watch journal/normal Profile, not iOS with a label."""
        from tests import test_direct_rich_pair as pair
        previous_entry = self.entry
        self.registration.retire()
        await self.settle()
        del self.domain[previous_entry.entry_id]
        self.entry = pair_fixture.SimpleNamespace(
            entry_id=f"synthetic-{platform}-entry", disabled_by=None, state=previous_entry.state,
            data={"device_id": f"djconnect-{platform}-ABCDEF123456", "client_type": platform,
                  "device_token": "SYNTHETIC-ONLY-MAC-PAIR"}, options=dict(previous_entry.options),
        )
        self.runtime = pair.Runtime()
        self.runtime.entry = self.entry
        self.runtime.device_token = self.entry.data["device_token"]
        self.runtime.pairing_device_id = self.entry.data["device_id"]
        self.runtime.surface_registration_retirement = pair.PairingRetirement()
        self.domain[self.entry.entry_id] = self.runtime
        self.headers = pair.Headers({"Authorization": "Bearer " + self.runtime.device_token,
                                     "X-DJConnect-Client-Type": platform,
                                     "X-DJConnect-Device-ID": self.runtime.pairing_device_id})
        self.save_credential()
        pair.schedule_pair_registration(self.hass, self.runtime)
        self.registration = self.runtime.surface_pair_registration
        await self.settle()
        self.assertEqual(self.registration.phase, "recorded")
        fixture.observation.bootstrap_from_integration_setup(self.hass)
        store = fixture.PrivateStore(Path(self.temp.name) / "profiles", fixture.STORE_KEY, fixture.STORE_VERSION)
        self.profiles = fixture.ProfilePlatformStorage(self.hass, store=store)
        fixture.observation.publish_manager(self.hass, self.domain, self.profiles)
        await self.profiles.async_create_profile("Synthetic owner", profile_id="synthetic-owner")
        await self.profiles.async_upsert_device(self.runtime.pairing_device_id, platform,
                                               linked_profile_id="synthetic-owner")

    async def production_api(self, origin, path, body, headers, *, guard, deadline):
        guard()
        self.assertEqual(origin, "https://api.djconnect.dev")
        self.assertEqual(headers.get("Authorization"), "Bearer " + TOKEN)
        self.assertNotIn("CF-Access-Client-Secret", headers)
        self.production_calls.append((path, dict(body)))
        if path.endswith("/resolve"):
            result = self.resolve_override or {"contract_version": 1, "install_credential_id": "ordinary-credential",
                                             "ha_install_id": "synthetic-ha"}
        elif "/publisher/" in path:
            result = {"ok": True}
        elif path.endswith("/challenge"):
            result = {"contract_version": 1, "api_audience": "djc-native-push/1", "operation_id": body["operation_id"],
                "api_installation_id": "synthetic-api-installation", "install_credential_id": "ordinary-credential",
                "challenge_id": "synthetic-challenge", "challenge_nonce": "A" * 43,
                "expected_key_revision": 0, "expires_at_ms": int(self.service.wall() * 1000) + 60_000}
        elif path.endswith("/register"):
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
            from cryptography.hazmat.primitives.serialization import load_der_public_key
            challenge_fields = ("operation_id", "api_installation_id", "install_credential_id", "challenge_id",
                                "challenge_nonce", "expires_at_ms", "expected_key_revision")
            binding_fields = ("pairing_generation", "pair_binding", "owner_binding", "device_binding", "core_key_thumbprint")
            statement = canonical(["djc-native-pair-witness/1", "djc-native-push/1", "POST",
                "/v1/push/native/key/register", "widget-first-key", *(body[k] for k in challenge_fields),
                *(body[k] for k in binding_fields)]).encode()
            raw = base64.urlsafe_b64decode(body["core_signature_b64url"] + "==")
            load_der_public_key(base64.b64decode(body["core_public_key_spki_b64"])).verify(
                encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:])), statement, ec.ECDSA(hashes.SHA256()))
            result = {k: body[k] for k in ("contract_version", "operation_id", "api_installation_id",
                                          "install_credential_id", "expires_at_ms", "pairing_generation", "core_key_thumbprint")}
            result.update(registry_generation="synthetic-fixture-ACK", key_revision=1, state="registered",
                          transcript_sha256=hashlib.sha256(statement).hexdigest())
            # Explicit MODEL verifier metadata, not an Apple acceptance claim.
            result.update(apple_evidence_expires_at_ms=int(self.service.wall() * 1000) + 21_600_000,
                          apple_status_expires_at_ms=int(self.service.wall() * 1000) + 14_400_000)
        elif path.endswith("/retire"):
            result = {"contract_version": 1, "api_audience": "djc-native-push/1", "event_id": body["event_id"],
                      "pair_binding": body["pair_binding"], "event_sha256": hashlib.sha256(canonical(body).encode()).hexdigest(),
                      "state": "retired"}
        else:
            raise AssertionError("Unexpected fixture API route")
        guard()
        return pair_fixture.SimpleNamespace(status=200, body=result)

    async def test_automatic_construction_has_no_network_key_or_store_effect(self):
        with patch("custom_components.djconnect.native_installation_runtime.InstallationHTTPS.resolve",
                   side_effect=AssertionError("No startup network")):
            service = create_installation_service(self.hass)
            self.assertEqual(service.api_audience, "djc-native-push/1")
            self.assertEqual(list(service._installation.tasks), [])

    async def paired_transport_fixture(self, *, client_type="ios"):
        from custom_components.djconnect import native_paired_transport as paired
        await self.production(client_type=client_type)
        directory = Path(self.temp.name)
        override = patch.object(paired, "_key_store", side_effect=lambda pair, identity:
            fixture.PrivateStore(directory / ("paired-key." + identity), "paired-key." + identity))
        override.start()
        self.addCleanup(override.stop)
        calls = []
        transport = self.service.transport
        normal_api = transport._post
        original = challenge = None
        preceding = {}
        profile = MAC_PROFILE_FIELDS if client_type == "macos" else {}
        self.paired_status_state = "pending"

        async def api(origin, path, body, headers, *, guard, deadline):
            nonlocal original, challenge
            if not path.startswith(paired.PREFIX):
                return await normal_api(origin, path, body, headers, guard=guard, deadline=deadline)
            self.assertEqual(origin, "https://api.djconnect.dev")
            confirmed_expiry = headers.get("X-DJConnect-Paired-Transport-Status") == "2"
            expected_headers = {"Authorization": "Bearer " + TOKEN}
            if confirmed_expiry:
                self.assertEqual(path, paired.PREFIX + "status")
                expected_headers["X-DJConnect-Paired-Transport-Status"] = "2"
            self.assertEqual(headers, expected_headers)
            guard()
            calls.append((path, body))
            if path == paired.PREFIX + "challenge":
                self.assertEqual(set(body), {"version", "operation_id", "pairing_generation", "pair_binding",
                    "owner_binding", "device_binding", "core_key_thumbprint", "client_type", "apns_environment", *profile})
                for field, value in profile.items():
                    self.assertEqual(body[field], value)
                if original is None or self.paired_status_state == "expired":
                    if original is not None:
                        preceding[original["operation_id"]] = (original["pair_binding"], challenge["expires_at_ms"])
                    original = body
                    self.paired_status_state = "pending"
                    challenge = {"version": 1, "audience": paired.AUDIENCE, "operation_id": body["operation_id"],
                        "ha_install_id": "synthetic-ha", "install_credential_id": "ordinary-credential",
                        "challenge_id": "synthetic-challenge", "challenge_nonce": "A" * 43,
                        "expires_at_ms": int(self.service.wall() * 1000) + 60_000, **profile}
                self.assertEqual(body, original)
                return pair_fixture.SimpleNamespace(status=200, body=challenge)
            if path == paired.PREFIX + "status":
                self.assertEqual(body, {"version": 1, "operation_id": body["operation_id"],
                                        "pair_binding": original["pair_binding"], **profile})
                requested = body["operation_id"]
                if requested == original["operation_id"]:
                    state, expires = self.paired_status_state, challenge["expires_at_ms"]
                    if state == "registered":
                        expires += 60_000
                elif requested in preceding:
                    binding, expires = preceding[requested]
                    self.assertEqual(body["pair_binding"], binding)
                    state = "expired"
                else:
                    state, expires = "absent", None
                if confirmed_expiry and state == "expired":
                    state = "expired_unregistered"
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1,
                    "state": state, "expires_at_ms": expires, **profile})
            if path == paired.PREFIX + "retire":
                self.assertEqual(body, {"version": 1, "operation_id": original["operation_id"],
                                        "pair_binding": original["pair_binding"]})
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "retired"})
            self.assertEqual(path, paired.PREFIX + "register")
            self.assertEqual(set(body), {"version", "operation_id", "core_public_key_spki_b64",
                                        "core_signature_b64url", "apple_proof"})
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
            from cryptography.hazmat.primitives.serialization import load_der_public_key

            transcript = canonical([paired.DOMAIN, "POST", path, challenge, original]).encode()
            spki = base64.b64decode(body["core_public_key_spki_b64"], validate=True)
            self.assertEqual(len(spki), 91)
            self.assertEqual(hashlib.sha256(spki).hexdigest(), original["core_key_thumbprint"])
            signature = base64.urlsafe_b64decode(body["core_signature_b64url"] + "==")
            load_der_public_key(spki).verify(encode_dss_signature(int.from_bytes(signature[:32]),
                int.from_bytes(signature[32:])), transcript, ec.ECDSA(hashes.SHA256()))
            result = {key: original[key] for key in ("version", "operation_id", "pairing_generation",
                "core_key_thumbprint", "client_type", "apns_environment")}
            result.update(state="registered", audience=paired.AUDIENCE, ha_install_id="synthetic-ha",
                install_credential_id="ordinary-credential", transcript_sha256=hashlib.sha256(transcript).hexdigest(),
                evidence_expires_at_ms=challenge["expires_at_ms"] + 60_000, **profile)
            self.paired_status_state = "registered"
            guard()
            return pair_fixture.SimpleNamespace(status=200, body=result)

        transport._post = api
        return self.service._paired_transport, calls

    async def portable_moment_fixture(self, *, change_challenge=None, lose_dispatch=False,
                                      apns_environment="production", client_type="ios", provider_receipt=None,
                                      recovered=False):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        from custom_components.djconnect.native_paired_transport import PREFIX
        from custom_components.djconnect.session_runtime import WatchMomentPublication

        neutral, paired_calls = await self.paired_transport_fixture(client_type=client_type)
        transport = self.service.transport
        paired_api = transport._post
        prefix = f"/v1/push/moments/outbound/{client_type}/"
        audience = ("djconnect-moment-outbound-paired-transport-macos" if client_type == "macos"
                    else "djconnect-moment-outbound-paired-transport")
        calls = []

        async def api(origin, path, body, headers, *, guard, deadline):
            if not path.startswith(prefix):
                return await paired_api(origin, path, body, headers, guard=guard, deadline=deadline)
            self.assertEqual(origin, "https://api.djconnect.dev")
            self.assertEqual(headers, {"Authorization": "Bearer " + TOKEN})
            guard()
            original = next(value for route, value in paired_calls if route == PREFIX + "challenge")
            event = body["event"]
            event_hash = hashlib.sha256(canonical(event).encode()).hexdigest()
            self.assertEqual(body["transport_operation_id"], original["operation_id"])
            self.assertEqual(event["ha_install_id"], "synthetic-ha")
            self.assertEqual(event["device_id"], self.runtime.pairing_device_id)
            self.assertEqual(event["session_id"], "session-original")
            self.assertEqual(event["moment_id"], "moment-original")
            self.assertEqual(event["event_id"], "event-original")
            self.assertEqual(event["version"], "djc-watch-moment/1")
            self.assertEqual(event["event_type"], "dj_moment_published")
            self.assertEqual(event["locale"], "nl")
            self.assertEqual(event["expires_at_ms"] - event["created_at_ms"], 60_000)
            self.assertEqual(original["owner_binding"], hashlib.sha256(canonical(
                ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", "synthetic-ha", event["ha_user_hash"]]
            ).encode()).hexdigest())
            calls.append(path)
            if path == prefix + "challenge":
                self.assertEqual(set(body), {"version", "event", "transport_operation_id"})
                nonce = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
                statement = {"version": 1, "event_sha256": event_hash, "challenge": nonce,
                             "audience": audience,
                             "deadline_ms": time.time_ns() // 1_000_000 + 4500,
                             "pairing_generation": original["pairing_generation"],
                             "transport_operation_id": original["operation_id"]}
                if change_challenge is not None:
                    statement.update(change_challenge)
                self.portable_statement = statement
                return pair_fixture.SimpleNamespace(status=200, body=statement)
            self.assertEqual(path, prefix + "dispatch")
            self.assertEqual(set(body), {"version", "event", "transport_operation_id", "challenge",
                                        "deadline_ms", "pairing_generation", "signature"})
            challenge = self.portable_statement
            self.assertEqual(body["deadline_ms"], challenge["deadline_ms"])
            self.assertEqual(body["challenge"], challenge["challenge"])
            self.assertEqual(body["pairing_generation"], original["pairing_generation"])
            register = next(value for route, value in paired_calls if route == PREFIX + "register")
            spki = base64.b64decode(register["core_public_key_spki_b64"], validate=True)
            signature = base64.urlsafe_b64decode(body["signature"] + "==")
            self.assertEqual(len(signature), 64)
            transcript = canonical(["DJC-MOMENT-CORE-PUBLICATION-V1", challenge["audience"],
                event_hash, challenge["challenge"], "send", challenge["deadline_ms"]]).encode()
            load_der_public_key(spki).verify(encode_dss_signature(int.from_bytes(signature[:32]),
                int.from_bytes(signature[32:])), transcript, ec.ECDSA(hashes.SHA256()))
            if lose_dispatch:
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            return pair_fixture.SimpleNamespace(status=200, body={
                "event_id": event["event_id"], "expires_at_ms": event["expires_at_ms"],
                "state": "provider_accepted", "provider_status": 200, "retry_at_ms": None,
                **((provider_receipt(calls) if callable(provider_receipt) else provider_receipt) or {}),
            })

        transport._post = api
        now = time.time_ns() // 1_000_000
        publication = WatchMomentPublication("synthetic-owner", "session-original", "moment-original",
                                             "event-original", now, now + 60_000, "nl")
        profile = MAC_PROFILE_FIELDS if client_type == "macos" else {}
        self.alert_headers = await self._recover_alert_transport() if recovered else self.headers
        prepare = await neutral.challenge(self.alert_headers, apns_environment=apns_environment, **profile)
        operation = prepare["original"]["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        await neutral.register(self.alert_headers, operation_id=operation, apple_proof=proof)
        return neutral, publication, operation, calls

    async def test_portable_moment_reopens_only_after_an_exact_retryable_receipt(self):
        def reply(calls):
            if len(calls) == 2:
                return {"state": "retryable", "provider_status": 429,
                        "retry_at_ms": time.time_ns() // 1_000_000 + 5}
            return {}

        _, publication, _, calls = await self.portable_moment_fixture(provider_receipt=reply)

        async def current():
            return True

        receipt = await self.service._portable_moments.send_once(
            self.runtime, self.runtime.pairing_device_id, publication, current,
        )
        self.assertEqual(receipt["provider_status"], 200)
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls],
                         ["challenge", "dispatch", "challenge", "dispatch"])

    async def test_portable_moment_committed_occurrence_recovers_through_authenticated_status(self):
        from custom_components.djconnect.moment_app_relay import AppMomentRelay
        neutral, publication, operation, calls = await self.portable_moment_fixture()
        producer = self.service._portable_moments
        device = self.runtime.pairing_device_id

        async def current():
            return True

        AppMomentRelay(self.hass).publish(publication, current)
        self.assertEqual(calls, [], "Legacy publication must never select the dormant producer")
        neutral.invalidate()
        with self.assertRaisesRegex(SurfacePushError, "portable_moment_unavailable"):
            await producer.send_once(self.runtime, device, publication, current)
        status = await neutral.status(self.headers, operation_id=operation, apns_environment="production")
        self.assertEqual(status["state"], "registered")
        receipt = await producer.send_once(self.runtime, device, publication, current)
        self.assertEqual(receipt["state"], "provider_accepted")
        with self.assertRaisesRegex(SurfacePushError, "portable_moment_already_attempted"):
            await producer.send_once(self.runtime, device, publication, current)
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge", "dispatch"])

    async def test_committed_mobile_moment_restores_paired_receiver_and_checks_its_own_channel(self):
        await self._assert_moment_channel(recovered=False)

    async def test_recovered_alert_moment_restores_recipient_only_with_a_moment_claim(self):
        await self._assert_moment_channel(recovered=True)

    async def test_recovered_alert_mac_moment_stays_on_mac_profile_after_restart(self):
        await self._assert_moment_channel(recovered=True, client_type="macos")

    async def _assert_moment_channel(self, *, recovered, client_type="ios"):
        from custom_components.djconnect.moment_app_relay import AppMomentRelay

        environment = "sandbox" if client_type == "macos" else "production"
        neutral, publication, operation, calls = await self.portable_moment_fixture(
            recovered=recovered, client_type=client_type, apns_environment=environment)
        proofs = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "moment-alert-proof", "synthetic-moment-alert-proof")
        proofs._store = lambda: store
        tasks = []
        self.hass.async_create_task = lambda item: tasks.append(asyncio.create_task(item))
        relay = AppMomentRelay(self.hass)
        self.domain["app_moment_relay"] = relay

        async def record(channel):
            change = self.alert_intent({"operation_id": operation}, channel=channel)
            change["apns_environment"] = environment
            capture = await proofs.capture(self.alert_headers, change)
            await proofs._remember(capture, await proofs.sign_challenge(capture, self.alert_challenge(capture.original)))

        async def current():
            return True

        await record("ask_dj")
        relay.publish(publication, current)
        await asyncio.gather(*tasks)
        self.assertEqual(calls, [])
        tasks.clear()
        await record("dj_moments_v1")
        neutral.invalidate()
        relay.publish(publication, current)
        relay.publish(publication, current)
        self.assertEqual(len(tasks), 1)
        with self.assertLogs("custom_components.djconnect.moment_app_relay", level="DEBUG") as evidence:
            await asyncio.gather(*tasks)
        self.assertEqual(evidence.output, [
            "DEBUG:custom_components.djconnect.moment_app_relay:DJConnect push evidence: "
            f"channel=moments route=ordinary_{client_type} state=provider_accepted provider_status=200",
        ])
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge", "dispatch"])
        self.assertEqual(relay._ordinary_pending, set())

    async def test_committed_mobile_moment_reports_confirmed_provider_rejection(self):
        from custom_components.djconnect.moment_app_relay import AppMomentRelay

        _, publication, operation, calls = await self.portable_moment_fixture(
            provider_receipt={"state": "provider_rejected", "provider_status": 410},
        )
        proofs = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "moment-rejected", "synthetic-moment-rejected")
        proofs._store = lambda: store
        capture = await proofs.capture(self.headers, self.alert_intent(
            {"operation_id": operation}, channel="dj_moments_v1",
        ))
        await proofs._remember(capture, await proofs.sign_challenge(capture, self.alert_challenge(capture.original)))
        tasks = []
        self.hass.async_create_task = lambda item: tasks.append(asyncio.create_task(item))
        relay = AppMomentRelay(self.hass)
        self.domain["app_moment_relay"] = relay

        async def current():
            return True

        with patch.object(relay, "_enqueue", side_effect=AssertionError("claimed route cannot fall back")):
            with self.assertLogs("custom_components.djconnect.moment_app_relay", level="DEBUG") as evidence:
                relay.publish(publication, current)
                await asyncio.gather(*tasks)
        self.assertIn("route=ordinary_ios state=provider_rejected provider_status=410", repr(evidence.output))
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge", "dispatch"])

    async def ordinary_ask_dj_fixture(self, *, lose_dispatch=False, unclaimed=False,
                                      challenge_unavailable_once=False, provider_rejected_once=False,
                                      apns_environment="production", client_type="ios", recovered=False):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        PREFIX = f"/v1/push/ask-dj/outbound/{client_type}/"

        neutral, _, operation, _ = await self.portable_moment_fixture(
            apns_environment=apns_environment, client_type=client_type, recovered=recovered,
        )
        pair = (neutral._committed_alert_pair(self.runtime, self.runtime.pairing_device_id, client_type)
                if recovered else neutral._pair(self.headers))
        attempt, _, _ = await neutral.registered_alert_evidence(pair, operation, apns_environment)
        key = attempt.key.public_key()
        transport = self.service._installation.transport
        previous = transport._post
        calls = []

        async def api(origin, path, body, headers, *, guard, deadline):
            if not path.startswith(PREFIX):
                return await previous(origin, path, body, headers, guard=guard, deadline=deadline)
            self.assertEqual(origin, "https://api.djconnect.dev")
            self.assertEqual(headers, {"Authorization": "Bearer " + TOKEN, "X-DJConnect-Push-Retry": "1"})
            guard()
            action = path.removeprefix(PREFIX)
            calls.append((action, body))
            if action == "challenge":
                self.assertEqual(body["transport_operation_id"], operation)
                self.assertEqual(body["apns_environment"], apns_environment)
                self.assertEqual(body["client_type"], client_type)
                self.assertEqual(body["device_id"], self.runtime.pairing_device_id)
                if challenge_unavailable_once and len(calls) == 1:
                    return pair_fixture.SimpleNamespace(status=503, body={})
                if unclaimed:
                    return pair_fixture.SimpleNamespace(status=404, body={"error": "ordinary_ask_dj_unclaimed"})
                return pair_fixture.SimpleNamespace(status=200, body={
                    "version": 1, "audience": "djconnect-ordinary-ask-dj-outbound",
                    "nonce": base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
                    "deadline_ms": time.time_ns() // 1_000_000 + 4500,
                    "original_sha256": hashlib.sha256(canonical(body).encode()).hexdigest(),
                })
            self.assertEqual(body["original"], calls[0][1])
            self.assertEqual(set(body), {"version", "original", "challenge", "core_signature_b64url"})
            raw = base64.urlsafe_b64decode(body["core_signature_b64url"] + "==")
            signature = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
            transcript = canonical(["DJC-ORDINARY-ASK-DJ-OUTBOUND-V1", "POST", PREFIX + "dispatch",
                                    body["challenge"], body["original"]]).encode()
            key.verify(signature, transcript, ec.ECDSA(hashes.SHA256()))
            if action == "dispatch" and lose_dispatch:
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            if provider_rejected_once and action == "dispatch" and len(calls) == 2:
                return pair_fixture.SimpleNamespace(status=200, body={
                    "version": 1, "state": "provider_rejected", "provider_status": 429,
                    "retry_at_ms": time.time_ns() // 1_000_000 + 5,
                })
            return pair_fixture.SimpleNamespace(status=200, body={
                "version": 1, "state": "provider_accepted", "provider_status": 200,
            })

        transport._post = api
        return neutral, calls

    async def send_ordinary_ask_dj(self, **overrides):
        inputs = {"device_id": self.runtime.pairing_device_id, "owner_profile_id": "synthetic-owner",
                  "created_at_ms": time.time_ns() // 1_000_000, "history_revision": 5,
                  "needs_confirmation": True, "client_message_id": "a0b1c2d3-0123-4567-89ab-cdef01234567",
                  "private_reply_expires_at": None, "is_current": lambda: True}
        return await self.service._ordinary_ask_dj.send_once(self.headers, self.runtime, **(inputs | overrides))

    async def test_ordinary_ask_dj_requires_exact_locator_before_challenge(self):
        _, calls = await self.ordinary_ask_dj_fixture()
        for invalid in (None, "not-a-uuid", "a" * 36):
            with self.assertRaisesRegex(SurfacePushError, "ordinary_ask_dj_unavailable"):
                await self.send_ordinary_ask_dj(client_message_id=invalid)
        self.assertFalse(calls)

    async def test_ordinary_ask_dj_recovers_pre_dispatch_without_sending_twice(self):
        _, calls = await self.ordinary_ask_dj_fixture(challenge_unavailable_once=True)

        result = await self.send_ordinary_ask_dj()

        self.assertEqual(result["provider_status"], 200)
        self.assertEqual([action for action, _ in calls], ["challenge", "challenge", "dispatch"])
        self.assertEqual(calls[0][1], calls[1][1])

    async def test_ordinary_ask_dj_retries_only_the_same_confirmed_rejected_reply(self):
        _, calls = await self.ordinary_ask_dj_fixture(provider_rejected_once=True)

        result = await self.send_ordinary_ask_dj()

        self.assertEqual(result["provider_status"], 200)
        self.assertEqual([action for action, _ in calls], ["challenge", "dispatch", "challenge", "dispatch"])
        self.assertEqual(calls[0][1], calls[2][1])

    async def test_ordinary_ask_dj_withdrawal_prevents_retry_after_provider_rejection(self):
        _, calls = await self.ordinary_ask_dj_fixture(provider_rejected_once=True)

        with self.assertRaisesRegex(SurfacePushError, "ordinary_ask_dj_unavailable"):
            await self.send_ordinary_ask_dj(is_current=lambda: len(calls) < 2)

        self.assertEqual([action for action, _ in calls], ["challenge", "dispatch"])

    async def test_ordinary_ask_dj_recovers_exact_paired_original_and_only_reads_after_lost_reply(self):
        neutral, calls = await self.ordinary_ask_dj_fixture(lose_dispatch=True)
        neutral.invalidate()
        result = await self.send_ordinary_ask_dj()
        self.assertEqual(result["state"], "provider_accepted")
        self.assertEqual([action for action, _ in calls], ["challenge", "dispatch", "status"])
        self.assertEqual(calls[0][1]["notification"], {"kind": "history", "history_revision": 5,
            "needs_confirmation": True, "client_message_id": "a0b1c2d3-0123-4567-89ab-cdef01234567"})
        self.assertEqual(calls[1][1], calls[2][1])
        with self.assertRaisesRegex(SurfacePushError, "ordinary_ask_dj_already_attempted"):
            await self.send_ordinary_ask_dj(needs_confirmation=False)
        self.assertEqual(len(calls), 3)

    async def test_ordinary_ask_dj_uses_paired_sandbox_on_the_same_api_origin(self):
        neutral, calls = await self.ordinary_ask_dj_fixture(apns_environment="sandbox")
        with self.assertRaises(SurfacePushError):
            await neutral.challenge(self.headers, apns_environment="production")
        self.assertEqual(calls, [])
        result = await self.send_ordinary_ask_dj()
        self.assertEqual(result["state"], "provider_accepted")
        self.assertEqual([action for action, _ in calls], ["challenge", "dispatch"])
        self.assertEqual(calls[0][1]["apns_environment"], "sandbox")

    def test_mac_profile_uses_shared_apple_and_api_registration_transcript(self):
        from custom_components.djconnect.native_paired_transport import _registration_transcript

        challenge = {"version": 1, "audience": "djconnect-installation-paired-transport",
                     "operation_id": "fixture-operation", "ha_install_id": "fixture-ha",
                     "install_credential_id": "fixture-credential", "challenge_id": "fixture-challenge",
                     "challenge_nonce": "A" * 43, "expires_at_ms": 1798000060000, **MAC_PROFILE_FIELDS}
        original = {"version": 1, "operation_id": "fixture-operation", "pairing_generation": "fixture-pair",
                    "pair_binding": "a" * 64, "owner_binding": "b" * 64, "device_binding": "c" * 64,
                    "core_key_thumbprint": "d" * 64, "client_type": "macos", "apns_environment": "sandbox",
                    **MAC_PROFILE_FIELDS}
        self.assertEqual(hashlib.sha256(_registration_transcript(challenge, original)).hexdigest(),
                         "9c5cebdab3c6db03a50b79c3fb3e6f60e3ca3453058952d12f09ab8d344058ee")

        # Legacy mobile omits the field altogether in both signed objects,
        # without an empty, guessed or null replacement.
        del challenge["attestation_profile"], original["attestation_profile"]
        original["client_type"] = "ios"
        self.assertEqual(hashlib.sha256(_registration_transcript(challenge, original)).hexdigest(),
                         "413046b247e0d6f384b8600de3faa2fcfea76a47457696e299c5e1b2c6b0711b")

    async def test_mac_attestation_profile_is_exact_and_mobile_shape_is_unchanged(self):
        neutral, calls = await self.paired_transport_fixture()
        for client, environment, fields in [
            ("ios", "sandbox", MAC_PROFILE_FIELDS), ("ios", "production", {"attestation_profile": None}),
            ("macos", "sandbox", {}), ("macos", "sandbox", {"attestation_profile": None}),
            ("macos", "sandbox", {"attestation_profile": "another_profile"}),
            ("macos", "sandbox", {"attestation_profile": "macos_sandbox_apns_production_app_attest_v1"}),
            ("macos", "production", MAC_PROFILE_FIELDS),
        ]:
            with self.subTest(client=client, environment=environment, fields=fields):
                pair = pair_fixture.SimpleNamespace(client_type=client,
                    registration=pair_fixture.SimpleNamespace(widget_only=False))
                with (patch.object(neutral, "_pair", return_value=pair),
                      patch.object(neutral, "_context", new_callable=AsyncMock) as context):
                    with self.assertRaises(SurfacePushError):
                        await neutral.challenge(self.headers, apns_environment=environment, **fields)
                    with self.assertRaises(SurfacePushError):
                        await neutral.status(self.headers, operation_id="valid-op", apns_environment=environment, **fields)
                    context.assert_not_awaited()
        self.assertEqual(calls, [])

    async def test_mac_attestation_profile_is_signed_persisted_and_used_after_restart(self):
        from custom_components.djconnect import native_paired_transport as paired
        from custom_components.djconnect.native_pair_enrollment_http import NativePairedTransportView

        neutral, calls = await self.paired_transport_fixture(client_type="macos")

        async def post(action, *, expected=200, **payload):
            view = NativePairedTransportView(self.hass, action)
            raw = canonical({"version": 1, **payload}).encode()
            response = await view.post(pair_fixture.SimpleNamespace(
                raw_path=view.url, content=pair_fixture.Body(raw), content_length=len(raw),
                headers=type(self.headers)({**self.headers, "Content-Type": "application/json"})))
            self.assertEqual(response.status, expected)
            return json.loads(response.body)

        await post("challenge", expected=403, apns_environment="sandbox")
        self.assertEqual(calls, [])
        prepare = await post("challenge", apns_environment="sandbox", **MAC_PROFILE_FIELDS)
        original = prepare["original"]
        self.assertEqual(prepare["challenge"]["attestation_profile"], MAC_PROFILE)
        self.assertEqual(original["attestation_profile"], MAC_PROFILE)
        pair = neutral._pair(self.headers)
        _, path, _ = await neutral._context(pair, neutral._pair_key(pair), "sandbox", neutral._epoch, existing_only=True)
        self.assertEqual(json.loads(Path(path).read_bytes())["binding"], original)
        legacy_binding = paired._digest([paired.DOMAIN, "pair", "synthetic-ha", *neutral._pair_key(pair)])
        self.assertNotEqual(original["pair_binding"], legacy_binding)
        self.assertNotIn(legacy_binding, path)
        retired_binding = paired._digest([paired.DOMAIN, "pair", "synthetic-ha", *neutral._pair_key(pair),
                                          "macos_sandbox_apns_production_app_attest_v1"])
        self.assertNotEqual(original["pair_binding"], retired_binding)
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        await post("register", expected=400, operation_id=operation, apple_proof=proof, **MAC_PROFILE_FIELDS)
        receipt = await post("register", operation_id=operation, apple_proof=proof)
        self.assertEqual(receipt["attestation_profile"], MAC_PROFILE)
        self.assertEqual(receipt["apns_environment"], "sandbox")
        neutral.invalidate()
        await post("status", expected=403, operation_id=operation, apns_environment="sandbox")
        observed = await post("status", operation_id=operation, apns_environment="sandbox", **MAC_PROFILE_FIELDS)
        self.assertEqual(observed["attestation_profile"], MAC_PROFILE)
        recipient = neutral.registered_alert_recipient(self.runtime, self.runtime.pairing_device_id, "macos")
        self.assertEqual((recipient.operation_id, recipient.apns_environment, recipient.attestation_profile),
                         (operation, "sandbox", MAC_PROFILE))
        self.assertEqual([route.removeprefix(paired.PREFIX) for route, _ in calls],
                         ["challenge", "register", "status"])

    async def test_mac_wrong_echo_or_expired_profile_does_not_authorize_sends(self):
        from custom_components.djconnect import native_paired_transport as paired

        neutral, calls = await self.paired_transport_fixture(client_type="macos")
        api = neutral.transport._post
        tamper = "challenge"

        async def wrong_echo(*args, **kwargs):
            result = await api(*args, **kwargs)
            if args[1] == paired.PREFIX + tamper:
                result.body = {**result.body, "attestation_profile": "wrong-profile"}
            return result

        neutral.transport._post = wrong_echo
        with self.assertRaises(SurfacePushError):
            await neutral.challenge(self.headers, apns_environment="sandbox", **MAC_PROFILE_FIELDS)
        tamper = "register"
        prepare = await neutral.challenge(self.headers, apns_environment="sandbox", **MAC_PROFILE_FIELDS)
        operation = prepare["original"]["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        with self.assertRaises(SurfacePushError):
            await neutral.register(self.headers, operation_id=operation, apple_proof=proof)
        device = self.runtime.pairing_device_id
        self.assertIsNone(neutral.registered_alert_recipient(self.runtime, device, "macos"))
        tamper = "status"
        with self.assertRaises(SurfacePushError):
            await neutral.restore_committed_alert_recipient(self.runtime, device, "macos")
        tamper = ""
        self.paired_status_state = "expired"
        with self.assertRaises(SurfacePushError):
            await neutral.restore_committed_alert_recipient(self.runtime, device, "macos")
        self.assertIsNone(neutral.registered_alert_recipient(self.runtime, device, "macos"))
        self.assertEqual([route.removeprefix(paired.PREFIX) for route, _ in calls],
                         ["challenge", "challenge", "register", "status", "status"])

    async def test_mac_missing_or_corrupt_native_claim_does_not_enter_legacy(self):
        from custom_components.djconnect.moment_app_relay import AppMomentRelay
        from custom_components.djconnect.push import async_send_ask_dj_device_event
        from custom_components.djconnect.session_runtime import WatchMomentPublication

        await self.production(client_type="macos")
        relay = AppMomentRelay(self.hass)
        self.domain["app_moment_relay"] = relay
        self.domain["app_moment_producer_authority"] = object()
        proofs = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "route-claim", "synthetic-route-claim")
        proofs._store = lambda: store
        tasks = []
        self.hass.async_create_task = lambda item: tasks.append(asyncio.create_task(item))
        now = time.time_ns() // 1_000_000
        publication = WatchMomentPublication("synthetic-owner", "synthetic-session", "synthetic-moment",
                                             "synthetic-event", now, now + 60_000, "nl")
        async def current():
            return True

        with (patch("custom_components.djconnect.push.should_send_push", return_value={"send": True}),
              patch("custom_components.djconnect.push.async_central_post", new_callable=AsyncMock) as legacy,
              patch.object(relay, "_enqueue", side_effect=AssertionError("Mac may never choose legacy")),
              patch.object(self.service._ordinary_ask_dj, "send_once", new_callable=AsyncMock) as ask,
              patch.object(self.service._portable_moments, "send_once", new_callable=AsyncMock) as moment):
            for stored in (None, {"corrupt": 1}):
                if stored is not None:
                    await store.async_save(stored)
                await async_send_ask_dj_device_event(
                    self.hass, self.runtime, user_id="synthetic-user", device_id=self.runtime.pairing_device_id,
                    client_type="macos", history_revision=1, needs_confirmation=False, is_current=lambda: True,
                    client_message_id="a0b1c2d3-0123-4567-89ab-cdef01234567",
                    paired_headers=self.headers, owner_profile_id="synthetic-owner", committed_at_ms=now,
                )
                relay.publish(publication, current)
                self.assertEqual(len(tasks), 1)
                await asyncio.gather(*tasks)
                tasks.clear()
            del self.domain[KEY]
            relay.publish(publication, current)
            self.assertEqual(tasks, [])
            legacy.assert_not_awaited()
            ask.assert_not_awaited()
            moment.assert_not_awaited()
        self.assertEqual(self.production_calls, [])

    async def test_mac_ask_dj_binds_real_sandbox_pair_and_recovers_only_the_same_path(self):
        neutral, calls = await self.ordinary_ask_dj_fixture(
            lose_dispatch=True, apns_environment="sandbox", client_type="macos",
        )
        pair = neutral._pair(self.headers)
        with self.assertRaises(SurfacePushError):
            await neutral.registered_ios_event_evidence(pair)
        with self.assertRaises(SurfacePushError):
            await self.send_ordinary_ask_dj(client_type="ios")
        self.assertEqual(calls, [])
        result = await self.send_ordinary_ask_dj(client_type="macos")
        self.assertEqual(result["state"], "provider_accepted")
        self.assertEqual([action for action, _ in calls], ["challenge", "dispatch", "status"])
        self.assertEqual(calls[0][1]["apns_environment"], "sandbox")

    async def test_mac_moment_uses_distinct_audience_and_never_uses_mobile_recipient(self):
        neutral, publication, operation, calls = await self.portable_moment_fixture(
            apns_environment="sandbox", client_type="macos",
        )
        device = self.runtime.pairing_device_id
        async def verify():
            return True

        neutral.invalidate()
        recipient = await neutral.restore_committed_alert_recipient(self.runtime, device, "macos")
        self.assertEqual(recipient.operation_id, operation)
        self.assertIsNone(neutral.registered_ios_recipient(self.runtime, device))
        with self.assertRaises(SurfacePushError):
            await self.service._portable_moments.send_once(self.runtime, device, publication, verify)
        self.assertEqual(calls, [])
        self.assertEqual((await self.service._portable_moments.send_once(
            self.runtime, device, publication, verify, client_type="macos",
        ))["state"], "provider_accepted")
        self.assertEqual(calls, [f"/v1/push/moments/outbound/macos/{action}" for action in ("challenge", "dispatch")])

    async def test_mac_moment_restores_recipient_during_device_status_write(self):
        await self._mac_moment_with_device_status_write(cold=True)

    async def test_mac_moment_checks_cached_recipient_during_device_status_write(self):
        await self._mac_moment_with_device_status_write(cold=False)

    async def test_mac_moment_never_rebinds_a_replaced_install_credential(self):
        await self._mac_moment_with_device_status_write(cold=False, replace_credential=True)

    async def _mac_moment_with_device_status_write(self, *, cold, replace_credential=False):
        from custom_components.djconnect.const import CONF_DJCONNECT_INSTALL_TOKEN, CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        neutral, publication, operation, calls = await self.portable_moment_fixture(
            apns_environment="sandbox", client_type="macos",
        )
        transport = self.service.transport
        post = transport._post
        device = self.runtime.pairing_device_id
        changes = []

        async def cache_during_resolve(origin, path, body, headers, *, guard, deadline):
            if path.endswith("/resolve") and not changes:
                persist_pair_cache(
                    self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                    field=CONF_LAST_DEVICE_STATUS, value={"ready": True},
                )
                changes.append(path)
                if replace_credential:
                    entry = self.runtime.entry
                    entry.options = {**entry.options, CONF_DJCONNECT_INSTALL_TOKEN: "djci_" + "Z" * 43}
            return await post(origin, path, body, headers, guard=guard, deadline=deadline)

        async def current():
            return True

        with patch.object(transport, "_post", side_effect=cache_during_resolve):
            if cold:
                neutral.invalidate()
                recipient = await neutral.restore_committed_alert_recipient(self.runtime, device, "macos")
                self.assertEqual(recipient.operation_id, operation)
            producer = self.service._portable_moments
            if replace_credential:
                with self.assertRaises(SurfacePushError):
                    await producer.send_once(self.runtime, device, publication, current, client_type="macos")
                self.assertEqual(len(changes), 1)
                self.assertEqual(calls, [])
                return
            result = await producer.send_once(self.runtime, device, publication, current, client_type="macos")
        self.assertEqual(len(changes), 1)
        self.assertEqual(result["state"], "provider_accepted")
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge", "dispatch"])

    async def test_mac_moment_declines_mobile_audience_before_dispatch(self):
        _, publication, _, calls = await self.portable_moment_fixture(
            apns_environment="sandbox", client_type="macos",
            change_challenge={"audience": "djconnect-moment-outbound-paired-transport"},
        )
        async def verify():
            return True

        with self.assertRaisesRegex(SurfacePushError, "portable_moment_unavailable"):
            await self.service._portable_moments.send_once(
                self.runtime, self.runtime.pairing_device_id, publication, verify, client_type="macos",
            )
        self.assertEqual(calls, ["/v1/push/moments/outbound/macos/challenge"])

    async def test_mac_ask_dj_claim_keeps_legacy_route_closed_on_uncertain_send_or_missing_headers(self):
        from custom_components.djconnect.push import async_send_ask_dj_device_event

        neutral, calls = await self.ordinary_ask_dj_fixture(apns_environment="sandbox", client_type="macos")
        proofs = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "mac-alert-proof", "synthetic-mac-alert-proof")
        proofs._store = lambda: store
        attempt, _, _ = await neutral.registered_alert_event_evidence(neutral._pair(self.headers))
        intent = self.alert_intent(attempt.original) | {"apns_environment": "sandbox"}
        capture = await proofs.capture(self.headers, intent)
        await proofs._remember(capture, await proofs.sign_challenge(capture, self.alert_challenge(capture.original)))

        async def send(headers):
            await async_send_ask_dj_device_event(
                self.hass, self.runtime, user_id="synthetic-user", device_id=self.runtime.pairing_device_id,
                client_type="macos", owner_profile_id="synthetic-owner", history_revision=5,
                client_message_id="a0b1c2d3-0123-4567-89ab-cdef01234567",
                needs_confirmation=False, is_current=lambda: True, paired_headers=headers,
                committed_at_ms=time.time_ns() // 1_000_000,
            )

        with (patch("custom_components.djconnect.push.should_send_push", return_value={"send": True}),
              patch("custom_components.djconnect.push.async_central_post", new_callable=AsyncMock) as legacy,
              patch.object(self.service._ordinary_ask_dj, "send_once", side_effect=OSError()) as producer):
            with self.assertLogs("custom_components.djconnect.push", level="DEBUG") as evidence:
                await send(self.headers)
                await send(None)
            self.assertIn("route=ordinary_macos state=unknown", evidence.output[0])
            self.assertIn("route=ordinary_macos state=withheld", evidence.output[1])
            producer.assert_awaited_once()
            self.assertEqual(producer.call_args.kwargs["client_type"], "macos")
            legacy.assert_not_awaited()
        self.assertEqual(calls, [])

    async def test_mac_moments_claim_never_falls_back_to_private_callback_after_uncertainty(self):
        from custom_components.djconnect.moment_app_relay import AppMomentRelay

        neutral, publication, operation, calls = await self.portable_moment_fixture(
            apns_environment="sandbox", client_type="macos", lose_dispatch=True,
        )
        relay = AppMomentRelay(self.hass)
        self.domain["app_moment_relay"] = relay
        self.domain["app_moment_producer_authority"] = object()
        proofs = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "mac-moment-proof", "synthetic-mac-moment-proof")
        proofs._store = lambda: store
        intent = self.alert_intent({"operation_id": operation}, channel="dj_moments_v1")
        capture = await proofs.capture(self.headers, intent | {"apns_environment": "sandbox"})
        await proofs._remember(capture, await proofs.sign_challenge(capture, self.alert_challenge(capture.original)))
        tasks = []
        self.hass.async_create_task = lambda item: tasks.append(asyncio.create_task(item))

        async def current():
            return True

        neutral.invalidate()
        with patch.object(relay, "_enqueue", side_effect=AssertionError("Legacy callback forbidden once claimed")):
            relay.publish(publication, current)
            self.assertEqual(len(tasks), 1)
            with self.assertLogs("custom_components.djconnect.moment_app_relay", level="DEBUG") as evidence:
                await asyncio.gather(*tasks)
            self.assertIn("route=ordinary_macos state=unknown", evidence.output[0])
        self.assertEqual(calls, [f"/v1/push/moments/outbound/macos/{action}" for action in ("challenge", "dispatch")])

    async def test_mac_consent_captures_sandbox_for_exact_real_pair_and_no_production_io(self):
        neutral, _, operation, _ = await self.portable_moment_fixture(
            apns_environment="sandbox", client_type="macos",
        )
        proofs = self.service._ordinary_alert_consent
        request = self.alert_intent({"operation_id": operation})
        with patch.object(neutral.transport, "_post", side_effect=AssertionError("Mac production is unreleased")):
            with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_unavailable"):
                await proofs.capture(self.headers, request)
            pair = neutral._pair(self.headers)
            with self.assertRaises(SurfacePushError):
                await neutral.registered_alert_evidence(pair, operation, "production")
        captured = await proofs.capture(self.headers, {**request, "apns_environment": "sandbox"})
        original = captured.original
        self.assertEqual((original["client_type"], original["apns_environment"], original["device_id"]),
                         ("macos", "sandbox", self.runtime.pairing_device_id))
        signed = await proofs.sign_challenge(captured, self.alert_challenge(original))
        self.assertEqual(signed["original"], original)
        self.assertNotIn(request["apns_token"], canonical(signed))

    async def test_ordinary_ask_dj_survives_device_status_during_credential_resolve(self):
        await self._assert_ask_dj_during_credential_resolve(change_credential=False)

    async def test_mac_ask_dj_survives_device_status_during_credential_resolve(self):
        await self._assert_ask_dj_during_credential_resolve(change_credential=False, client_type="macos")

    async def test_ordinary_ask_dj_withholds_after_credential_change_during_resolve(self):
        await self._assert_ask_dj_during_credential_resolve(change_credential=True)

    async def _assert_ask_dj_during_credential_resolve(self, *, change_credential, client_type="ios"):
        from custom_components.djconnect.const import CONF_DJCONNECT_INSTALL_TOKEN, CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        _, calls = await self.ordinary_ask_dj_fixture(
            client_type=client_type, apns_environment="sandbox" if client_type == "macos" else "production",
        )
        transport = self.service.transport
        post = transport._post
        resolves = []

        async def change_during_resolve(origin, path, body, headers, *, guard, deadline):
            if path.endswith("/resolve"):
                resolves.append(path)
                persist_pair_cache(
                    self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                    field=CONF_LAST_DEVICE_STATUS, value={"ready": True},
                )
                if change_credential:
                    entry = self.runtime.entry
                    entry.options = {**entry.options, CONF_DJCONNECT_INSTALL_TOKEN: "djci_" + "Z" * 43}
            return await post(origin, path, body, headers, guard=guard, deadline=deadline)

        with patch.object(transport, "_post", side_effect=change_during_resolve):
            if change_credential:
                with self.assertRaises(SurfacePushError):
                    await self.send_ordinary_ask_dj(client_type=client_type)
            else:
                result = await self.send_ordinary_ask_dj(client_type=client_type)
                self.assertEqual(result["state"], "provider_accepted")
        self.assertEqual(len(resolves), 1)
        self.assertEqual([action for action, _ in calls], [] if change_credential else ["challenge", "dispatch"])

    async def test_ordinary_ask_dj_requires_unchanged_response_owner_at_signing(self):
        _, calls = await self.ordinary_ask_dj_fixture()
        with self.assertRaisesRegex(SurfacePushError, "ordinary_ask_dj_unavailable"):
            await self.send_ordinary_ask_dj(owner_profile_id="other-profile")
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(SurfacePushError, "ordinary_ask_dj_unavailable"):
            await self.send_ordinary_ask_dj(is_current=lambda: not calls)
        self.assertEqual([action for action, _ in calls], ["challenge"])

    async def test_ordinary_ask_dj_private_reference_preserves_original_expiry_without_history(self):
        _, calls = await self.ordinary_ask_dj_fixture()
        expiry = int(time.time()) + 60
        await self.send_ordinary_ask_dj(history_revision=None, needs_confirmation=False,
                                       private_reply_expires_at=expiry)
        self.assertEqual(calls[0][1]["expires_at_ms"], expiry * 1000)
        self.assertEqual(calls[0][1]["notification"], {
            "kind": "private_reply", "client_message_id": "a0b1c2d3-0123-4567-89ab-cdef01234567"})

    async def test_ordinary_ask_dj_reports_definitive_unclaimed_only_before_dispatch(self):
        _, calls = await self.ordinary_ask_dj_fixture(unclaimed=True)
        with self.assertRaisesRegex(SurfacePushError, "ordinary_ask_dj_unclaimed"):
            await self.send_ordinary_ask_dj()
        self.assertEqual([action for action, _ in calls], ["challenge"])

    async def test_committed_ask_dj_uses_only_the_claimed_channel_after_core_restart(self):
        await self._assert_committed_ask_channel(recovered=False)

    async def test_recovered_alert_ask_uses_exact_claim_despite_lost_response_and_restart(self):
        await self._assert_committed_ask_channel(recovered=True)

    async def test_recovered_alert_mac_ask_requires_own_claim_and_never_uses_legacy(self):
        await self._assert_committed_ask_channel(recovered=True, client_type="macos")

    async def _assert_committed_ask_channel(self, *, recovered, client_type="ios"):
        from custom_components.djconnect.push import async_send_ask_dj_device_event

        environment = "sandbox" if client_type == "macos" else "production"
        neutral, calls = await self.ordinary_ask_dj_fixture(
            lose_dispatch=True, recovered=recovered, client_type=client_type, apns_environment=environment)
        proofs = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "alert-proof", "synthetic-alert-proof")
        proofs._store = lambda: store
        device = self.runtime.pairing_device_id
        pair = neutral._committed_alert_pair(self.runtime, device, client_type) if recovered else neutral._pair(self.headers)
        attempt, _, _ = await neutral.registered_alert_event_evidence(pair)

        async def record(channel):
            change = self.alert_intent(attempt.original, channel=channel)
            change["apns_environment"] = environment
            capture = await proofs.capture(self.alert_headers, change)
            await proofs._remember(capture, await proofs.sign_challenge(capture, self.alert_challenge(capture.original)))

        async def publish():
            await async_send_ask_dj_device_event(
                self.hass, self.runtime, user_id="synthetic-user", device_id=device, client_type=client_type,
                owner_profile_id="synthetic-owner", history_revision=5, needs_confirmation=False,
                client_message_id="a0b1c2d3-0123-4567-89ab-cdef01234567", is_current=lambda: True,
                paired_headers=self.headers, committed_at_ms=time.time_ns() // 1_000_000,
            )

        with (patch("custom_components.djconnect.push.should_send_push", return_value={"send": True}),
              patch("custom_components.djconnect.push.async_central_post", new_callable=AsyncMock) as legacy,
              patch("custom_components.djconnect.push.build_relay_event_payload", return_value={})):
            legacy.return_value = {"success": True, "ok": True}
            await record("dj_moments_v1")
            await publish()
            self.assertEqual(legacy.await_count, 1 if client_type == "ios" else 0)
            self.assertEqual(calls, [])
            await record("ask_dj")
            neutral.invalidate()
            with self.assertLogs("custom_components.djconnect.push", level="DEBUG") as evidence:
                await publish()
            self.assertEqual(evidence.output, [
                "DEBUG:custom_components.djconnect.push:DJConnect push evidence: "
                f"channel=ask_dj route=ordinary_{client_type} state=provider_accepted provider_status=200",
            ])
            self.assertEqual(legacy.await_count, 1 if client_type == "ios" else 0)
            self.assertEqual([action for action, _ in calls], ["challenge", "dispatch", "status"])

    async def test_portable_moment_ambiguous_dispatch_remains_spent_after_pair_status(self):
        neutral, publication, operation, calls = await self.portable_moment_fixture(lose_dispatch=True)
        producer = self.service._portable_moments
        device = self.runtime.pairing_device_id

        async def current():
            return True

        with self.assertRaisesRegex(SurfacePushError, "surface_issuer_outcome_unknown"):
            await producer.send_once(self.runtime, device, publication, current)
        await neutral.status(self.headers, operation_id=operation, apns_environment="production")
        with self.assertRaisesRegex(SurfacePushError, "portable_moment_already_attempted"):
            await producer.send_once(self.runtime, device, publication, current)
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge", "dispatch"])

    async def test_portable_moment_requires_original_owner_and_current_session_after_challenge(self):
        from dataclasses import replace

        neutral, publication, operation, calls = await self.portable_moment_fixture()
        producer = self.service._portable_moments
        device = self.runtime.pairing_device_id

        async def current():
            return not calls

        with self.assertRaisesRegex(SurfacePushError, "portable_moment_unavailable"):
            await producer.send_once(self.runtime, device, replace(publication, owner_profile_id="other"), current)
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(SurfacePushError, "portable_moment_unavailable"):
            await producer.send_once(self.runtime, device, publication, current)
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge"])
        await neutral.retire(self.headers, operation_id=operation)
        self.assertIsNone(neutral.registered_ios_recipient(self.runtime, device))

    async def test_portable_moment_rejects_unrelated_or_noncanonical_challenge(self):
        changes = {}
        _, publication, _, calls = await self.portable_moment_fixture(
            change_challenge=changes,
        )

        async def current():
            return True

        for field, value in (("event_sha256", "0" * 64), ("challenge", "A" * 42 + "B"),
                             ("pairing_generation", "different-original")):
            with self.subTest(field=field):
                changes.clear()
                changes[field] = value
                with self.assertRaisesRegex(SurfacePushError, "portable_moment_unavailable"):
                    await self.service._portable_moments.send_once(
                        self.runtime, self.runtime.pairing_device_id, publication, current,
                    )
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge"] * 3)

    async def test_portable_moment_late_status_cannot_reopen_locally_retired_pair(self):
        from custom_components.djconnect.native_paired_transport import PREFIX

        neutral, _, operation, calls = await self.portable_moment_fixture()
        transport = self.service.transport
        original_api = transport._post
        saved, release = asyncio.Event(), asyncio.Event()

        async def hold_status(origin, path, body, headers, *, guard, deadline):
            reply = await original_api(origin, path, body, headers, guard=guard, deadline=deadline)
            if path == PREFIX + "status":
                saved.set()
                await release.wait()
                guard()
            return reply

        transport._post = hold_status
        pending = asyncio.create_task(neutral.status(
            self.headers, operation_id=operation, apns_environment="production",
        ))
        try:
            await asyncio.wait_for(saved.wait(), 2)
            await neutral.retire(self.headers, operation_id=operation)
        finally:
            release.set()
            result = await pending
        self.assertEqual(result["state"], "registered")
        self.assertIsNone(neutral.registered_ios_recipient(self.runtime, self.runtime.pairing_device_id))
        self.assertEqual(calls, [])

    async def alert_consent_fixture(self):
        neutral, calls = await self.paired_transport_fixture()
        registered = await neutral.challenge(self.headers, apns_environment="production")
        operation = registered["original"]["operation_id"]
        await neutral.register(self.headers, operation_id=operation, apple_proof={
            "key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ==",
        })
        self.alert_proof_store = fixture.PrivateStore(Path(self.temp.name) / "alert-proof", "synthetic-alert-proof")
        self.service._ordinary_alert_consent._store = lambda: self.alert_proof_store
        return neutral, self.service._ordinary_alert_consent, registered["original"], calls

    def alert_intent(self, original, *, action="register", channel="ask_dj", operation=None, previous=None):
        from uuid import uuid4

        payload = {"version": 1, "action": action, "enabled": action == "register",
                   "operation_id": operation or str(uuid4()), "transport_operation_id": original["operation_id"],
                   "apns_environment": "production", "channel": channel, "previous": previous}
        if action == "register":
            payload.update(apns_token="synthetic-apns-token", private_reply_readback=channel == "ask_dj")
        return payload

    def alert_challenge(self, original):
        return {"version": 1, "audience": "djconnect-ordinary-alert-consent",
                "operation_id": original["operation_id"], "transport_operation_id": original["transport_operation_id"],
                "pairing_generation": original["pairing_generation"],
                "request_sha256": hashlib.sha256(canonical(original).encode()).hexdigest(),
                "nonce": base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
                "deadline_ms": time.time_ns() // 1_000_000 + 4500}

    async def test_ordinary_alert_proof_uses_real_recovered_paired_key_and_opaque_profile(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        from custom_components.djconnect.native_paired_transport import PREFIX
        from custom_components.djconnect.push import app_moment_recipient_binding

        neutral, proofs, pair, calls = await self.alert_consent_fixture()
        neutral.invalidate()
        request = self.alert_intent(pair)
        device = self.runtime.pairing_device_id
        self.assertIsNone(neutral.registered_ios_recipient(self.runtime, device))
        captured = await proofs.capture(self.headers, request)
        original = captured.original
        self.assertEqual(original, {
            "version": 1, "action": "register", "operation_id": request["operation_id"], "channel": "ask_dj",
            "transport_operation_id": pair["operation_id"], "apns_environment": "production",
            "previous": None, "apns_token_sha256": hashlib.sha256(request["apns_token"].encode()).hexdigest(),
            "private_reply_readback": True, "ha_install_id": "synthetic-ha",
            "install_credential_id": "ordinary-credential", "pairing_generation": pair["pairing_generation"],
            "device_id": device, "client_type": "ios",
            "profile_binding": app_moment_recipient_binding(self.hass, self.runtime, device, "ios"),
        })
        self.assertNotIn(request["apns_token"], canonical(original))
        self.assertNotIn("synthetic-owner", canonical(original))
        challenge = self.alert_challenge(original)
        sent = await proofs.sign_challenge(captured, challenge)
        self.assertEqual({key: sent[key] for key in ("version", "original", "challenge")},
                         {"version": 1, "original": original, "challenge": challenge})
        signature = base64.urlsafe_b64decode(sent["core_signature_b64url"] + "==")
        self.assertEqual(len(signature), 64)
        expected = canonical(["DJC-ORDINARY-ALERT-CONSENT-V1", "POST",
                              "/v1/push/native/installation/alerts/consent", challenge, original]).encode()
        register = next(value for path, value in calls if path == PREFIX + "register")
        key = load_der_public_key(base64.b64decode(register["core_public_key_spki_b64"]))
        key.verify(encode_dss_signature(int.from_bytes(signature[:32]),
                                        int.from_bytes(signature[32:])), expected, ec.ECDSA(hashes.SHA256()))
        self.assertEqual(calls[-1][0], PREFIX + "status")
        self.assertEqual(len([path for path, _ in calls if path == PREFIX + "register"]), 1)

    async def test_ordinary_alert_proof_keeps_channels_and_predecessors_distinct(self):
        _, proofs, pair, _ = await self.alert_consent_fixture()
        receipt = {"registration_id": "ordinary-receipt", "consent_generation": "a" * 32}
        old = await proofs.capture(self.headers, self.alert_intent(pair, action="withdraw", previous=receipt))
        moment = await proofs.capture(self.headers, self.alert_intent(
            pair, action="withdraw", channel="dj_moments_v1", previous=receipt,
        ))
        successor = {"registration_id": "ordinary-receipt", "consent_generation": "b" * 32}
        current = await proofs.capture(self.headers, self.alert_intent(pair, action="withdraw", previous=successor))
        with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_unavailable"):
            await proofs.sign_challenge(old, self.alert_challenge(old.original))
        for field, altered in (("previous", receipt), ("channel", "dj_moments_v1"),
                               ("previous", {**successor, "registration_id": "different-receipt"}),
                               ("ha_install_id", "different-ha"),
                               ("device_id", "djconnect-ios-ABCDEF999999"), ("profile_binding", "1" * 64)):
            with self.subTest(field=field):
                with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_unavailable"):
                    await proofs.sign_challenge(current, self.alert_challenge({**current.original, field: altered}))
        moment_signed = await proofs.sign_challenge(moment, self.alert_challenge(moment.original))
        alert_signed = await proofs.sign_challenge(current, self.alert_challenge(current.original))
        self.assertEqual(moment_signed["original"]["channel"], "dj_moments_v1")
        self.assertEqual(alert_signed["original"]["previous"], successor)
        self.assertIsNone(alert_signed["original"]["apns_token_sha256"])
        self.assertFalse(alert_signed["original"]["private_reply_readback"])
        self.assertNotIn("apns_token", alert_signed["original"])

    async def test_ordinary_alert_proof_lost_response_cannot_create_another_signature(self):
        neutral, proofs, pair, _ = await self.alert_consent_fixture()
        request = self.alert_intent(pair)
        captured = await proofs.capture(self.headers, request)
        challenge = self.alert_challenge(captured.original)
        await proofs.sign_challenge(captured, challenge)
        with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_already_signed"):
            await proofs.sign_challenge(captured, challenge)
        neutral.invalidate()
        with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_already_captured"):
            await proofs.capture(self.headers, request)

    async def test_ordinary_alert_proof_requires_original_device_profile_and_supported_platform(self):
        _, proofs, pair, calls = await self.alert_consent_fixture()
        request = self.alert_intent(pair)
        headers = type(self.headers)
        for field, value in (
            ("Authorization", "Bearer SYNTHETIC-WRONG-PAIR"),
            ("X-DJConnect-Device-ID", "djconnect-ios-ABCDEF999999"),
            ("X-DJConnect-Client-Type", "watchos"),
            ("X-DJConnect-Client-Type", "macos"),
        ):
            with self.subTest(field=field, value=value):
                seen = len(calls)
                with self.assertRaises(SurfacePushError):
                    await proofs.capture(headers({**self.headers, field: value}), request)
                self.assertEqual(len(calls), seen)
        captured = await proofs.capture(self.headers, request)
        await self.profiles.async_create_profile("Other synthetic profile", profile_id="other-synthetic")
        await self.profiles.async_upsert_device(self.runtime.pairing_device_id, "ios",
                                               linked_profile_id="other-synthetic")
        with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_unavailable"):
            await proofs.sign_challenge(captured, self.alert_challenge(captured.original))

    async def test_ordinary_alert_proof_refuses_implicit_opt_in_and_tokens_on_withdrawal(self):
        _, proofs, pair, _ = await self.alert_consent_fixture()
        receipt = {"registration_id": "ordinary-receipt", "consent_generation": "a" * 32}
        withdrawal = self.alert_intent(pair, action="withdraw", previous=receipt)
        registering = self.alert_intent(pair)
        for request in (
            {**withdrawal, "apns_token": "temporary-raw-provider-token"},
            {**withdrawal, "previous": None},
            {**withdrawal, "enabled": True},
            {**registering, "enabled": 1},
            {**registering, "channel": "dj_moments_v1", "private_reply_readback": True},
        ):
            with self.assertRaisesRegex(SurfacePushError, "invalid_request"):
                await proofs.capture(self.headers, request)

    async def test_ordinary_alert_retry_only_when_exact_request_was_not_dispatched(self):
        await self._prove_ordinary_alert_retry_before_dispatch()

    async def test_ordinary_alert_retry_when_only_the_challenge_response_was_lost(self):
        await self._prove_ordinary_alert_retry_before_dispatch(lost_challenge=True)

    async def _prove_ordinary_alert_retry_before_dispatch(self, *, lost_challenge=False):
        neutral, proofs, pair, _ = await self.alert_consent_fixture()
        request = self.alert_intent(pair)
        transport = self.service.transport
        existing = transport._post
        switches = []
        prefix = "/v1/push/native/installation/alerts/consent"

        async def unavailable(origin, path, body, headers, *, guard, deadline):
            if not path.startswith(prefix):
                return await existing(origin, path, body, headers, guard=guard, deadline=deadline)
            guard()
            switches.append(path)
            self.assertEqual(path, prefix + "/challenge")
            if lost_challenge:
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            return pair_fixture.SimpleNamespace(status=503, body={"error": "ordinary_alert_consent_unavailable"})

        transport._post = unavailable
        view = self.views["native-alert-consent"]
        raw = json.dumps(request).encode()

        def incoming(data=raw, **headers):
            return pair_fixture.SimpleNamespace(raw_path=view.url, content=pair_fixture.Body(data),
                content_length=len(data), headers=type(self.headers)({**self.headers,
                    "Content-Type": "application/json", **headers}))

        async def submit(data=raw):
            response = await view.post(incoming(data))
            return response.status, json.loads(response.body)

        support = await view.get(incoming())
        self.assertEqual((support.status, json.loads(support.body)),
                         (200, {"version": 1, "not_dispatched_readback": True}))
        denied = await view.get(incoming(**{"X-DJConnect-Device-ID": "djconnect-ios-ABCDEF999999"}))
        self.assertIn(denied.status, (401, 403))
        self.assertEqual(await submit(), (409, {
            "error": "ordinary_alert_not_dispatched", "operation_id": request["operation_id"],
        }))
        self.assertEqual(switches, [prefix + "/challenge"])
        self.assertFalse(Path(self.alert_proof_store.path).exists())
        self.assertEqual(await submit(), (409, {"error": "ordinary_alert_consent_already_captured"}))
        self.assertEqual(switches, [prefix + "/challenge"])
        next_request = self.alert_intent(pair)
        captured = await proofs.capture(self.headers, next_request)
        proof = await proofs.sign_challenge(captured, self.alert_challenge(captured.original))
        await proofs._remember(captured, proof)
        restarted = type(proofs)(neutral)
        restarted._store = lambda: self.alert_proof_store
        self.service._ordinary_alert_consent = restarted
        self.assertEqual(await submit(json.dumps(next_request).encode()), (502, {
            "error": "ordinary_alert_consent_unavailable",
        }))
        self.assertEqual(switches, [prefix + "/challenge"] * 2)

    async def test_ordinary_alert_rotation_recovers_the_exact_reply_without_resending(self):
        from uuid import uuid4

        neutral, proofs, pair, _ = await self.alert_consent_fixture()
        request = {"version": 1, "action": "rotate", "operation_id": str(uuid4()),
                   "transport_operation_id": pair["operation_id"], "apns_environment": "production",
                   "previous_registration_id": "opaque-old-recipient", "apns_token": "a1b2c3d4"}
        transport = self.service.transport
        existing = transport._post
        exchanges = []
        sent_proof = None
        prefix = "/v1/push/native/installation/alerts/consent"

        async def relay(origin, path, body, headers, *, guard, deadline):
            nonlocal sent_proof
            if not path.startswith(prefix):
                return await existing(origin, path, body, headers, guard=guard, deadline=deadline)
            guard()
            self.assertEqual(origin, "https://api.djconnect.dev")
            self.assertEqual(headers, {"Authorization": "Bearer " + TOKEN})
            exchanges.append(path)
            if path == prefix + "/challenge":
                self.assertEqual(body["action"], "rotate")
                self.assertEqual(body["previous_registration_id"], request["previous_registration_id"])
                self.assertEqual(body["apns_token_sha256"], hashlib.sha256(request["apns_token"].encode()).hexdigest())
                self.assertNotIn("channel", body)
                self.assertNotIn(request["apns_token"], canonical(body))
                return pair_fixture.SimpleNamespace(status=200, body=self.alert_challenge(body))
            if path == prefix:
                self.assertEqual(set(body), {"proof", "apns_token"})
                self.assertEqual(body["apns_token"], request["apns_token"])
                sent_proof = body["proof"]
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            self.assertEqual(path, prefix + "/status")
            self.assertEqual(body, sent_proof)
            return pair_fixture.SimpleNamespace(status=200, body={
                "version": 1, "state": "rotated", "operation_id": request["operation_id"],
                "pairing_generation": pair["pairing_generation"], "registration_id": "opaque-new-recipient",
                "recipient_generation": 2,
            })

        transport._post = relay
        view = self.views["native-alert-consent"]
        raw = json.dumps(request).encode()

        async def submit(headers):
            response = await view.post(pair_fixture.SimpleNamespace(
                raw_path=view.url, content=pair_fixture.Body(raw), content_length=len(raw),
                headers=type(self.headers)({**headers, "Content-Type": "application/json"}),
            ))
            return response.status, json.loads(response.body)

        self.assertEqual(view.url, "/api/djconnect/v1/push/native/installation/alerts/consent")
        denied, _ = await submit({**self.headers, "X-DJConnect-Device-ID": "djconnect-ios-ABCDEF999999"})
        self.assertIn(denied, (401, 403))
        self.assertEqual(exchanges, [])
        status, receipt = await submit(self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(receipt["state"], "rotated")
        self.assertEqual(receipt["registration_id"], "opaque-new-recipient")
        self.assertEqual(exchanges, [prefix + "/challenge", prefix, prefix + "/status"])
        self.assertEqual(await submit(self.headers), (409, {"error": "ordinary_alert_consent_already_captured"}))
        saved = Path(self.alert_proof_store.path).read_text()
        self.assertNotIn(TOKEN, saved)
        self.assertNotIn(request["apns_token"], saved)
        neutral.invalidate()
        restarted = type(proofs)(neutral)
        restarted._store = lambda: self.alert_proof_store
        self.service._ordinary_alert_consent = restarted

        view = self.views["native-alert-consent-status"]
        original_status = {"version":1,"operation_id":request["operation_id"],
                           "transport_operation_id":pair["operation_id"],"apns_environment":"production"}

        async def readback(body):
            payload = json.dumps(body).encode()
            response = await view.post(pair_fixture.SimpleNamespace(
                raw_path=view.url, content=pair_fixture.Body(payload), content_length=len(payload),
                headers=type(self.headers)({**self.headers, "Content-Type": "application/json"}),
            ))
            return response.status, json.loads(response.body)

        self.assertEqual(view.url, "/api/djconnect/v1/push/native/installation/alerts/consent/status")
        self.assertEqual(await readback(original_status), (200, receipt))
        self.assertNotEqual((await readback({**original_status,"transport_operation_id":"different-transport"}))[0], 200)
        self.assertNotEqual((await readback({**original_status,"operation_id":str(uuid4())}))[0], 200)
        await self.profiles.async_create_profile("Other synthetic profile", profile_id="other-synthetic")
        await self.profiles.async_upsert_device(self.runtime.pairing_device_id,"ios",linked_profile_id="other-synthetic")
        self.assertNotEqual((await readback(original_status))[0], 200)
        self.assertEqual(exchanges, [prefix + "/challenge", prefix, prefix + "/status", prefix + "/status"])

    async def test_ordinary_alert_rotation_is_separate_from_channel_state(self):
        from uuid import uuid4

        _, proofs, pair, _ = await self.alert_consent_fixture()
        rotation = {"version": 1, "action": "rotate", "operation_id": str(uuid4()),
                    "transport_operation_id": pair["operation_id"], "apns_environment": "production",
                    "previous_registration_id": "opaque-old-recipient", "apns_token": "a1b2c3d4"}
        for request in (
            {**rotation, "enabled": True},
            {**rotation, "channel": "ask_dj"},
            {**rotation, "previous_registration_id": None},
        ):
            with self.assertRaisesRegex(SurfacePushError, "invalid_request"):
                await proofs.capture(self.headers, request)
        captured_rotation = await proofs.capture(self.headers, rotation)
        previous = {"registration_id": "opaque-old-recipient", "consent_generation": "a" * 32}
        captured_off = await proofs.capture(self.headers, self.alert_intent(pair, action="withdraw", previous=previous))
        signed_off = await proofs.sign_challenge(captured_off, self.alert_challenge(captured_off.original))
        signed_rotation = await proofs.sign_challenge(captured_rotation, self.alert_challenge(captured_rotation.original))
        self.assertEqual(signed_off["original"]["previous"], previous)
        self.assertIsNone(signed_off["original"]["apns_token_sha256"])
        self.assertNotIn("previous", signed_rotation["original"])
        self.assertNotIn("channel", signed_rotation["original"])

    async def test_ordinary_alert_proof_rejects_locally_retired_neutral_original(self):
        neutral, proofs, pair, calls = await self.alert_consent_fixture()
        request = self.alert_intent(pair)
        captured = await proofs.capture(self.headers, request)
        await neutral.retire(self.headers, operation_id=pair["operation_id"])
        count = len(calls)
        with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_unavailable"):
            await proofs.sign_challenge(captured, self.alert_challenge(captured.original))
        with self.assertRaisesRegex(SurfacePushError, "ordinary_alert_consent_unavailable"):
            await proofs.capture(self.headers, self.alert_intent(pair))
        self.assertEqual(len(calls), count)

    async def test_iphone_first_widget_challenge_survives_status_write(self):
        await self.production()
        changed = self._change_cache_during_next_resolve()
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        self.assertEqual(len(changed), 1)
        self.assertEqual(sum(path.endswith("/publisher/operation") for path, _ in self.production_calls), 1)
        self.assertEqual(sum(path.endswith("/key/challenge") for path, _ in self.production_calls), 1)
        status, receipt = await self.post("register", operation_id=challenge["operation_id"],
                                          apple_proof=self.proof())
        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt["state"], "registered")

    async def test_iphone_paired_transport_challenge_survives_status_write(self):
        neutral, calls = await self.paired_transport_fixture()
        changed = self._change_cache_during_next_resolve()
        result = await neutral.challenge(self.headers, apns_environment="production")
        self.assertEqual(len(changed), 1)
        self.assertEqual(result["original"]["client_type"], "ios")
        self.assertEqual([path.rsplit("/", 1)[-1] for path, _ in calls], ["challenge"])
        receipt = await neutral.register(
            self.headers, operation_id=result["original"]["operation_id"],
            apple_proof={"key_id_b64": "A"*43+"=", "proof_b64": "QQ=="},
        )
        self.assertEqual(receipt["state"], "registered")
        self.assertEqual([path.rsplit("/", 1)[-1] for path, _ in calls], ["challenge", "register"])

    async def test_iphone_paired_transport_rejects_replaced_credential_during_status_write(self):
        neutral, calls = await self.paired_transport_fixture()
        changed = self._change_cache_during_next_resolve(replace_credential=True)
        with self.assertRaises(SurfacePushError):
            await neutral.challenge(self.headers, apns_environment="production")
        self.assertEqual(len(changed), 1)
        self.assertEqual(calls, [])
        self.assertEqual(neutral._attempts, {})

    async def test_iphone_cache_recovery_does_not_replace_the_original_profile(self):
        neutral, calls = await self.paired_transport_fixture()

        async def change_profile():
            await self.profiles.async_create_profile("Successor", profile_id="synthetic-successor")
            await self.profiles.async_upsert_device(
                self.runtime.pairing_device_id, "ios", linked_profile_id="synthetic-successor",
            )

        changed = self._change_cache_during_next_resolve(on_resolve=change_profile)
        with self.assertRaises(SurfacePushError):
            await neutral.challenge(self.headers, apns_environment="production")
        self.assertEqual(len(changed), 1)
        self.assertEqual(calls, [])
        self.assertEqual(neutral._attempts, {})

    def _change_cache_during_next_resolve(self, *, replace_credential=False, on_resolve=None):
        from custom_components.djconnect.const import CONF_DJCONNECT_INSTALL_TOKEN, CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        transport = self.service.transport
        post = transport._post
        changed = []

        async def cache_during_resolve(origin, path, body, headers, *, guard, deadline):
            if path.endswith("/resolve") and not changed:
                persist_pair_cache(
                    self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                    field=CONF_LAST_DEVICE_STATUS, value={"ready": True},
                )
                if replace_credential:
                    self.entry.options = {**self.entry.options, CONF_DJCONNECT_INSTALL_TOKEN: "djci_" + "Z" * 43}
                changed.append(path)
                if on_resolve is not None:
                    await on_resolve()
            return await post(origin, path, body, headers, guard=guard, deadline=deadline)

        capture = patch.object(transport, "_post", side_effect=cache_during_resolve)
        capture.start()
        self.addCleanup(capture.stop)
        return changed

    async def _alert_capability(self, version="2", *, expected=200, extra=None, body=False):
        view = self.views["native-alert-consent"]
        headers = type(self.headers)({**self.headers, **(extra or {})})
        if version is not None:
            headers["X-DJConnect-Alert-Consent-Contract"] = version
        response = await view.get(pair_fixture.SimpleNamespace(
            raw_path=view.url, can_read_body=body, headers=headers))
        self.assertEqual(response.status, expected)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return json.loads(response.body)

    async def _recover_alert_transport(self):
        _, terminal = await self.retire_widget_for_v2()
        status, _ = await self.widget_consent_v2(enabled=True, expected_revision=0, expected_epoch=terminal)
        self.assertEqual(status, 200)
        self.assertTrue(self.runtime.surface_pair_registration.widget_only)
        await self._alert_capability(None, expected=503)
        support = await self._alert_capability()
        epoch = support.pop("alert_transport_epoch")
        self.assertEqual(support, {"version": 2, "not_dispatched_readback": True})
        self.assertRegex(epoch, r"^[a-f0-9]{64}$")
        if self.headers["X-DJConnect-Client-Type"] == "ios":
            _, activity = await self.activity_v2()
            self.assertFalse(activity["enabled"])
            self.assertEqual(epoch, activity["activity_transport_epoch"])
        return type(self.headers)({**self.headers, "X-DJConnect-Alert-Transport-Epoch": epoch})

    async def test_recovered_alert_capability_only_reads_an_existing_generation(self):
        neutral, calls = await self.paired_transport_fixture()
        self.assertEqual(await self._alert_capability(None), {"version": 1, "not_dispatched_readback": True})
        self.assertEqual(await self._alert_capability(), {"version": 2, "not_dispatched_readback": True})
        await self._alert_capability(["2", "2"], expected=400)
        headers = await self._recover_alert_transport()
        self.assertEqual((await self._alert_capability())["alert_transport_epoch"],
                         headers["X-DJConnect-Alert-Transport-Epoch"])
        self.assertIsNone(neutral.registered_ios_recipient(self.runtime, self.runtime.pairing_device_id))
        self.assertFalse(calls)

    async def test_recovered_alert_discovery_restores_only_committed_runtime_without_widget_read(self):
        from tests.test_push_channel_status import PushChannelStatusTests

        _, calls = await self.paired_transport_fixture()
        headers = await self._recover_alert_transport()
        epoch = headers["X-DJConnect-Alert-Transport-Epoch"]
        alert = "X-DJConnect-Alert-Transport-Epoch"
        activity = "X-DJConnect-Activity-Transport-Epoch"
        original = self.runtime.surface_pair_registration
        snapshot = await PushChannelStatusTests._database_snapshot(self)
        self.runtime.surface_pair_registration = None
        self.runtime.surface_registration_retirement = pair_fixture.fixtures.PairingRetirement()
        for selectors in ({alert: epoch}, {activity: epoch}, {alert: epoch, activity: epoch}):
            await self._alert_capability(expected=400, extra=selectors)
        await self._alert_capability(expected=400, body=True)
        await self._alert_capability(expected=401, extra={"Authorization": "Bearer synthetic-other"})
        self.assertIsNone(self.runtime.surface_pair_registration)
        self.assertEqual((await self._alert_capability())["alert_transport_epoch"], epoch)
        restored = self.runtime.surface_pair_registration
        self.assertTrue(restored.widget_only)
        self.assertEqual(restored.binding, original.binding)
        self.assertEqual(restored.acknowledgement, original.acknowledgement)
        self.assertEqual(await PushChannelStatusTests._database_snapshot(self), snapshot)
        self.assertFalse(calls)

    async def test_recovered_alert_never_inherits_retired_transport_or_prior_channel_receipt(self):
        neutral, proofs, prior, calls = await self.alert_consent_fixture()
        device = self.runtime.pairing_device_id
        self.assertIsNotNone(neutral.registered_ios_recipient(self.runtime, device))
        intent = self.alert_intent(prior)
        capture = await proofs.capture(self.headers, intent)
        await proofs._remember(capture, await proofs.sign_challenge(capture, self.alert_challenge(capture.original)))
        headers = await self._recover_alert_transport()
        before = len(calls)
        self.assertTrue(await proofs.has_channel_claim(self.runtime, device, "ask_dj"))
        self.assertIsNone(neutral.registered_ios_recipient(self.runtime, device))
        with self.assertRaises(SurfacePushError):
            await neutral.restore_committed_alert_recipient(self.runtime, device, "ios")
        with self.assertRaises(SurfacePushError):
            await proofs.status(headers, {k: intent[k] for k in (
                "version", "operation_id", "transport_operation_id", "apns_environment")})
        self.assertEqual(len(calls), before)

    async def _scoped_alert_post(self, view, headers, body, *, allowed=True):
        raw = canonical({"version": 1, **body}).encode()
        response = await view.post(pair_fixture.SimpleNamespace(
            raw_path=view.url, content=pair_fixture.Body(raw), content_length=len(raw),
            headers=type(self.headers)({**headers, "Content-Type": "application/json"})))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(response.status, (200,) if allowed else (400, 403, 409, 503))
        return json.loads(response.body)

    def _wrong_alert_scopes(self, epoch):
        name = "X-DJConnect-Alert-Transport-Epoch"
        activity = "X-DJConnect-Activity-Transport-Epoch"
        wrong = ("0" if epoch[0] != "0" else "1") + epoch[1:]
        return (self.headers, {**self.headers, name: wrong}, {**self.headers, name: [epoch, epoch]},
                {**self.headers, activity: epoch, name: epoch})

    async def test_recovered_alert_transport_checks_generation_on_every_step_and_after_detachment(self):
        from custom_components.djconnect.native_pair_enrollment_http import NativePairedTransportView

        neutral, calls = await self.paired_transport_fixture()
        headers = await self._recover_alert_transport()
        epoch = headers["X-DJConnect-Alert-Transport-Epoch"]

        async def submit(action, **payload):
            view = NativePairedTransportView(self.hass, action)
            before = len(calls)
            for wrong in self._wrong_alert_scopes(epoch):
                await self._scoped_alert_post(view, wrong, payload, allowed=False)
            self.assertEqual(len(calls), before)
            return await self._scoped_alert_post(view, headers, payload)

        self.assertEqual(await submit("bootstrap"), {"version": 1, "state": "ready"})
        original = (await submit("challenge", apns_environment="sandbox"))["original"]
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        self.assertEqual((await submit("register", operation_id=operation, apple_proof=proof))["state"], "registered")
        self.assertEqual((await submit("status", operation_id=operation, apns_environment="sandbox"))["state"],
                         "registered")
        self.assertFalse((await self.activity_v2())[1]["enabled"])
        self.assertTrue((await self.widget_consent_v2())[1]["enabled"])

        await self._detach_recovered_alert()
        before = len(calls)
        await self._alert_capability(expected=403)
        with self.assertRaises(SurfacePushError):
            await neutral.status(headers, operation_id=operation, apns_environment="sandbox")
        self.assertEqual(len(calls), before)

    async def test_recovered_alert_consent_requires_own_channel_and_readback_despite_activity(self):
        post, epoch, _, calls = await self._activity_transport_fixture()
        headers = {**self.headers, "X-DJConnect-Alert-Transport-Epoch": epoch}
        activity = {**self.headers, "X-DJConnect-Activity-Transport-Epoch": epoch}
        original = (await post("challenge", apns_environment="production"))["original"]
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        await post("register", operation_id=operation, apple_proof=proof)
        self.assertEqual((await self._alert_capability())["alert_transport_epoch"], epoch)
        neutral = self.service._paired_transport
        neutral.invalidate()
        status = await neutral.status(type(self.headers)(headers), operation_id=operation, apns_environment="production")
        self.assertEqual(status["state"], "registered")
        controller = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "alert-proof", "synthetic-alert-proof")
        controller._store = lambda: store
        device = self.runtime.pairing_device_id
        for channel in ("ask_dj", "dj_moments_v1"):
            self.assertFalse(await controller.has_channel_claim(self.runtime, device, channel))

        exchanges = self._stub_alert_relay(original)

        async def scoped(name, data):
            view = self.views[name]
            count = len(exchanges)
            for wrong in (*self._wrong_alert_scopes(epoch), activity):
                await self._scoped_alert_post(view, wrong, data, allowed=False)
            self.assertEqual(len(exchanges), count)
            return await self._scoped_alert_post(view, headers, data)

        receipts = {}
        for channel in ("ask_dj", "dj_moments_v1"):
            intent = self.alert_intent(original, channel=channel)
            self.assertFalse(await controller.has_channel_claim(self.runtime, device, channel))
            receipts[channel] = await scoped("native-alert-consent", intent)
            self.assertEqual((receipts[channel]["state"], receipts[channel]["channel"]), ("registered", channel))
            self.assertTrue(await controller.has_channel_claim(self.runtime, device, channel))
            neutral.invalidate()
            lookup = {k: intent[k] for k in ("operation_id", "transport_operation_id", "apns_environment")}
            self.assertEqual(await scoped("native-alert-consent-status", lookup), receipts[channel])
        withdraw = self.alert_intent(original, action="withdraw", previous={
            k: receipts["ask_dj"][k] for k in ("registration_id", "consent_generation")})
        self.assertEqual((await scoped("native-alert-consent", withdraw))["state"], "withdrawn")
        self.assertEqual(await scoped("native-alert-consent-status", lookup), receipts["dj_moments_v1"])
        self.assertTrue((await self.activity_v2())[1]["enabled"])
        self.assertTrue((await self.widget_consent_v2())[1]["enabled"])
        self.assertEqual(sum(path.endswith("/register") for path, _ in calls), 1)

    async def _detach_recovered_alert(self):
        def detach(tx):
            tx.execute("UPDATE djconnect_native_widget_epochs SET ordinary_binding=? WHERE entry_id=?",
                       ("0" * 64, self.entry.entry_id))

        await self.persistence.async_in_transaction(detach)

    def _stub_alert_relay(self, original):
        operation = original["operation_id"]
        prefix = "/v1/push/native/installation/alerts/consent"
        previous = self.service.transport._post
        exchanges = []

        async def relay(origin, path, body, headers, *, guard, deadline):
            if not path.startswith(prefix):
                return await previous(origin, path, body, headers, guard=guard, deadline=deadline)
            guard()
            self.assertEqual(headers, {"Authorization": "Bearer " + TOKEN})
            exchanges.append(path)
            if path == prefix + "/challenge":
                return pair_fixture.SimpleNamespace(status=200, body=self.alert_challenge(body))
            payload = (body.get("proof") or body)["original"]
            self.assertEqual(payload["transport_operation_id"], operation)
            self.assertEqual(payload["pairing_generation"], original["pairing_generation"])
            channel = payload["channel"]
            return pair_fixture.SimpleNamespace(status=200, body={
                "version": 1, "state": "registered" if payload["action"] == "register" else "withdrawn",
                "operation_id": payload["operation_id"], "pairing_generation": original["pairing_generation"],
                "registration_id": "opaque-recipient", "channel": channel,
                "consent_generation": ("a" if channel == "ask_dj" else "b") * 32,
            })

        self.service.transport._post = relay
        return exchanges

    async def _recovered_alert_fixture(self):
        neutral, paired_calls = await self.paired_transport_fixture()
        headers = await self._recover_alert_transport()
        original = (await neutral.challenge(headers, apns_environment="production"))["original"]
        await neutral.register(headers, operation_id=original["operation_id"], apple_proof={
            "key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="})
        controller = self.service._ordinary_alert_consent
        store = fixture.PrivateStore(Path(self.temp.name) / "alert-proof", "synthetic-alert-proof")
        controller._store = lambda: store
        return controller, headers, original, self._stub_alert_relay(original), paired_calls

    async def test_recovered_alert_renewal_retains_other_channel_and_withdrawal_after_expiry(self):
        controller, headers, original, calls, paired = await self._recovered_alert_fixture()
        device = self.runtime.pairing_device_id
        receipts = {}
        for channel in ("ask_dj", "dj_moments_v1"):
            intent = self.alert_intent(original, channel=channel)
            receipts[channel] = await controller.submit(headers, intent)

        def withdrawal(channel):
            previous = {k: receipts[channel][k] for k in ("registration_id", "consent_generation")}
            return self.alert_intent(original, action="withdraw", channel=channel, previous=previous)

        receipts["ask_dj"] = await controller.submit(headers, withdrawal("ask_dj"))
        self.assertEqual(receipts["ask_dj"]["state"], "withdrawn")
        # Only the historical pair expiry has passed. The same independently
        # verified paired original is still current at the simulated Relay.
        store = controller._store()
        records = await store.async_load()
        self.assertEqual(len(records), 2)
        for row in records.values():
            row["pair_expires_at_ms"] = controller.neutral._wall_ms() - 1
        await store.async_save(records)
        controller.neutral.invalidate()

        async def read_exact(channel):
            lookup = {"version": 1, "operation_id": receipts[channel]["operation_id"],
                      "transport_operation_id": original["operation_id"], "apns_environment": "production"}
            initial = len(paired)
            self.assertEqual(await controller.status(headers, lookup), receipts[channel])
            self.assertEqual([path.rsplit("/", 1)[-1] for path, _ in paired[initial:]], ["status"])
            self.assertEqual(paired[-1][1]["operation_id"], original["operation_id"])
            self.assertTrue(calls[-1].endswith("/status"))

        with self.subTest("original enabled receipt"):
            await read_exact("dj_moments_v1")
        self.assertEqual((await controller.submit(headers, withdrawal("dj_moments_v1")))["state"], "withdrawn")
        self.assertTrue(await controller.has_channel_claim(self.runtime, device, "ask_dj"))
        await read_exact("ask_dj")
        self.assertEqual(sum(path.endswith("/consent") for path in calls), 4)

    async def test_recovered_alert_detachment_after_remember_blocks_apply(self):
        controller, headers, original, calls, _ = await self._recovered_alert_fixture()
        remember = controller._remember

        async def detach_after_remember(capture, proof):
            await remember(capture, proof)
            await self._detach_recovered_alert()

        with patch.object(controller, "_remember", detach_after_remember), self.assertRaises(SurfacePushError):
            await controller.submit(headers, self.alert_intent(original))
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge"])

    async def test_recovered_alert_detachment_before_apply_reply_blocks_success(self):
        controller, headers, original, calls, _ = await self._recovered_alert_fixture()
        post = self.service.transport.post_alert_consent

        async def detach_after_apply(action, *args, **kwargs):
            result = await post(action, *args, **kwargs)
            if action == "apply":
                await self._detach_recovered_alert()
            return result

        with (patch.object(self.service.transport, "post_alert_consent", detach_after_apply),
              self.assertRaises(SurfacePushError)):
            await controller.submit(headers, self.alert_intent(original, channel="dj_moments_v1"))
        self.assertEqual([path.rsplit("/", 1)[-1] for path in calls], ["challenge", "consent"])

    async def _activity_transport_fixture(self):
        from custom_components.djconnect.native_pair_enrollment_http import NativePairedTransportView

        neutral, calls = await self.paired_transport_fixture()
        _, terminal = await self.retire_widget_for_v2()
        widget = await self.widget_consent_v2(enabled=True, expected_revision=0, expected_epoch=terminal)
        self.assertEqual(widget[0], 200)
        self.assertTrue(self.runtime.surface_pair_registration.widget_only)
        status, initial = await self.activity_v2()
        self.assertEqual((status, initial["enabled"], initial["revision"]), (200, False, 0))
        epoch = initial["activity_transport_epoch"]
        self.assertEqual(epoch, initial["consent_epoch"])

        async def post(action, *, scope=epoch, expected=200, **payload):
            view = NativePairedTransportView(self.hass, action)
            raw = canonical({"version": 1, **payload}).encode()
            headers = {**self.headers, "Content-Type": "application/json"}
            if scope is not None:
                headers["X-DJConnect-Activity-Transport-Epoch"] = scope
            response = await view.post(pair_fixture.SimpleNamespace(
                raw_path=view.url, content=pair_fixture.Body(raw), content_length=len(raw),
                headers=type(self.headers)(headers)))
            body = json.loads(response.body)
            self.assertEqual(response.status, expected, (action, body.get("error")))
            if expected != 200:
                self.assertEqual(set(body), {"error"})
            self.assertIsNone(neutral.registered_ios_recipient(self.runtime, self.runtime.pairing_device_id))
            return body

        await post("bootstrap", expected=403)
        await post("challenge", expected=403, apns_environment="sandbox")
        self.assertFalse(calls)
        status, enabled = await self.activity_v2(enabled=True, expected_revision=0, expected_epoch=epoch)
        self.assertEqual((status, enabled["enabled"], enabled["activity_transport_epoch"]), (200, True, epoch))
        return post, epoch, widget[1]["consent_epoch"], calls

    async def test_activity_transport_needs_exact_header_at_each_step_and_never_grants_alerts(self):
        from custom_components.djconnect.native_paired_transport import PREFIX

        post, epoch, widget_epoch, calls = await self._activity_transport_fixture()
        environment = {"apns_environment": "sandbox"}

        async def scoped(action, **payload):
            for scope, status in ((None, 503), (widget_epoch, 403), ([epoch, epoch], 400)):
                await post(action, scope=scope, expected=status, **payload)
            return await post(action, **payload)

        self.assertEqual(await scoped("bootstrap"), {"version": 1, "state": "ready"})
        first = await scoped("challenge", **environment)
        operation = first["original"]["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        receipt = await scoped("register", operation_id=operation, apple_proof=proof)
        self.assertEqual((receipt["state"], receipt["operation_id"]), ("registered", operation))
        status = await scoped("status", operation_id=operation, **environment)
        self.assertEqual(status["state"], "registered")
        self.assertEqual((await self.activity_v2(enabled=False, expected_revision=1, expected_epoch=epoch))[0], 200)
        await post("bootstrap", expected=403)
        await post("challenge", expected=403, **environment)
        await post("register", expected=403, operation_id=operation, apple_proof=proof)
        await post("status", expected=403, operation_id=operation, **environment)
        self.assertEqual([path for path, _ in calls], [PREFIX + action for action in
            ("challenge", "register", "status")])
        self.assertTrue((await self.widget_consent_v2())[1]["enabled"])

    async def test_activity_transport_reenabling_cannot_complete_pre_withdrawal_challenge(self):
        from custom_components.djconnect.native_paired_transport import PREFIX

        post, epoch, _, calls = await self._activity_transport_fixture()
        first = await post("challenge", apns_environment="sandbox")
        operation = first["original"]["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        self.assertEqual((await self.activity_v2(enabled=False, expected_revision=1, expected_epoch=epoch))[0], 200)
        # No transport request in the OFF window can help retire the old attempt.
        status, enabled = await self.activity_v2(enabled=True, expected_revision=2, expected_epoch=epoch)
        self.assertEqual((status, enabled["activity_transport_epoch"], enabled["revision"]), (200, epoch, 3))
        await post("register", expected=409, operation_id=operation, apple_proof=proof)
        await post("challenge", expected=409, apns_environment="sandbox")
        self.assertEqual(calls[0][0], PREFIX + "challenge")
        self.assertEqual({path for path, _ in calls[1:]}, {PREFIX + "status"})
        self.paired_status_state = "expired"
        successor = await post("challenge", apns_environment="sandbox")
        self.assertNotEqual(successor["original"]["operation_id"], operation)
        await post("register", expected=409, operation_id=operation, apple_proof=proof)

    async def test_activity_transport_late_registration_cannot_outlive_off(self):
        from custom_components.djconnect.native_paired_transport import PREFIX

        post, epoch, _, calls = await self._activity_transport_fixture()
        first = await post("challenge", apns_environment="sandbox")
        operation = first["original"]["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        api = self.service.transport._post

        async def withdraw_before_reply(origin, path, body, headers, *, guard, deadline):
            reply = await api(origin, path, body, headers, guard=guard, deadline=deadline)
            if path == PREFIX + "register":
                self.assertEqual(reply.body["state"], "registered")
                off = await self.activity_v2(enabled=False, expected_revision=1, expected_epoch=epoch)
                self.assertEqual(off[0], 200)
            return reply

        self.service.transport._post = withdraw_before_reply
        await post("register", expected=403, operation_id=operation, apple_proof=proof)
        self.assertFalse((await self.activity_v2())[1]["enabled"])
        self.assertEqual([path for path, _ in calls], [PREFIX + "challenge", PREFIX + "register"])

    async def test_neutral_pair_uses_own_core_key_without_widget_and_retires_exact_original(self):
        from custom_components.djconnect.native_paired_transport import PREFIX
        from custom_components.djconnect.push import app_moment_recipient_binding
        emitter, calls = await self.paired_transport_fixture()
        self.assertEqual((await self.widget_consent(enabled=False, expected_revision=1))[0], 200)
        first = await emitter.challenge(self.headers, apns_environment="sandbox")
        self.assertEqual(first, await emitter.challenge(self.headers, apns_environment="sandbox"))
        original = first["original"]
        operation = original["operation_id"]
        device = self.runtime.pairing_device_id
        recipient = app_moment_recipient_binding(self.hass, self.runtime, device, "ios")
        self.assertEqual(original["owner_binding"], hashlib.sha256(canonical(
            ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", "synthetic-ha", recipient]).encode()).hexdigest())
        self.assertEqual(original["device_binding"], hashlib.sha256(canonical(
            ["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", "synthetic-ha", "ios", device]).encode()).hexdigest())
        self.assertFalse(Path(self.key_store.path).exists())
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        receipt = await emitter.register(self.headers, operation_id=operation, apple_proof=proof)
        self.assertEqual(receipt["state"], "registered")
        self.assertEqual(receipt, await emitter.register(self.headers, operation_id=operation, apple_proof=proof))
        self.assertEqual(calls[-1], calls[-2])
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await emitter.register(self.headers, operation_id=operation, apple_proof={**proof, "proof_b64": "Qg=="})
        self.assertEqual(await emitter.retire(self.headers, operation_id=operation), {"version": 1, "state": "retired"})
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await emitter.register(self.headers, operation_id=operation, apple_proof=proof)
        self.assertEqual([path for path, _ in calls], [PREFIX + action for action in
            ("challenge", "challenge", "register", "register", "retire")])

    async def test_neutral_pair_restart_reuses_private_key_but_cannot_reopen_original_clock(self):
        from custom_components.djconnect import native_paired_transport as paired
        emitter, calls = await self.paired_transport_fixture()
        await emitter.challenge(self.headers, apns_environment="sandbox")
        path, = list(Path(self.temp.name).glob("paired-key." + "?" * 64))
        original = path.read_bytes()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        restarted = paired.NativePairedTransport(self.service._installation)
        with patch.object(paired, "_new_signing_key", side_effect=AssertionError("Never replace existing custody")):
            with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
                await restarted.challenge(self.headers, apns_environment="sandbox")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual([path for path, _ in calls], [paired.PREFIX + "challenge", paired.PREFIX + "status"])

    async def test_neutral_expired_apple_recovery_reuses_successor_after_lost_reply(self):
        await self._prove_apple_recovery(None)

    async def test_recovered_selector_from_activity_to_alert_keeps_original_after_expiry(self):
        await self._prove_apple_recovery("activity")

    async def test_recovered_selector_from_alert_to_activity_keeps_original_after_expiry(self):
        await self._prove_apple_recovery("alert")

    async def _prove_apple_recovery(self, first_role):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        from custom_components.djconnect import native_paired_transport as paired

        emitter, calls = await self.paired_transport_fixture()
        initial = successor = self.headers
        if first_role:
            alert = await self._recover_alert_transport()
            epoch = alert["X-DJConnect-Alert-Transport-Epoch"]
            self.assertEqual((await self.activity_v2(enabled=True, expected_revision=0, expected_epoch=epoch))[0], 200)
            activity = {**self.headers, "X-DJConnect-Activity-Transport-Epoch": epoch}
            initial, successor = (alert, activity) if first_role == "alert" else (activity, alert)
        original = (await emitter.challenge(initial, apns_environment="sandbox"))["original"]
        predecessor = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        if first_role:
            with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
                await emitter.register(successor, operation_id=predecessor, apple_proof=proof)
        await emitter.register(initial, operation_id=predecessor, apple_proof=proof)
        core_key = load_der_public_key(base64.b64decode(calls[-1][1]["core_public_key_spki_b64"]))
        previous_api = self.service.transport._post
        expired = int(self.service.wall() * 1000) - 1
        terminal_state = "stale"
        staged = None
        challenges_sent = []

        async def recovery_api(origin, path, body, headers, *, guard, deadline):
            nonlocal staged
            if path == paired.PREFIX + "status" and headers.get("X-DJConnect-Paired-Transport-Status") == "3":
                guard()
                self.assertEqual(body["pair_binding"], original["pair_binding"])
                requested = body["operation_id"]
                if requested == predecessor:
                    state, expires = terminal_state, expired
                elif staged is not None and requested == staged["operation_id"]:
                    state, expires = "pending", staged["expires_at_ms"]
                else:
                    state, expires = "absent", None
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": state,
                    "expires_at_ms": expires})
            if path == paired.PREFIX + "challenge" and "expired_predecessor_id" in body:
                guard()
                self.assertEqual(body["expired_predecessor_id"], predecessor)
                replacement = body["operation_id"]
                self.assertNotEqual(replacement, predecessor)
                unchanged = {key: body[key] for key in original if key != "operation_id"}
                self.assertEqual(unchanged, {key: original[key] for key in unchanged})
                raw = base64.urlsafe_b64decode(body["expired_predecessor_signature_b64url"] + "==")
                transcript = canonical([paired.RECOVER_EXPIRED_EVIDENCE_DOMAIN, "POST", path,
                    replacement, predecessor, body["pair_binding"]]).encode()
                core_key.verify(encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:])),
                    transcript, ec.ECDSA(hashes.SHA256()))
                challenges_sent.append(replacement)
                if staged is None:
                    staged = {"version": 1, "audience": paired.AUDIENCE, "operation_id": replacement,
                        "ha_install_id": "synthetic-ha", "install_credential_id": "ordinary-credential",
                        "challenge_id": "replacement-challenge", "challenge_nonce": "B" * 43,
                        "expires_at_ms": int(self.service.wall() * 1000) + 60_000}
                    raise SurfacePushError("native_transport_unavailable", 503)
                self.assertEqual(staged["operation_id"], replacement)
                return pair_fixture.SimpleNamespace(status=200, body=staged)
            return await previous_api(origin, path, body, headers, guard=guard, deadline=deadline)

        self.service.transport._post = recovery_api
        self.addCleanup(setattr, self.service.transport, "_post", previous_api)
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await emitter.challenge(successor, apns_environment="sandbox", expired_predecessor_id=predecessor)
        self.assertEqual(challenges_sent, [])
        terminal_state = "expired_apple_evidence"
        observed = await emitter.status(successor, operation_id=predecessor, apns_environment="sandbox",
                                        recover_expired_evidence=True)
        self.assertEqual(observed["state"], terminal_state)
        with self.assertRaisesRegex(SurfacePushError, "native_transport_unavailable"):
            await emitter.challenge(successor, apns_environment="sandbox", expired_predecessor_id=predecessor)
        restarted = paired.NativePairedTransport(self.service._installation)
        with patch.object(paired, "_new_signing_key", side_effect=AssertionError("Must keep the paired Core key")):
            resumed = await restarted.challenge(successor, apns_environment="sandbox",
                                                expired_predecessor_id=predecessor)
        self.assertEqual(challenges_sent, [staged["operation_id"]] * 2)
        self.assertEqual(resumed, {"version": 1, "original": {**original, "operation_id": staged["operation_id"]},
                                   "challenge": staged})

    async def test_neutral_renewal_uses_only_api_terminal_expiry_and_stable_pair_and_core_key(self):
        from custom_components.djconnect import native_paired_transport as paired
        emitter, calls = await self.paired_transport_fixture()
        first = (await emitter.challenge(self.headers, apns_environment="sandbox"))["original"]
        operation = first["operation_id"]
        restarted = paired.NativePairedTransport(self.service._installation)
        pending = await restarted.status(self.headers, operation_id=operation, apns_environment="sandbox")
        self.assertEqual(pending["state"], "pending")
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await restarted.challenge(self.headers, apns_environment="sandbox")
        self.paired_status_state = "unknown"
        with self.assertRaisesRegex(SurfacePushError, "native_transport_unavailable"):
            await restarted.challenge(self.headers, apns_environment="sandbox")
        self.paired_status_state = "expired"
        negotiated = await restarted.status(self.headers, operation_id=operation,
                                           apns_environment="sandbox", confirmed_expiry=True)
        self.assertEqual(negotiated, {**pending, "state": "expired_unregistered"})
        successor = (await restarted.challenge(self.headers, apns_environment="sandbox"))["original"]
        self.assertEqual({**successor, "operation_id": operation}, first)
        self.assertNotEqual(successor["operation_id"], operation)
        self.assertEqual((await restarted.status(self.headers, operation_id=operation,
                                                apns_environment="sandbox"))["state"], "expired")
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await restarted.status(self.headers, operation_id="not-an-original", apns_environment="sandbox")
        self.paired_status_state = "retired"
        terminal = paired.NativePairedTransport(self.service._installation)
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await terminal.challenge(self.headers, apns_environment="sandbox")
        self.assertEqual([path for path, _ in calls], [paired.PREFIX + action for action in
            ("challenge", "status", "status", "status", "status", "status", "challenge", "status", "status", "status")])

    async def test_neutral_stale_registered_key_cannot_authorize_replacement(self):
        from custom_components.djconnect import native_paired_transport as paired
        emitter, calls = await self.paired_transport_fixture()
        original = (await emitter.challenge(self.headers, apns_environment="sandbox"))["original"]
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        receipt = await emitter.register(self.headers, operation_id=operation, apple_proof=proof)
        self.assertEqual(receipt["state"], "registered")
        self.paired_status_state = "stale"
        restarted = paired.NativePairedTransport(self.service._installation)
        self.assertEqual((await restarted.status(self.headers, operation_id=operation,
                                                apns_environment="sandbox"))["state"], "stale")
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await restarted.challenge(self.headers, apns_environment="sandbox")
        self.assertEqual([path for path, _ in calls], [paired.PREFIX + action for action in
            ("challenge", "register", "status", "status")])

    async def test_dispatch_refreshes_stale_apple_status_with_the_same_core_key_after_restart(self):
        await self._prove_exact_transport_renewal("ios")

    async def test_mac_dispatch_refreshes_only_the_original_profile_after_restart(self):
        await self._prove_exact_transport_renewal("macos")

    async def test_mac_revoked_install_grant_does_not_restore_or_replace_registration(self):
        await self._prove_exact_transport_renewal("macos", revoke=True)

    async def test_recovered_alert_renews_only_its_original_key_after_restart(self):
        await self._prove_exact_transport_renewal("ios", recovered=True)

    async def _prove_exact_transport_renewal(self, client_type, *, revoke=False, recovered=False):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from cryptography.hazmat.primitives.serialization import load_der_public_key

        from custom_components.djconnect import native_paired_transport as paired
        emitter, calls = await self.paired_transport_fixture(client_type=client_type)
        profile = MAC_PROFILE_FIELDS if client_type == "macos" else {}
        headers = await self._recover_alert_transport() if recovered else self.headers
        start = await emitter.challenge(headers, apns_environment="sandbox", **profile)
        original = start["original"]
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        await emitter.register(headers, operation_id=operation, apple_proof=proof)
        register = calls[-1][1]
        self.paired_status_state = "stale"
        initial_expiry = int(self.service.wall() * 1000) - 1
        renewed_expiry = initial_expiry + 180_000
        original_post = self.service.transport._post
        renewed = False

        async def api(origin, path, body, headers, *, guard, deadline):
            nonlocal renewed
            if path not in {paired.PREFIX + "status", paired.PREFIX + "renew"}:
                return await original_post(origin, path, body, headers, guard=guard, deadline=deadline)
            guard()
            self.assertEqual(body["operation_id"], operation)
            self.assertEqual(body["pair_binding"], original["pair_binding"])
            calls.append((path, body))
            if path.endswith("/renew"):
                self.assertEqual(body["previous_evidence_expires_at_ms"], initial_expiry)
                transcript = canonical([paired.RENEWAL_DOMAIN, "POST", path,
                    operation, original["pair_binding"], initial_expiry]).encode()
                signature = base64.urlsafe_b64decode(body["core_signature_b64url"] + "==")
                key = load_der_public_key(base64.b64decode(register["core_public_key_spki_b64"]))
                key.verify(encode_dss_signature(int.from_bytes(signature[:32]),
                    int.from_bytes(signature[32:])), transcript, ec.ECDSA(hashes.SHA256()))
                if revoke:
                    return pair_fixture.SimpleNamespace(status=403, body={"error": "installation_proof_revoked"})
                renewed = True
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            self.assertEqual(body, {"version": 1, "operation_id": operation, "pair_binding": original["pair_binding"],
                                    **profile})
            return pair_fixture.SimpleNamespace(status=200, body={"version": 1,
                "state": "registered" if renewed else "stale",
                "expires_at_ms": renewed_expiry if renewed else initial_expiry, **profile})

        self.service.transport._post = api
        restarted = paired.NativePairedTransport(self.service._installation)
        readback = await restarted.status(headers, operation_id=operation, apns_environment="sandbox", **profile)
        self.assertEqual(readback["state"], "stale")
        self.assertFalse(renewed)
        if client_type == "macos":
            # The status-only path cannot cause renewal after uncertain consent.
            consent = self.alert_intent(original) | {"apns_environment": "sandbox"}
            with self.assertRaises(SurfacePushError):
                await self.service._ordinary_alert_consent.status(self.headers, {"version": 1,
                    "operation_id": consent["operation_id"], "transport_operation_id": operation,
                    "apns_environment": "sandbox"})
            self.assertFalse(renewed)
            self.assertEqual(calls[-1][0], paired.PREFIX + "status")
        with (
            self.assertLogs(paired.__name__, level="DEBUG") as logs,
            patch.object(paired, "_new_signing_key", side_effect=AssertionError("Must retain the original key")),
        ):
            pair = (restarted._committed_alert_pair(self.runtime, self.runtime.pairing_device_id, client_type)
                    if recovered else restarted._pair(self.headers))
            evidence = (restarted.registered_ios_event_evidence if client_type == "ios"
                        else restarted.registered_alert_event_evidence)
            if revoke:
                with self.assertRaises(SurfacePushError):
                    await evidence(pair)
                self.assertIsNone(restarted.registered_alert_recipient(self.runtime, pair.device_id, client_type))
            else:
                attempt, expires, _ = await evidence(pair)
                self.assertEqual(attempt.original, original)
                self.assertEqual(expires, renewed_expiry)
        if revoke:
            self.assertIn("phase=renew relay_http_status=403", "\n".join(logs.output))
            self.assertIn("state=stale expiry_advanced=False", "\n".join(logs.output))
        else:
            self.assertIn("state=registered expiry_advanced=True", "\n".join(logs.output))
        read_only = ["status"] if client_type == "macos" else []
        self.assertEqual([path.removeprefix(paired.PREFIX) for path, _ in calls],
                         ["challenge", "register", "status", *read_only, "status", "renew", "status"])

    async def test_old_apple_build_proof_restores_only_the_existing_paired_transport(self):
        await self._prove_apple_evidence_restore()

    async def test_apple_evidence_restore_renews_a_live_receipt_before_expiry(self):
        await self._prove_apple_evidence_restore(proactive=True)

    async def _prove_apple_evidence_restore(self, *, proactive=False):
        from custom_components.djconnect import native_paired_transport as paired
        emitter, calls = await self.paired_transport_fixture()
        original = (await emitter.challenge(self.headers, apns_environment="sandbox"))["original"]
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        receipt = await emitter.register(self.headers, operation_id=operation, apple_proof=proof)
        original_post = self.service.transport._post
        expiry = int(self.service.wall() * 1000) + (240_000 if proactive else 360_000)
        renewed_expiry = expiry + 360_000

        async def api(origin, path, body, headers, *, guard, deadline):
            if path not in {paired.PREFIX + "restore-evidence", paired.PREFIX + "status", paired.PREFIX + "renew"}:
                return await original_post(origin, path, body, headers, guard=guard, deadline=deadline)
            guard()
            self.assertEqual(body["operation_id"], operation)
            calls.append((path, body))
            if path.endswith("/restore-evidence"):
                self.assertEqual(body["apple_proof"], proof)
                self.assertEqual(hashlib.sha256(base64.b64decode(body["core_public_key_spki_b64"])).hexdigest(),
                                 receipt["core_key_thumbprint"])
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "retained"})
            if path.endswith("/renew"):
                self.assertTrue(proactive)
                self.assertEqual(body["previous_evidence_expires_at_ms"], expiry)
                self.assertEqual(body["pair_binding"], original["pair_binding"])
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "registered",
                                                                      "expires_at_ms": renewed_expiry})
            return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "registered",
                                                                  "expires_at_ms": expiry})

        self.service.transport._post = api
        restarted = paired.NativePairedTransport(self.service._installation)
        with patch.object(paired, "_new_signing_key", side_effect=AssertionError("Must retain the original key")):
            with self.assertRaises(SurfacePushError):
                await restarted.restore_evidence(self.headers, operation_id="another-original", apple_proof=proof)
            result = await restarted.restore_evidence(self.headers, operation_id=operation, apple_proof=proof)
        self.assertEqual(result, {"version": 1, "state": "retained",
                                  "expires_at_ms": renewed_expiry if proactive else expiry})
        self.assertEqual([path.removeprefix(paired.PREFIX) for path, _ in calls],
                         ["challenge", "register", "restore-evidence", "status", *(["renew"] if proactive else [])])

    async def test_neutral_absent_status_recovers_same_durable_original_after_lost_before_send(self):
        from custom_components.djconnect import native_paired_transport as paired
        emitter, calls = await self.paired_transport_fixture()
        api = self.service.transport._post
        original = None

        async def lost_before_send(origin, path, body, headers, *, guard, deadline):
            nonlocal original
            if path == paired.PREFIX + "challenge" and original is None:
                original = body
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            if path == paired.PREFIX + "status":
                guard()
                self.assertEqual(body["operation_id"], original["operation_id"])
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1,
                    "state": "absent", "expires_at_ms": None})
            return await api(origin, path, body, headers, guard=guard, deadline=deadline)

        self.service.transport._post = lost_before_send
        with self.assertRaisesRegex(SurfacePushError, "surface_issuer_outcome_unknown"):
            await emitter.challenge(self.headers, apns_environment="sandbox")
        restarted = paired.NativePairedTransport(self.service._installation)
        recovered = await restarted.challenge(self.headers, apns_environment="sandbox")
        self.assertEqual(recovered["original"], original)
        self.assertEqual([path for path, _ in calls], [paired.PREFIX + "challenge"])

    async def test_negotiated_restore_recovers_lost_original_receipt_only_after_relay_renews_it(self):
        from multidict import CIMultiDict

        from custom_components.djconnect import native_paired_transport as paired
        from custom_components.djconnect.native_pair_enrollment_http import NativePairedTransportView

        emitter, calls = await self.paired_transport_fixture()
        original = (await emitter.challenge(self.headers, apns_environment="sandbox"))["original"]
        operation = original["operation_id"]
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        stored_receipt = await emitter.register(self.headers, operation_id=operation, apple_proof=proof)
        original_post = self.service.transport._post
        expiry = int(self.service.wall() * 1000) - 1000
        renewed_expiry = expiry + 360_000
        recoverable_receipt = {**stored_receipt, "evidence_expires_at_ms": expiry}
        reply_receipt = dict(recoverable_receipt)
        recovery_calls = []

        async def api(origin, path, body, headers, *, guard, deadline):
            route = path.removeprefix(paired.PREFIX)
            if route not in {"restore-evidence", "status", "renew"}:
                return await original_post(origin, path, body, headers, guard=guard, deadline=deadline)
            guard()
            self.assertEqual(body["operation_id"], operation)
            recovery_calls.append(route)
            if route == "restore-evidence":
                self.assertEqual(headers.get(paired.RESTORE_RECEIPT_HEADER), "1")
                self.assertEqual(body["apple_proof"], proof)
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "retained",
                                                                      "receipt": reply_receipt})
            self.assertNotIn(paired.RESTORE_RECEIPT_HEADER, headers)
            if route == "status":
                return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "stale",
                                                                      "expires_at_ms": expiry})
            self.assertEqual(body["previous_evidence_expires_at_ms"], expiry)
            return pair_fixture.SimpleNamespace(status=200, body={"version": 1, "state": "registered",
                                                                  "expires_at_ms": renewed_expiry})

        self.service.transport._post = api
        controller = paired.NativePairedTransport(self.service._installation)
        self.service._paired_transport = controller
        view = NativePairedTransportView(self.hass, "restore-evidence")
        raw = json.dumps({"version": 1, "operation_id": operation, "apple_proof": proof}).encode()

        async def recover(*values):
            headers = CIMultiDict({**self.headers, "Content-Type": "application/json"})
            for value in values:
                headers.add(paired.RESTORE_RECEIPT_HEADER, value)
            response = await view.post(pair_fixture.SimpleNamespace(raw_path=view.url, content_length=len(raw),
                                       content=pair_fixture.Body(raw), headers=headers))
            return response.status, json.loads(response.body)

        self.assertEqual(await recover("1", "1"), (400, {"error": "invalid_request"}))
        self.assertEqual(recovery_calls, [])
        reply_receipt["pairing_generation"] = "other-generation"
        self.assertEqual(await recover("1"), (502, {"error": "native_transport_unavailable"}))
        self.assertEqual(recovery_calls, ["restore-evidence"])
        reply_receipt.update(recoverable_receipt)
        with patch.object(paired, "_new_signing_key", side_effect=AssertionError("Must retain the original key")):
            self.assertEqual(await recover("1"), (200, {"version": 1, "state": "retained",
                "expires_at_ms": renewed_expiry, "receipt": {
                    **recoverable_receipt, "evidence_expires_at_ms": renewed_expiry}}))
        self.assertEqual(recovery_calls, ["restore-evidence", "restore-evidence", "status", "renew"])
        self.assertEqual([path.removeprefix(paired.PREFIX) for path, _ in calls], ["challenge", "register"])

    async def test_neutral_bootstrap_with_visible_alerts_and_widget_off_uses_own_pairing_proof(self):
        emitter, calls = await self.paired_transport_fixture()
        self.assertEqual((await self.widget_consent(enabled=False, expected_revision=1))[0], 200)
        self.entry.options.pop("djconnect_install_token")
        self.save_credential()
        with self.assertRaisesRegex(SurfacePushError, "native_transport_bootstrap_proof_required") as stopped:
            await emitter.bootstrap(self.headers)
        self.assertEqual(stopped.exception.status, 428)

        async def issue(hass, runtime, path, body, *, token, retry):
            self.assertIs(runtime.entry, self.entry)
            self.assertEqual(path, "/v1/install/token")
            self.assertEqual(body["bootstrap_proof"], PROOF)
            self.assertEqual(body["device_id"], self.runtime.pairing_device_id)
            self.assertIsNone(token)
            self.assertFalse(retry)
            return {"success": True, "install_token": TOKEN}

        with patch("custom_components.djconnect.central_api._post_json", side_effect=issue) as exchange:
            self.assertEqual(await emitter.bootstrap(self.headers, bootstrap_proof=PROOF),
                             {"version": 1, "state": "pending"})
            self.save_credential()
            self.runtime.surface_pair_registration = None
            await async_restore_pair_registration(self.hass, self.runtime)
            self.assertEqual(await emitter.bootstrap(self.headers), {"version": 1, "state": "ready"})
            self.assertEqual(exchange.await_count, 1)
        self.assertFalse(Path(self.key_store.path).exists())
        self.assertFalse(calls)

    async def test_neutral_challenge_cannot_confirm_after_original_profile_is_replaced(self):
        from custom_components.djconnect.native_paired_transport import PREFIX
        emitter, calls = await self.paired_transport_fixture()
        api = self.service.transport._post

        async def change_owner(origin, path, body, headers, *, guard, deadline):
            reply = await api(origin, path, body, headers, guard=guard, deadline=deadline)
            if path == PREFIX + "challenge":
                await self.profiles.async_create_profile("Successor", profile_id="synthetic-successor")
                await self.profiles.async_upsert_device(self.runtime.pairing_device_id, "ios",
                    linked_profile_id="synthetic-successor")
            return reply

        self.service.transport._post = change_owner
        with self.assertRaisesRegex(SurfacePushError, "native_transport_unavailable"):
            await emitter.challenge(self.headers, apns_environment="sandbox")
        proof = {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}
        with self.assertRaisesRegex(SurfacePushError, "native_transport_original_conflict"):
            await emitter.register(self.headers, operation_id=calls[0][1]["operation_id"], apple_proof=proof)
        self.assertEqual([path for path, _ in calls], [PREFIX + "challenge"])

    async def test_widget_only_bootstraps_ordinary_credential_then_reads_it_back(self):
        await self.production()
        self.entry.options.pop("djconnect_install_token")
        self.save_credential()
        self.assertEqual(await self.post("bootstrap"), (428, {"error": "native_install_proof_required"}))

        async def issue(hass, runtime, path, body, *, token, retry):
            self.assertIs(runtime.entry, self.entry)
            self.assertEqual(path, "/v1/install/token")
            self.assertIsNone(token)
            self.assertFalse(retry)
            self.assertEqual(body["bootstrap_proof"], PROOF)
            self.assertEqual(body["device_id"], self.runtime.pairing_device_id)
            self.assertEqual(body["ha_install_id"], "synthetic-ha")
            return {"success": True, "install_token": TOKEN}

        with patch("custom_components.djconnect.central_api._post_json", side_effect=issue) as exchange:
            self.assertEqual(await self.post("bootstrap", bootstrap_proof=PROOF),
                             (409, {"error": "native_installation_pending"}))
            self.assertEqual((await self.post("bootstrap"))[0], 503)
            self.save_credential()
            self.runtime.surface_pair_registration = None
            await async_restore_pair_registration(self.hass, self.runtime)
            self.assertEqual(self.runtime.surface_pair_registration.acknowledgement,
                             self.registration.acknowledgement)
            self.assertEqual(await self.post("bootstrap"), (200, {"contract_version": 1, "ready": True}))
            self.assertEqual(exchange.await_count, 1)
        self.assertFalse(Path(self.key_store.path).exists())
        self.assertTrue(all(path.endswith("/resolve") for path, _ in self.production_calls))

    async def test_widget_release_contract_is_opt_in_after_authenticated_bootstrap(self):
        await self.production()
        requested = {"X-DJConnect-Widget-Release-Contract": "1"}
        self.assertEqual(await self.post("bootstrap"), (200, {"contract_version": 1, "ready": True}))
        self.assertEqual(await self.post("bootstrap", request_headers=requested),
                         (200, {"contract_version": 1, "ready": True, "project_release_contract": 1}))
        self.entry.options.pop("djconnect_install_token")
        self.save_credential()
        self.assertEqual(await self.post("bootstrap", request_headers=requested),
                         (428, {"error": "native_install_proof_required"}))

    async def test_widget_bootstrap_finishes_one_resolve_across_diagnostic_cache_writes(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.production()
        original = self.service.transport._post
        pair = f"{self.runtime.pairing_device_id}|ios"
        status = {"push_registered": True, "push_environment": "sandbox", "registration_id": "same-receipt",
                  "last_push_error": "prior_diagnostic"}

        def update_entry(entry, *, data):
            entry.data = data
            self.save_credential()

        persist_pair_cache(self.runtime, update_entry, field=CONF_LAST_PUSH_STATUS, value={pair: status})

        async def cache_write(*args, **kwargs):
            guard = kwargs["guard"]
            for field, value in (
                (CONF_LAST_DEVICE_STATUS, {"success": True}),
                (CONF_LAST_PUSH_STATUS, {pair: {**status, "last_push_error": "new_diagnostic"}}),
                (CONF_LAST_DEVICE_STATUS, {"success": False}),
            ):
                await asyncio.sleep(0)
                persist_pair_cache(self.runtime, update_entry, field=field, value=value)
                guard()
            return await original(*args, **kwargs)

        self.service.transport._post = cache_write
        self.assertEqual(await self.post("bootstrap"), (200, {"contract_version": 1, "ready": True}))
        self.assertEqual([path for path, _ in self.production_calls], ["/v1/push/native/installation/resolve"])
        self.assertFalse(Path(self.key_store.path).exists())
        self.assertNotIn(asyncio.current_task(), self.service._installation.tasks)

    async def test_widget_bootstrap_recovers_diagnostic_cache_during_both_durable_reads(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.native_pair_enrollment import _read_entry
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.production()
        initial = self.runtime.surface_pair_registration
        executor = self.hass.async_add_executor_job
        for phase in ("before_relay", "after_relay"):
            with self.subTest(phase=phase):
                changes = []
                first_call = len(self.production_calls)

                async def write_during_read(function, *args):
                    result = await executor(function, *args)
                    after_relay = len(self.production_calls) > first_call
                    if function is _read_entry and not changes and after_relay == (phase == "after_relay"):
                        changes.append(phase)
                        persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                           field=CONF_LAST_DEVICE_STATUS, value={"phase": phase})
                        self.save_credential()
                    return result

                with patch.object(self.hass, "async_add_executor_job", side_effect=write_during_read):
                    result = await self.post("bootstrap")
                self.assertEqual(changes, [phase])
                self.assertEqual(result, (200, {"contract_version": 1, "ready": True}))
                self.assertEqual([path for path, _ in self.production_calls[first_call:]],
                                 ["/v1/push/native/installation/resolve"])
        self.assertIs(initial.acknowledgement, self.runtime.surface_pair_registration.acknowledgement)
        self.assertFalse(Path(self.key_store.path).exists())
        self.assertNotIn(asyncio.current_task(), self.service._installation.tasks)

    async def test_widget_bootstrap_refuses_changed_push_authority_after_relay(self):
        from custom_components.djconnect.const import CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.native_pair_enrollment import _read_entry
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.production()
        initial = self.runtime.surface_pair_registration
        executor = self.hass.async_add_executor_job

        async def change_authority(function, *args):
            result = await executor(function, *args)
            if function is _read_entry and self.production_calls:
                persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                                   field=CONF_LAST_PUSH_STATUS, value={})
                self.save_credential()
            return result

        with patch.object(self.hass, "async_add_executor_job", side_effect=change_authority):
            code, result = await self.post("bootstrap")
        self.assertIn(code, (403, 503))
        self.assertNotIn("ready", result)
        self.assertFalse(initial.current_widget_pair())
        self.assertEqual(len(self.production_calls), 1)
        self.assertFalse(Path(self.key_store.path).exists())

    async def test_widget_bootstrap_denies_push_cache_and_pairing_changes(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache
        from custom_components.djconnect.surface_registration import fence_pairing_change

        await self.production()
        original = self.service.transport._post
        count = 0
        statuses = []
        pair = f"{self.runtime.pairing_device_id}|ios"
        status = {"push_registered": True, "push_environment": "sandbox", "registration_id": "same-receipt",
                  "last_push_error": "prior_diagnostic"}

        def update_entry(entry, *, data):
            entry.data = data
            self.save_credential()

        async def resolve(origin, path, body, headers, *, guard, deadline):
            nonlocal count
            self.assertTrue(path.endswith('/resolve'), 'Proof-free read cannot invoke a mutation')
            count += 1
            guard()
            for field, value in statuses:
                await asyncio.sleep(0)
                persist_pair_cache(self.runtime, update_entry, field=field, value=value)
                guard()
            return await original(origin, path, body, headers, guard=guard, deadline=deadline)

        self.service.transport._post = resolve
        changed = (
            {pair: {**status, "push_registered": False}},
            {pair: {**status, "push_registered": 1}},  # A JSON number is not the previous boolean.
            {pair: {**status, "push_environment": "production"}},
            {pair: {**status, "registration_id": "other-receipt"}},
            {pair: {**status, "revoked_categories": ["test_push_v1"]}},
            {pair: {**status, "consent_revision": 2}},
            {pair: {**status, "new_field": None}},
            {pair: status, "synthetic-other|ios": status},
        )
        for value in changed:
            with self.subTest(value=value):
                persist_pair_cache(self.runtime, update_entry, field=CONF_LAST_PUSH_STATUS, value={pair: status})
                statuses[:] = [(CONF_LAST_DEVICE_STATUS, {"ready": True}), (CONF_LAST_PUSH_STATUS, value)]
                self.assertEqual(await self.post("bootstrap"), (403, {"error": "native_installation_unavailable"}))
        self.assertEqual(count, len(changed))

        async def rotate_pair(origin, path, body, headers, *, guard, deadline):
            guard()
            fence_pairing_change(self.runtime, token='REPLACEMENT-CREDENTIAL', device_id=self.runtime.pairing_device_id)
            self.entry.data = {**self.entry.data, 'device_token': 'REPLACEMENT-CREDENTIAL'}
            self.runtime.device_token = 'REPLACEMENT-CREDENTIAL'
            self.save_credential()
            guard()
            raise AssertionError('Changed ordinary bearer must stop the read before provider response')

        self.service.transport._post = rotate_pair
        self.assertEqual(await self.post('bootstrap'), (403, {'error': 'native_installation_unavailable'}))

    async def test_live_activity_credential_resolve_tolerates_only_diagnostic_cache_writes(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from urllib.parse import parse_qsl, urlencode

        from tests import test_host_wake_readiness as readiness_fixture

        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.direct_rich_context import capture_context
        from custom_components.djconnect.domain import BackendProvider
        from custom_components.djconnect.domain.music_account import MusicAccountKind
        from custom_components.djconnect.native_live_activity_consent import live_activity_consent
        from custom_components.djconnect.native_pair_enrollment_http import NativeLiveActivityReadinessView
        from custom_components.djconnect.native_paired_transport import PREFIX
        from custom_components.djconnect.persistence import PersistentSessionRepository
        # Other integration fixtures reload this module and restore it between tests.
        from custom_components.djconnect.session_runtime import SessionRuntimeManager
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        pair = f"{self.runtime.pairing_device_id}|ios"
        status = {"push_registered": True, "push_environment": "sandbox", "registration_id": "same-receipt",
                  "last_push_error": "prior_diagnostic"}
        self.entry.data.update(music_backend='spotify_direct', music_account_id='synthetic-account',
                               spotify_refresh_token='SYNTHETIC-NOT-SENT')
        self.entry.data[CONF_LAST_PUSH_STATUS] = {pair: status}
        self.save_credential()
        self.hass.config_entries.async_get_entry = lambda key: self.entry if key == self.entry.entry_id else None
        self.runtime._receiver_end_generation = 0
        neutral, paired_calls = await self.paired_transport_fixture()
        await self.profiles.async_upsert_music_backend('spotify_direct', BackendProvider.SPOTIFY_DIRECT,
                                                      display_name='Synthetic backend')
        await self.profiles.async_upsert_music_account('synthetic-account', 'spotify_direct',
            kind=MusicAccountKind.PERSONAL, display_name='Synthetic account',
            linked_profile_ids=frozenset({'synthetic-owner'}))
        profile = self.profiles.household.profiles['synthetic-owner']
        await self.profiles.async_update_profile('synthetic-owner', preferences=replace(profile.preferences,
            default_backend_id='spotify_direct', default_music_account_id='synthetic-account'))
        manager = SessionRuntimeManager(PersistentSessionRepository(self.persistence))
        self.domain['session_runtime_manager'] = manager
        active = await manager.async_start(owner_profile_id='synthetic-owner',
            history_source_context={'backend_id': 'spotify_direct', 'music_account_id': 'synthetic-account',
                'provider_entry_id': self.entry.entry_id, 'provider_account_id': ''})

        original = await neutral.challenge(self.headers, apns_environment='sandbox')
        operation = original['original']['operation_id']
        await neutral.register(self.headers, operation_id=operation,
            apple_proof={'key_id_b64': base64.b64encode(b'A' * 32).decode(), 'proof_b64': 'QQ=='})
        for entry in ('_new_signing_key', '_replace_original'):
            disallow = patch('custom_components.djconnect.native_paired_transport.' + entry,
                             side_effect=AssertionError('Existing read may neither create a key nor replace the original'))
            disallow.start()
            self.addCleanup(disallow.stop)
        rich = capture_context(self.hass, self.headers, device_id=self.runtime.pairing_device_id,
                               client_type='ios', session_id=active.session_id)
        try:
            consent = await live_activity_consent(rich.pair, service_current=lambda: True, enabled=True,
                operation_id='00000000-0000-4000-8000-000000000001', expected_revision=0)
        finally:
            rich.retire()

        view = NativeLiveActivityReadinessView(self.hass, direct=True)
        query = urlencode({'session_id': active.session_id, 'platform': 'ios', 'apns_environment': 'sandbox',
                           'transport_operation_id': operation, 'consent_revision': consent['revision']})
        request = SimpleNamespace(rel_url=SimpleNamespace(raw_path=view.url, raw_query_string=query),
            can_read_body=False, query=SimpleNamespace(items=lambda: parse_qsl(query)), headers=self.headers)
        upstream = self.service.transport._post
        authority = {'version': 1, 'ready': True, 'installation_id': 'synthetic-ha', 'platform': 'ios',
            'apns_environment': 'sandbox',
            'token_role': 'live_activity_update', 'terminal_end_only': True}

        def terminal_reply():
            data = readiness_fixture.Reply(json.dumps(authority).encode(), 200,
                readiness_fixture.Headers({'Content-Type': 'application/json', 'Cache-Control': 'no-store'}))
            return readiness_fixture.ReadinessSession(data)

        with readiness_fixture.ReadinessTests.transport(self, terminal_reply()):
            baseline = await view.get(request)
        self.assertEqual((baseline.status, json.loads(baseline.body).get('ready')), (200, True), baseline.body)

        entered, release = asyncio.Event(), asyncio.Event()
        ready, advance = asyncio.Queue(), asyncio.Queue()
        attempts = 0
        async def hold_resolve(origin, path, body, headers, *, guard, deadline):
            nonlocal attempts
            if path.endswith('/resolve'):
                guard()
                attempts += 1
                for _ in range(3):
                    ready.put_nowait(True)
                    await advance.get()
                    guard()
            return await upstream(origin, path, body, headers, guard=guard, deadline=deadline)

        old = self.runtime.surface_pair_registration
        before = len(paired_calls)
        with patch.object(self.service.transport, '_post', side_effect=hold_resolve), \
             patch.object(neutral, '_renew_evidence', wraps=neutral._renew_evidence) as renew, \
             readiness_fixture.ReadinessTests.transport(self, terminal_reply()) as terminal, \
             self.assertLogs('custom_components.djconnect.native_installation_runtime', 'DEBUG') as log:
            pending = asyncio.create_task(view.get(request))
            for field, value in (
                (CONF_LAST_DEVICE_STATUS, {"ready": True}),
                (CONF_LAST_PUSH_STATUS, {pair: {**status, "last_push_error": "new_diagnostic"}}),
                (CONF_LAST_DEVICE_STATUS, {"ready": False}),
            ):
                await asyncio.wait_for(ready.get(), 2)
                persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, 'data', data),
                                   field=field, value=value)
                self.save_credential()
                advance.put_nowait(True)
            response = await asyncio.wait_for(pending, 2)
        self.assertIsNot(old, self.runtime.surface_pair_registration)
        self.assertIs(old.acknowledgement, self.runtime.surface_pair_registration.acknowledgement)
        self.assertEqual(attempts, 1)
        self.assertEqual(response.status, 200, response.body)
        self.assertIs(json.loads(response.body).get('ready'), True)
        self.assertEqual(sum('credential read recovered after diagnostic cache write' in msg
                             for msg in log.output), 3)
        self.assertEqual(len(paired_calls), before + 1, 'Only the recovered read reaches transport status')
        self.assertEqual(renew.await_count, 1)
        terminal.assert_called_once()
        with readiness_fixture.ReadinessTests.transport(self, terminal_reply()):
            recovered = await view.get(request)
        self.assertEqual((recovered.status, json.loads(recovered.body).get('ready')), (200, True))

        def update_cache(field, data):
            persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, 'data', data),
                               field=field, value=data)
            self.save_credential()

        entered.clear()
        release.clear()
        async def hold_disallowed_change(origin, path, body, headers, *, guard, deadline):
            if path.endswith('/resolve'):
                guard()
                entered.set()
                await release.wait()
                guard()
            return await upstream(origin, path, body, headers, guard=guard, deadline=deadline)

        async def verify_recent_loss(mutate):
            entered.clear()
            release.clear()
            baseline = len(paired_calls)
            with patch.object(self.service.transport, '_post', side_effect=hold_disallowed_change), \
                 readiness_fixture.ReadinessTests.transport(self, terminal_reply()) as terminal:
                pending = asyncio.create_task(view.get(request))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    await mutate()
                finally:
                    release.set()
                response = await asyncio.wait_for(pending, 2)
            self.assertIn(response.status, (403, 503))
            self.assertEqual(len(paired_calls), baseline)
            terminal.assert_not_called()

        async def mutate_push_status():
            update_cache(CONF_LAST_PUSH_STATUS, {pair: {**status, 'last_push_error': 'new_diagnostic',
                                                        'revoked_categories': ['test_push_v1']}})

        await verify_recent_loss(mutate_push_status)

        entered.clear()
        release.clear()
        late_renewals = 0
        async def hold_after_renewal_dispatch(origin, path, body, headers, *, guard, deadline):
            nonlocal late_renewals
            if path == PREFIX + 'status':
                normal = await upstream(origin, path, body, headers, guard=guard, deadline=deadline)
                return SimpleNamespace(status=normal.status, body={
                    **normal.body, 'expires_at_ms': neutral._wall_ms() + 1_000,
                })
            if path == PREFIX + 'renew':
                guard()
                late_renewals += 1
                entered.set()
                await release.wait()
                guard()
                return SimpleNamespace(status=200, body={
                    'version': 1, 'state': 'registered', 'expires_at_ms': neutral._wall_ms() + 120_000,
                })
            return await upstream(origin, path, body, headers, guard=guard, deadline=deadline)

        with patch.object(self.service.transport, '_post', side_effect=hold_after_renewal_dispatch), \
             readiness_fixture.ReadinessTests.transport(self, terminal_reply()) as terminal:
            pending = asyncio.create_task(view.get(request))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, 'data', data),
                                   field=CONF_LAST_DEVICE_STATUS, value={'ready': False})
                self.save_credential()
            finally:
                release.set()
            late = await asyncio.wait_for(pending, 2)
        self.assertIn(late.status, (403, 503))
        self.assertEqual(late_renewals, 1, 'Never repeat a potentially dispatched proof renewal')
        terminal.assert_not_called()

        async def revoke_live_consent():
            refreshed = capture_context(self.hass, self.headers, device_id=self.runtime.pairing_device_id,
                                        client_type='ios', session_id=active.session_id)
            try:
                await live_activity_consent(refreshed.pair, service_current=lambda: True, enabled=False,
                    operation_id='00000000-0000-4000-8000-000000000002', expected_revision=1)
            finally:
                refreshed.retire()

        await verify_recent_loss(revoke_live_consent)

    async def test_widget_bootstrap_does_not_retry_across_cache_and_credential_change(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        await self.production()
        original = self.service.transport._post

        def update_entry(entry, *, data):
            entry.data = data
            self.save_credential()

        async def cache_and_credential_change(*args, **kwargs):
            response = await original(*args, **kwargs)
            persist_pair_cache(self.runtime, update_entry, field=CONF_LAST_DEVICE_STATUS,
                               value={"success": True})
            self.entry.options["djconnect_install_token"] = "djci_" + "Z" * 43
            return response

        self.service.transport._post = cache_and_credential_change
        self.assertEqual(await self.post("bootstrap"), (403, {"error": "native_installation_unavailable"}))
        self.assertEqual([path for path, _ in self.production_calls], ["/v1/push/native/installation/resolve"])
        self.assertFalse(Path(self.key_store.path).exists())

    async def test_widget_register_recovers_when_config_file_is_briefly_missing(self):
        await self.production()
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200, challenge)
        real_open = Path.open
        config_reads = 0

        def open_during_save(path, *args, **kwargs):
            nonlocal config_reads
            if path.name == "core.config_entries":
                config_reads += 1
                if config_reads == 2:
                    raise FileNotFoundError(path.name)
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=open_during_save):
            status, receipt = await self.post("register", operation_id=challenge["operation_id"],
                                              apple_proof=self.proof())

        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt["state"], "registered")
        self.assertGreaterEqual(config_reads, 3)
        self.assertEqual(sum(path.endswith("/key/register") for path, _ in self.production_calls), 1)

    async def test_widget_bootstrap_logs_durable_credential_mismatch(self):
        await self.production()
        with patch("custom_components.djconnect.native_installation_runtime._persisted", return_value=False):
            with self.assertLogs("custom_components.djconnect", level="DEBUG") as journal:
                self.assertEqual(await self.post("bootstrap"),
                                 (403, {"error": "native_installation_unavailable"}))
        output = "\n".join(journal.output)
        self.assertIn("phase=persisted_credential", output)
        self.assertIn("http_status=403 reason=native_installation_unavailable", output)
        self.assertNotIn(TOKEN, output)
        self.assertEqual(self.production_calls, [])

    async def test_widget_bootstrap_logs_pair_change_during_relay_resolution(self):
        await self.production()
        original = self.service.transport._post

        async def change_credential(*args, **kwargs):
            reply = await original(*args, **kwargs)
            self.entry.options["djconnect_install_token"] = "djci_" + "Z" * 43
            return reply

        self.service.transport._post = change_credential
        with self.assertLogs("custom_components.djconnect", level="DEBUG") as journal:
            self.assertEqual(await self.post("bootstrap"),
                             (403, {"error": "native_installation_unavailable"}))
        output = "\n".join(journal.output)
        self.assertIn("phase=relay_resolve_pair", output)
        self.assertIn("http_status=403 reason=native_installation_unavailable", output)
        self.assertNotIn(TOKEN, output)
        self.assertEqual([path for path, _ in self.production_calls], ["/v1/push/native/installation/resolve"])

    async def test_withdrawal_during_widget_install_exchange_prevents_local_save(self):
        await self.production()
        self.entry.options.pop("djconnect_install_token")
        self.save_credential()

        async def issue(*args, **kwargs):
            self.assertEqual((await self.widget_consent(enabled=False, expected_revision=1))[0], 200)
            return {"success": True, "install_token": TOKEN}

        with patch("custom_components.djconnect.central_api._post_json", side_effect=issue) as exchange:
            self.assertEqual(await self.post("bootstrap", bootstrap_proof=PROOF),
                             (403, {"error": "native_widget_consent_changed"}))
            self.assertNotIn("djconnect_install_token", self.entry.options)
            self.assertEqual(await self.post("bootstrap", bootstrap_proof=PROOF),
                             (403, {"error": "native_widget_consent_required"}))
            self.assertEqual(exchange.await_count, 1)

    async def test_ordinary_original_pair_and_optin_use_new_audience_real_key_and_ack(self):
        await self.production()
        self.install_path.unlink()  # The old HA-dev credential store is irrelevant.
        self.assertEqual((await self.post("bootstrap"))[0], 200)
        self.assertFalse(Path(self.key_store.path).exists())
        operation, receipt = await self.registered_winner()
        self.assertEqual(receipt["install_credential_id"], "ordinary-credential")
        self.assertTrue(Path(self.negative_store.path).exists())
        self.assertTrue(Path(self.key_store.path).exists())
        self.assertTrue(any(path.endswith("/publisher/operation") for path, _ in self.production_calls))
        witness = await self.service.take_registered_enrollment(operation)
        self.assertEqual(dict(witness.receipt), receipt)
        self.assertTrue(await witness.sign(b"synthetic retained production-key custody"))

    async def test_old_production_receipt_without_original_apple_bounds_creates_no_witness(self):
        await self.production()
        original = self.service.transport._post
        async def old_reply(origin, path, body, headers, **kwargs):
            reply = await original(origin, path, body, headers, **kwargs)
            if path.endswith("/key/register"):
                reply.body.pop("apple_evidence_expires_at_ms")
                reply.body.pop("apple_status_expires_at_ms")
            return reply
        self.service.transport._post = old_reply
        status, challenge = await self.post("challenge")
        self.assertEqual(status, 200)
        operation = challenge["operation_id"]
        status, reply = await self.post("register", operation_id=operation, apple_proof=self.proof())
        self.assertEqual(status, 502)
        self.assertEqual(reply["error"], "native_pair_receipt_invalid")
        with self.assertRaises(SurfacePushError):
            await self.service.take_registered_enrollment(operation)

    async def test_unknown_or_mismatched_resolve_cannot_create_key_or_publish(self):
        await self.production()
        self.resolve_override = {"contract_version": 1, "install_credential_id": "other", "ha_install_id": "wrong"}
        self.assertEqual((await self.post("challenge"))[0], 502)
        self.assertFalse(Path(self.key_store.path + ".claim").exists())
        self.assertTrue(all(path.endswith("/resolve") for path, _ in self.production_calls))

    async def test_disabled_channel_does_not_generate_or_publish_from_existing_token(self):
        await self.production()
        await self.widget_consent(enabled=False, expected_revision=1)
        self.assertEqual((await self.post("challenge"))[0], 403)
        self.assertFalse(Path(self.key_store.path + ".claim").exists())
        self.assertTrue(all(path.endswith("/resolve") for path, _ in self.production_calls))

    async def test_original_negative_journal_can_retire_after_restart_without_positive_restore(self):
        await self.production()
        await self.registered_winner()
        self.registration.retire()
        await self.settle()
        journal = NativePairRetirementJournal(self.persistence)
        pending = await journal.pending(self.service.transport.origin)
        self.assertEqual(len(pending), 1)
        self.entry.options.pop("djconnect_install_token")
        restarted = create_installation_service(self.hass)
        restarted._installation.store = lambda: self.negative_store
        restarted.transport._post = self.production_api
        self.domain[KEY] = restarted
        self.assertEqual(list(restarted._installation.tasks), [])
        with self.assertRaises(SurfacePushError):
            await restarted.credential(self.pair)
        reply = await restarted.transport.post_retirement(pending[0].body(), guard=lambda: None,
                                                         deadline=restarted.monotonic() + 10)
        self.assertEqual(reply.body["state"], "retired")
        self.assertEqual(list(restarted._installation.tasks), [])

    async def test_ordinary_credential_change_during_resolve_creates_no_key_or_publication(self):
        await self.production()
        original = self.service.transport._post
        async def rotated(origin, path, body, headers, **kwargs):
            reply = await original(origin, path, body, headers, **kwargs)
            if path.endswith("/resolve"):
                self.entry.options["djconnect_install_token"] = "djci_" + "B" * 43
            return reply
        self.service.transport._post = rotated
        self.assertEqual((await self.post("challenge"))[0], 403)
        self.assertFalse(Path(self.key_store.path + ".claim").exists())
        self.assertTrue(all(path.endswith("/resolve") for path, _ in self.production_calls))

    async def test_failed_negative_custody_prevents_publication_and_native_challenge(self):
        await self.production()
        async def failed(_records):
            raise OSError("synthetic private store unavailable")
        self.negative_store.async_save = failed
        self.assertEqual((await self.post("challenge"))[0], 503)
        self.assertFalse(any(path.endswith("/publisher/operation") for path, _ in self.production_calls))
        self.assertFalse(any(path.endswith("/key/challenge") for path, _ in self.production_calls))

    async def test_withdrawal_during_publication_ack_never_returns_native_challenge(self):
        await self.production()
        original = self.service.transport._post
        async def withdrawn(origin, path, body, headers, **kwargs):
            reply = await original(origin, path, body, headers, **kwargs)
            if path.endswith("/publisher/operation"):
                await self.widget_consent(enabled=False, expected_revision=1)
            return reply
        self.service.transport._post = withdrawn
        self.assertEqual((await self.post("challenge"))[0], 403)
        self.assertFalse(any(path.endswith("/key/challenge") for path, _ in self.production_calls))

    async def test_restart_negative_custody_cannot_retire_another_original_event(self):
        await self.production()
        await self.registered_winner()
        self.registration.retire()
        await self.settle()
        event = (await NativePairRetirementJournal(self.persistence).pending(self.service.transport.origin))[0].body()
        event["owner_binding"] = "0" * 64
        with self.assertRaises(SurfacePushError):
            await self.service._installation.negative(event, guard=lambda: None)

    async def test_actual_different_pair_same_ha_id_uses_distinct_key_partition(self):
        await self.production()
        import json
        import uuid
        from types import SimpleNamespace
        from custom_components.djconnect.direct_rich_pair import capture_pair
        from custom_components.djconnect import native_installation_key_custody as key_custody
        entry = ConfiguredHass(entry_id="second-entry", disabled_by=None,
            state=SimpleNamespace(value="loaded"), data={"device_id":"djconnect-ios-SECOND123456", "client_type":"ios",
            "device_token":"SYNTHETIC-SECOND-PAIR"}, options={"ha_install_id":"synthetic-ha",
            "djconnect_install_token":"djci_" + "B" * 43})
        runtime = pair_fixture.fixtures.Runtime()
        runtime.entry, runtime.device_token, runtime.pairing_device_id = entry, entry.data["device_token"], entry.data["device_id"]
        runtime.surface_registration_retirement = pair_fixture.fixtures.PairingRetirement()
        self.domain[entry.entry_id] = runtime
        self.hass.config_entries.async_entries = lambda _: [self.entry, entry]
        self.path.write_text(json.dumps({"data":{"entries":[{"entry_id":e.entry_id,"domain":"djconnect",
            "data":dict(e.data),"options":dict(e.options)} for e in (self.entry,entry)]}}))
        pair_fixture.fixtures.schedule_pair_registration(self.hass, runtime)
        while runtime.surface_pair_registration.tasks:
            await asyncio.gather(*tuple(runtime.surface_pair_registration.tasks))
        await self.profiles.async_upsert_device(entry.data["device_id"], "ios", linked_profile_id="synthetic-owner")
        headers = pair_fixture.fixtures.Headers({"Authorization":"Bearer " + entry.data["device_token"],
            "X-DJConnect-Device-ID":entry.data["device_id"], "X-DJConnect-Client-Type":"ios"})
        await self.service.consent(headers, enabled=True, operation_id=str(uuid.uuid4()), expected_revision=0)
        second = capture_pair(self.hass, headers, device_id=entry.data["device_id"], client_type="ios")
        transport = self.service.transport._post
        async def resolve_second(origin,path,body,auth,**kwargs):
            if auth.get("Authorization") == "Bearer djci_" + "B" * 43:
                self.assertTrue(path.endswith("/resolve"))
                return SimpleNamespace(status=200,body={"contract_version":1,"install_credential_id":"second-credential",
                                                       "ha_install_id":"synthetic-ha"})
            return await transport(origin,path,body,auth,**kwargs)
        self.service.transport._post = resolve_second
        def partition(pair, identity):
            return fixture.PrivateStore(Path(self.temp.name) / ("partition-" + identity), "key." + identity)
        with patch.object(key_custody,"_store",side_effect=partition):
            first_authority = await self.service.selection.capture(self.pair,channel="widgetkit")
            second_authority = await self.service.selection.capture(second,channel="widgetkit")
        self.assertNotEqual(self.pair.registration.binding, second.registration.binding)
        self.assertNotEqual(first_authority.public_key_spki, second_authority.public_key_spki)
        self.assertEqual(len(list(Path(self.temp.name).glob("partition-*.claim"))),2)

    async def test_actual_sqlite_optout_uses_original_wire_revision_and_real_withdraw_ack(self):
        await self.production()
        await self.registered_winner()
        await self.widget_consent(enabled=False, expected_revision=1)
        journal = NativePairRetirementJournal(self.persistence)
        await journal.deliver_withdrawals(self.service.publisher, self.service.transport.origin,
            guard=lambda: None, deadline=self.service.monotonic() + 10)
        sent = [body for path, body in self.production_calls if path.endswith("/publisher/withdraw")]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["consent_revision"], 1)  # Existing original publication wire.
        row = await self.persistence.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT delivered,withdrawn FROM djconnect_native_pair_retirements"))
        self.assertEqual(tuple(row), (0, 1))
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(len(await self.service._installation.records(self.negative_store)), 1)

    async def test_real_unpair_withdraw_and_retire_acks_prune_only_original_private_record(self):
        await self.production()
        await self.registered_winner()
        self.registration.retire()
        await self.settle()
        journal = NativePairRetirementJournal(self.persistence)
        await journal.deliver_withdrawals(self.service.publisher, self.service.transport.origin,
            guard=lambda: None, deadline=self.service.monotonic() + 10)
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(len(await self.service._installation.records(self.negative_store)), 1)
        await journal.deliver(self.service.transport, guard=lambda: None, deadline=self.service.monotonic() + 10)
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(await self.service._installation.records(self.negative_store), {})
        row = await self.persistence.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT delivered,withdrawn FROM djconnect_native_pair_retirements"))
        self.assertEqual(tuple(row), (1, 1))

    async def test_wrong_retirement_ack_never_releases_pending_private_credential(self):
        await self.production()
        await self.registered_winner()
        self.registration.retire()
        await self.settle()
        journal = NativePairRetirementJournal(self.persistence)
        await journal.deliver_withdrawals(self.service.publisher, self.service.transport.origin,
            guard=lambda: None, deadline=self.service.monotonic() + 10)
        original = self.service.transport._post
        async def wrong_ack(origin, path, body, headers, **kwargs):
            reply = await original(origin, path, body, headers, **kwargs)
            if path.endswith("/retire"):
                reply.body["event_sha256"] = "0" * 64
            return reply
        self.service.transport._post = wrong_ack
        with self.assertRaises(SurfacePushError):
            await journal.deliver(self.service.transport, guard=lambda: None, deadline=self.service.monotonic() + 10)
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(len(await self.service._installation.records(self.negative_store)), 1)
        row = await self.persistence.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT delivered,withdrawn FROM djconnect_native_pair_retirements"))
        self.assertEqual(tuple(row), (0, 1))

    async def test_lost_publication_ack_retains_only_negative_credential_before_rpc(self):
        await self.production()
        original = self.service.transport._post
        async def lost(origin, path, body, headers, **kwargs):
            reply = await original(origin, path, body, headers, **kwargs)
            if path.endswith("/publisher/operation"):
                raise SurfacePushError("surface_issuer_outcome_unknown", 502)
            return reply
        self.service.transport._post = lost
        self.assertEqual((await self.post("challenge"))[0], 502)
        self.assertFalse(any(path.endswith("/key/challenge") for path, _ in self.production_calls))
        records = await self.service._installation.records(self.negative_store)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(next(iter(records.values()))["operations"]), 1)
        self.registration.retire()
        await self.settle()
        journal = NativePairRetirementJournal(self.persistence)
        await journal.deliver_withdrawals(self.service.publisher, self.service.transport.origin,
            guard=lambda: None, deadline=self.service.monotonic() + 10)
        await journal.deliver(self.service.transport, guard=lambda: None, deadline=self.service.monotonic() + 10)
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(await self.service._installation.records(self.negative_store), {})

    async def test_65_expired_preparations_share_one_original_pair_credential(self):
        await self.production()
        clock = [self.service.monotonic()]
        self.service.monotonic = lambda: clock[0]  # Declared unit monotonic expiry, no native-clock claim.
        for _ in range(65):
            status, challenge = await self.post("challenge")
            self.assertEqual(status, 200, challenge)
            clock[0] += 121  # The original pending lease expires; never manually cleared/renewed.
        records = await self.service._installation.records(self.negative_store)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(next(iter(records.values()))["operations"]), 65)
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(len(await self.service._installation.records(self.negative_store)), 1)
        self.assertFalse(any(path.endswith("/key/register") for path, _ in self.production_calls))

    async def test_missing_sql_original_preserves_pending_credential_and_denies_negative_use(self):
        await self.production()
        await self.registered_winner()
        records = await self.service._installation.records(self.negative_store)
        publication = next(iter(records.values()))["publication"]
        event = self.service._installation.original_event(publication)
        await self.persistence.async_in_transaction(lambda tx: tx.execute(
            "DELETE FROM djconnect_native_pair_retirements"))  # Explicit missing-original corruption fixture.
        await self.service._installation.prune(guard=lambda: None)
        self.assertEqual(await self.service._installation.records(self.negative_store), records)
        with self.assertRaises(SurfacePushError):
            await self.service._installation.negative(event, guard=lambda: None)
