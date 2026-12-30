"""Mounted paired target route using genuine Core storage and synthetic relay."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
import uuid
from urllib.parse import parse_qsl, urlencode
from unittest.mock import patch

from tests import test_host_wake_readiness as fixture
from tests.test_native_installation_key_custody import PrivateStore
from custom_components.djconnect import direct_rich_runtime as rich, native_paired_transport as neutral
from custom_components.djconnect.direct_rich_http import DirectRichView
from custom_components.djconnect.direct_rich_wire import ACTIVITY_PROFILE, canonical, digest
from custom_components.djconnect.domain.storage import STORE_KEY, STORE_VERSION, household_to_storage
from custom_components.djconnect.live_activity_target_wire import (
    END_PATH, PREFIX, PLAYBACK_UPDATE_PATH, PLAYBACK_UPDATE_SCOPE, UPDATE_PATH, UPDATE_SCOPE,
    end_signing_transcript, first_target_withdrawal_transcripts, playback_update_signing_transcript,
    signing_transcripts, update_signing_transcript, withdrawal_signing_transcript,
)
from custom_components.djconnect.native_installation_runtime import create_installation_service
from custom_components.djconnect.native_pair_enrollment import KEY
from custom_components.djconnect.native_pair_enrollment_http import (
    NativeLiveActivityReadinessView, NativeLiveActivityTargetView, NativePairedTransportView,
)


from custom_components.djconnect.surface_issuer_transport import ACTIVITY_CHALLENGE_DEFERRED, IssuerHTTPReply
from custom_components.djconnect.surface_push_contract import SurfacePushError


class TargetTests(fixture.ReadinessTests):
    async def direct_fixture(self, *, recovered=False):
        private_profile = PrivateStore(Path(self.temp.name) / "profiles", STORE_KEY, STORE_VERSION)
        await private_profile.async_save(household_to_storage(self.storage.household))
        self.storage._store.path = private_profile.path
        installation = create_installation_service(self.hass)
        self.domain[KEY] = installation
        rich.setup_service(self.hass)
        self.rich = self.domain[rich.KEY]
        self.manager._hass = self.hass
        self.addCleanup(self.rich.close)
        self.key_paths = []

        def key_store(_pair, identity):
            path = Path(self.temp.name) / ("key." + identity)
            self.key_paths.append(path)
            return PrivateStore(path, path.name)

        override = patch.object(neutral, "_key_store", side_effect=key_store)
        override.start()
        self.addCleanup(override.stop)
        self.transport = installation.transport
        self.transport._post = self.upstream
        self.neutral = installation._paired_transport
        self.central_state = "pending"
        self.api_calls = []
        self.target_challenge = None
        self.end_consent_during_challenge = False
        self.terminal_signal = asyncio.Event()
        self.revoke_before_terminal_dispatch = False
        self.held_confirmation = None
        self.first_confirm_entered = asyncio.Event()
        self.first_confirm_release = asyncio.Event()
        self.withdrawal_signal = asyncio.Event()
        self.withdrawn_generation = None
        self.update_signal = asyncio.Event()
        self.hold_update_receipt = False
        self.update_receipt_release = asyncio.Event()
        self.update_challenge_entered = asyncio.Event()
        self.hold_update_challenge = False
        self.update_challenge_release = asyncio.Event()
        self.update_unknown = False
        self.omit_update_echo = False
        transport_headers = {}
        if recovered:
            await self.restore_widget_only(installation)
            choice = await installation.live_activity_consent(self.headers, contract_version=2)
            receipt = await installation.live_activity_consent(self.headers, contract_version=2,
                enabled=True, expected_revision=0, expected_epoch=choice["consent_epoch"],
                operation_id=str(uuid.uuid4()))
            transport_headers["X-DJConnect-Activity-Transport-Epoch"] = receipt["activity_transport_epoch"]
        else:
            await self.consent(True, 0)
        prepare = {"contract_version": 2, "profile_id": ACTIVITY_PROFILE, "operation_id": str(uuid.uuid4()),
            "device_id": self.device, "client_type": "ios", "session_id": self.active.session_id,
            "surface": "live_activity", "enabled": True, "os_snapshot_cache": True, "locked_display": True}
        display = await self.rich.authorize(prepare, self.headers, (time.time(), time.monotonic()))
        self.authorize_request = prepare
        self.original_display = display
        challenge = await self.post_view(NativePairedTransportView(self.hass, "challenge"),
            {"version": 1, "apns_environment": "production"}, **transport_headers)
        self.assertEqual(challenge.status, 200, challenge.body)
        paired = json.loads(challenge.body)
        self.transport_original = paired["original"]
        operation = self.transport_original["operation_id"]
        registered = await self.post_view(NativePairedTransportView(self.hass, "register"), {
            "version": 1, "operation_id": operation,
            "apple_proof": {"key_id_b64": base64.b64encode(b"A" * 32).decode(), "proof_b64": "QQ=="}}, **transport_headers)
        self.assertEqual(registered.status, 200, registered.body)
        self.raw_token = b"A" * 32
        self.request = {"contract_version": 1, "session_id": self.active.session_id,
            "purpose_id": display["purpose_id"], "original_authorize_request_sha256": display["request_sha256"],
            "consent_revision": 1, "transport_operation_id": operation, "activity_id": "original:opaque.activity",
            "presentation_id": "original-presentation", "presentation_generation": "original-generation",
            "apns_environment": "production", "platform": "ipados",
            "attributes_utf8_b64u": base64.urlsafe_b64encode(
                b'{"presentationID":"original-presentation"}').decode().rstrip("="),
            "native_token_sha256": hashlib.sha256(self.raw_token).hexdigest(),
            "expected_registration_operation_id": None}

    async def upstream(self, origin, path, body, headers, *, guard, deadline, receipt_guard=None):
        guard()
        self.assertEqual(headers, {"Authorization": "Bearer djci_" + "A" * 43})
        self.assertEqual(origin, "https://api.djconnect.dev")
        self.api_calls.append(path)
        now = self.neutral._wall_ms()
        if path.endswith("/resolve"):
            result = {"contract_version": 1, "install_credential_id": "ordinary-credential",
                "ha_install_id": "synthetic-ha"}
        elif path == neutral.PREFIX + "challenge":
            self.paired_challenge = result = {"version": 1, "audience": neutral.AUDIENCE,
                "operation_id": body["operation_id"], "ha_install_id": "synthetic-ha",
                "install_credential_id": "ordinary-credential", "challenge_id": "neutral-challenge",
                "challenge_nonce": "A" * 43, "expires_at_ms": now + 60_000}
        elif path == neutral.PREFIX + "register":
            source = self.transport_original
            self.neutral_spki = base64.b64decode(body["core_public_key_spki_b64"])
            statement = canonical([neutral.DOMAIN, "POST", path, self.paired_challenge, source])
            self.verify_signature(self.neutral_spki, body["core_signature_b64url"], statement)
            result = {key: source[key] for key in ("version", "operation_id", "pairing_generation",
                "core_key_thumbprint", "client_type", "apns_environment")}
            result.update(state="registered", audience=neutral.AUDIENCE, ha_install_id="synthetic-ha",
                install_credential_id="ordinary-credential", transcript_sha256=hashlib.sha256(statement).hexdigest(),
                evidence_expires_at_ms=now + 90_000)
            self.central_state = "registered"
        elif path == neutral.PREFIX + "status":
            result = {"version": 1, "state": self.central_state, "expires_at_ms": now + 60_000}
        elif path == END_PATH + "/retire-predecessor":
            value = body["request"]
            statement = canonical(["DJC-ORDINARY-ACTIVITY-RETIRE-PREDECESSOR-V1", "POST", path, value])
            self.verify_signature(self.neutral_spki, body["neutral_core_signature_b64url"], statement)
            if getattr(self, "hold_predecessor", False):
                return IssuerHTTPReply(503, {})
            result = {"version": 1, "state": "predecessor_retired", "operation_id": value["operation_id"],
                      "predecessor_authorize_request_sha256": value["predecessor_authorize_request_sha256"]}
        elif path == PREFIX + "challenge":
            self.assertNotIn("apns_token", body)
            self.assertEqual(body["owner_binding_sha256"], self.transport_original["owner_binding"])
            self.assertEqual(body["device_binding_sha256"], self.transport_original["device_binding"])
            self.target_challenge = result = {"version": 1, "challenge_id": str(uuid.uuid4()),
                "nonce_b64url": "A" * 43, "first_role": True, "original_sha256": digest(body),
                "deadline_ms": min(now + 4800, body["expires_at_ms"])}
            if self.end_consent_during_challenge:
                await self.consent(False, 1)
                await self.consent(True, 2)
        elif path == PREFIX + "confirm":
            source = body["original"]
            spki = base64.b64decode(body["role_core_public_key_spki_b64"])
            self.assertNotEqual(spki, self.neutral_spki)
            self.role_spki = spki
            self.registered_original = source
            role, first = signing_transcripts(source, self.target_challenge, now_ms=now,
                paired_evidence_expires_ms=now + 60_000)
            self.verify_signature(spki, body["role_core_signature_b64url"], role)
            self.verify_signature(self.neutral_spki, body["neutral_core_signature_b64url"], first)
            self.assertEqual(bytes.fromhex(body["apns_token"]), self.raw_token)
            if self.held_confirmation is not None:
                # Model D1 confirm either just before or just after OFF's transaction.
                self.first_confirm_entered.set()
                await self.first_confirm_release.wait()
                if self.held_confirmation == "before_commit" and self.withdrawn_generation is not None:
                    return SimpleNamespace(status=503, body={})
            result = {key: source[key] for key in ("activity_id", "presentation_id", "presentation_generation",
                "consent_generation", "apns_environment")}
            result.update(version=1, state="registered", token_role="live_activity_update",
                registration_operation_id=source["operation_id"], expires_at_ms=source["original_activity_expires_at_ms"])
            if "update_scope" in source and not self.omit_update_echo:
                result["update_scope"] = source["update_scope"]
        elif path == PREFIX + "withdraw-first":
            self.assertEqual(set(body), {"version", "original", "challenge_id", "role_core_public_key_spki_b64",
                "role_core_signature_b64url", "neutral_core_signature_b64url"})
            source = body["original"]
            self.assertEqual(self.target_challenge["challenge_id"], body["challenge_id"])
            role_bytes, pair_bytes = first_target_withdrawal_transcripts(source, self.target_challenge,
                now_ms=now, paired_evidence_expires_ms=now + 60_000)
            candidate = base64.b64decode(body["role_core_public_key_spki_b64"])
            self.assertNotEqual(candidate, self.neutral_spki)
            self.verify_signature(candidate, body["role_core_signature_b64url"], role_bytes)
            self.verify_signature(self.neutral_spki, body["neutral_core_signature_b64url"], pair_bytes)
            self.withdrawn_generation = source["consent_generation"]
            result = {"version": 1, "state": "withdrawn", "consent_generation": self.withdrawn_generation}
            self.withdrawal_signal.set()
        elif path in (UPDATE_PATH + "/challenge", PLAYBACK_UPDATE_PATH + "/challenge"):
            source = self.registered_original
            private = path == PLAYBACK_UPDATE_PATH + "/challenge"
            self.assertEqual(source["update_scope"], PLAYBACK_UPDATE_SCOPE if private else UPDATE_SCOPE)
            self.assertEqual(body["event"], "playback_update" if private else "update")
            self.assertEqual(body["registration_operation_id"], source["operation_id"])
            self.assertEqual(body["activity_id"], source["activity_id"])
            self.assertEqual(body["consent_generation"], source["consent_generation"])
            self.assertEqual(body["transport_operation_id"], source["transport_operation_id"])
            self.assertEqual(set(body), {"version", "event", "operation_id", "registration_operation_id",
                "transport_operation_id", "activity_id", "session_binding_sha256", "consent_generation",
                "original_authorize_request_sha256", "issued_at_ms", "expires_at_ms", "revision",
                "source_observed_at_ms", "source_expires_at_ms"} | ({"playback"} if private else set()))
            self.update_request = dict(body)
            self.update_challenge = result = {"version": 1, "challenge_id": str(uuid.uuid4()),
                "nonce_b64url": "B" * 42 + "A", "request_sha256": digest(body),
                "deadline_ms": min(now + 4800, body["expires_at_ms"])}
            self.update_challenge_entered.set()
            if self.hold_update_challenge:
                await self.update_challenge_release.wait()
        elif path in (UPDATE_PATH, PLAYBACK_UPDATE_PATH):
            self.assertEqual(body["request"], self.update_request)
            self.assertEqual(body["challenge_id"], self.update_challenge["challenge_id"])
            transcript = playback_update_signing_transcript if path == PLAYBACK_UPDATE_PATH else update_signing_transcript
            self.verify_signature(self.role_spki, body["role_core_signature_b64url"],
                transcript(self.update_request, self.update_challenge, now_ms=now))
            self.update_signal.set()
            if self.hold_update_receipt:
                await self.update_receipt_release.wait()
            if self.update_unknown:
                return SimpleNamespace(status=202, body={"version": 1, "state": "unknown"})
            result = {"version": 1, "state": "provider_accepted",
                "operation_id": self.update_request["operation_id"], "provider_status": 200}
        elif path == END_PATH + "/withdraw":
            request = body["request"]
            self.assertEqual(request["consent_generation"], self.registered_original["consent_generation"])
            self.verify_signature(self.role_spki, body["role_core_signature_b64url"], withdrawal_signing_transcript(request))
            self.withdrawn_generation = request["consent_generation"]
            result = {"version": 1, "state": "withdrawn", "consent_generation": self.withdrawn_generation}
            self.withdrawal_signal.set()
        elif path == END_PATH + "/challenge":
            self.assertEqual(body["event"], "end")
            self.terminal_request = dict(body)
            self.terminal_challenge = result = {"version": 1, "challenge_id": str(uuid.uuid4()),
                "nonce_b64url": "A" * 43, "request_sha256": digest(body),
                "deadline_ms": min(now + 4800, body["expires_at_ms"])}
            if self.revoke_before_terminal_dispatch:
                await self.neutral.service.live_activity_consent(self.headers,
                    enabled=False, expected_revision=1, operation_id=str(uuid.uuid4()))
                self.terminal_signal.set()
        elif path == END_PATH:
            request = self.terminal_request
            self.assertEqual(body["request"], request)
            signing = end_signing_transcript(self.registered_original, request["operation_id"],
                self.terminal_challenge, captured_ms=request["issued_at_ms"], deadline_ms=request["expires_at_ms"],
                now_ms=now)
            self.verify_signature(self.role_spki, body["role_core_signature_b64url"], signing)
            result = {"version": 1, "state": "provider_accepted",
                "operation_id": request["operation_id"], "provider_status": 200}
            self.terminal_signal.set()
        else:
            raise AssertionError(path)
        (receipt_guard or guard)()
        return SimpleNamespace(status=200, body=result)

    @staticmethod
    def verify_signature(spki, signature, statement):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from cryptography.hazmat.primitives.serialization import load_der_public_key

        raw = base64.urlsafe_b64decode(signature + "==")
        load_der_public_key(spki).verify(encode_dss_signature(int.from_bytes(raw[:32]),
            int.from_bytes(raw[32:])), statement, ec.ECDSA(hashes.SHA256()))

    async def request_target(self, action, payload):
        return await self.post_view(NativeLiveActivityTargetView(self.hass, action), payload)

    async def post_view(self, view, payload, **extra_headers):
        raw = canonical(payload)

        async def chunks(_size):
            yield raw

        return await view.post(SimpleNamespace(raw_path=view.url, content_length=len(raw),
            content=SimpleNamespace(iter_chunked=chunks),
            headers=fixture.Headers({**self.headers, **extra_headers, "Content-Type": "application/json"})))

    async def test_real_private_keys_and_sqlite_gate_exact_target_once(self):
        await self.direct_fixture()
        self.central_state = "stale"
        refused = await self.request_target("challenge", self.request)
        self.assertEqual(refused.status, 403)
        self.assertEqual(len(set(self.key_paths)), 1)
        self.assertNotIn(PREFIX + "challenge", self.api_calls)
        self.central_state = "registered"
        result = await self.request_target("challenge", self.request)
        self.assertEqual(result.status, 200, result.body)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        value = json.loads(result.body)
        self.assertEqual(value["original"]["consent_generation"], "00000000-0000-4000-8000-000000000001")
        self.assertEqual(len(set(self.key_paths)), 2)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in self.key_paths))
        confirm = {"contract_version": 1, "challenge_id": value["challenge"]["challenge_id"],
            "apns_token": self.raw_token.hex(), "apple_proof": {"key_id_b64": base64.b64encode(b"A" * 32).decode(),
                "public_key_spki_b64": base64.b64encode(b"S" * 91).decode(), "assertion_b64": "QQ==",
                "bundle_version": "40564"}}
        changed = await self.request_target("confirm", confirm | {"apns_token": (b"B" * 32).hex()})
        self.assertEqual(changed.status, 403)
        accepted = await self.request_target("confirm", confirm)
        self.assertEqual(accepted.status, 200, accepted.body)
        self.assertEqual(json.loads(accepted.body)["state"], "registered")
        self.assertEqual((await self.request_target("confirm", confirm)).status, 403)
        self.assertEqual(self.api_calls.count(PREFIX + "confirm"), 1)

    async def test_same_session_recovery_requires_fence_and_binds_successor_presentation(self):
        await self.direct_fixture()
        await self.accept_terminal_target()
        controller = self.neutral.service._live_activity_target
        target = next(iter(controller.confirmed.values()))
        recovery = {"activity_id": "new-activity", "presentation_id": str(uuid.uuid4()),
                    "presentation_generation": str(uuid.uuid4()),
                    "transport_operation_id": self.request["transport_operation_id"], "apns_environment": "production",
                    "consent_revision": 1, "consent_generation": "00000000-0000-4000-8000-000000000001"}
        request = self.authorize_request | {"operation_id": recovery["presentation_id"], "recovery": recovery}
        view = DirectRichView(self.hass, "authorize")
        self.hold_predecessor = True
        refused = await self.post_view(view, request)
        self.assertEqual(refused.status, 503, refused.body)
        self.assertTrue(target.retired)
        self.assertEqual(self.api_calls.count(END_PATH + "/retire-predecessor"), 1)
        self.hold_predecessor = False
        accepted = await self.post_view(view, request)
        self.assertEqual(accepted.status, 200, accepted.body)
        new = json.loads(accepted.body)
        self.assertNotEqual(new["purpose_id"], self.original_display["purpose_id"])
        self.assertEqual(new["request_sha256"], digest(request))
        self.assertEqual((await self.post_view(view, request)).status, 409)
        self.assertEqual(self.api_calls.count(END_PATH + "/retire-predecessor"), 2)
        old = await self.request_target("challenge", self.request)
        self.assertEqual(old.status, 403)
        new_target = self.request | {"purpose_id": new["purpose_id"],
            "original_authorize_request_sha256": new["request_sha256"], **{key: recovery[key] for key in (
                "activity_id", "presentation_id", "presentation_generation")},
            "attributes_utf8_b64u": base64.urlsafe_b64encode(canonical({"presentationID": recovery["presentation_id"]})).decode().rstrip("=")}
        self.assertEqual((await self.request_target("challenge", new_target | {"activity_id": "different-instance"})).status, 403)
        eligible = await self.request_target("challenge", new_target)
        self.assertEqual(eligible.status, 200, eligible.body)
        await self.neutral.service.live_activity_consent(self.headers,
            enabled=False, expected_revision=1, operation_id=str(uuid.uuid4()))
        self.assertEqual((await self.request_target("challenge", new_target)).status, 403)
        self.assertTrue(self.rich.purposes[new["purpose_id"]].closed)

    async def accept_terminal_target(self):
        payload = await self.direct_confirmation_payload()
        result = await self.request_target("confirm", payload)
        self.assertEqual(result.status, 200, result.body)

    async def direct_confirmation_payload(self):
        challenge = await self.request_target("challenge", self.request)
        self.assertEqual(challenge.status, 200, challenge.body)
        return {"contract_version": 1, "challenge_id": json.loads(challenge.body)["challenge"]["challenge_id"],
            "apns_token": self.raw_token.hex(), "apple_proof": {"key_id_b64": base64.b64encode(b"A" * 32).decode(),
                "public_key_spki_b64": base64.b64encode(b"S" * 91).decode(), "assertion_b64": "QQ==",
                "bundle_version": "40564"}}

    async def observe_update(self, *, position_ms=None, state="playing", item="first"):
        return await self.manager.async_update_playback_projection(
            owner_profile_id="synthetic-owner", session_id=self.active.session_id, state=state,
            media_identity=item, title="never send this private title", artist="never send this private artist",
            target_name="do not send output name", position_ms=position_ms, duration_ms=180_000)

    async def owned_updates(self):
        self.request["update_scope"] = UPDATE_SCOPE
        await self.accept_terminal_target()
        controller = self.neutral.service._live_activity_target
        return next(iter(controller.confirmed.values())).updates

    def cache_device_status(self, progress):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache
        persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                           field=CONF_LAST_DEVICE_STATUS, value={"progress_ms": progress})

    async def direct_readiness(self, **hooks):
        self.view = NativeLiveActivityReadinessView(self.hass, direct=True)
        params = dict(self.scope, platform="ios", consent_revision=1,
                      transport_operation_id=self.request["transport_operation_id"])
        reply = self.reply_session(value={"version": 1, "ready": True, "installation_id": "synthetic-ha",
            "platform": "ios", "apns_environment": "production",
            "token_role": "live_activity_update", "terminal_end_only": True}, **hooks)
        with fixture.ReadinessTests.transport(self, reply):
            return await self.get(query=urlencode(params)), reply

    async def test_device_cache_continuity_during_each_direct_readiness_consent_readback(self):
        await self.direct_fixture()
        original = self.service.async_in_transaction
        for stage in (2, 3):
            with self.subTest(stage=stage):
                reads = 0

                async def transaction(operation, **kwargs):
                    nonlocal reads
                    result = await original(operation, **kwargs)
                    if kwargs.get("finalize_authorize") is not None:
                        reads += 1
                        if reads == stage:
                            self.cache_device_status(1000 * stage)
                    return result

                with patch.object(self.service, "async_in_transaction", side_effect=transaction):
                    response, relay = await self.direct_readiness()
                self.assertGreaterEqual(reads, stage)
                self.assertEqual(response.status, 200, response.body)
                self.assertTrue(json.loads(response.body)["ready"])
                self.assertEqual(len(relay.calls), 1)
                self.assertNotIn(PREFIX + "challenge", self.api_calls)

    async def test_device_cache_continuity_during_direct_readiness_evidence(self):
        await self.direct_fixture()
        upstream = self.transport._post
        changed = False

        async def cache_at_status(*args, **kwargs):
            nonlocal changed
            result = await upstream(*args, **kwargs)
            if not changed and args[1] == neutral.PREFIX + "status":
                changed = True
                self.cache_device_status(1000)
            return result

        self.transport._post = cache_at_status
        response, relay = await self.direct_readiness()
        self.assertTrue(changed)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(len(relay.calls), 1)
        self.assertNotIn(PREFIX + "challenge", self.api_calls)

    async def test_device_cache_continuity_during_rechecked_direct_readiness(self):
        await self.direct_fixture()
        original = self.service.async_in_transaction
        reads = 0

        async def transaction(operation, **kwargs):
            nonlocal reads
            result = await original(operation, **kwargs)
            if kwargs.get("finalize_authorize") is not None:
                reads += 1
                self.cache_device_status(1000 * reads)
            return result

        with patch.object(self.service, "async_in_transaction", side_effect=transaction):
            response, relay = await self.direct_readiness()
        self.assertGreaterEqual(reads, 2)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(len(relay.calls), 1)

    async def test_device_cache_continuity_does_not_adopt_reenabled_consent_during_readiness(self):
        await self.direct_fixture()
        changed = False

        async def revoke():
            nonlocal changed
            if not changed:
                changed = True
                self.cache_device_status(1000)
                await self.consent(False, 1)
                await self.consent(True, 2)

        response, relay = await self.direct_readiness(before_headers=revoke)
        self.assertTrue(changed)
        self.assertEqual(response.status, 403, response.body)
        self.assertNotIn("ready", json.loads(response.body))
        self.assertEqual(len(relay.calls), 1)

    async def test_device_cache_continuity_from_issued_purpose_to_first_registration(self):
        await self.direct_fixture()
        upstream = self.transport._post

        async def status_at_reply(*args, **kwargs):
            reply = await upstream(*args, **kwargs)
            if args[1] in (PREFIX + "challenge", PREFIX + "confirm"):
                self.cache_device_status(1000 * len(self.api_calls))
            return reply

        self.transport._post = status_at_reply
        self.cache_device_status(1000)
        self.request["update_scope"] = UPDATE_SCOPE
        payload = await self.direct_confirmation_payload()
        self.cache_device_status(2000)
        self.assertFalse(self.neutral.service._live_activity_target.confirmed)
        result = await self.request_target("confirm", payload)
        self.assertEqual(result.status, 200, result.body)
        target, = self.neutral.service._live_activity_target.confirmed.values()
        self.assertEqual(self.api_calls.count(PREFIX + "confirm"), 1)
        self.assertEqual(target.original["operation_id"], self.registered_original["operation_id"])

    async def test_device_cache_continuity_rejects_an_untracked_equal_replacement(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.cache_device_status(1000)
        self.entry.data = dict(self.entry.data)
        await self.observe_update()
        await asyncio.wait_for(updates.task, 2)
        self.assertTrue(updates.closed)
        self.assertNotIn(UPDATE_PATH + "/challenge", self.api_calls)

    async def test_subscription_recovers_locally_without_repeating_target_or_replaying_playback(self):
        from custom_components.djconnect.native_live_activity_update import ExistingActivityUpdates
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        original = ExistingActivityUpdates.__init__
        calls = []

        def once(instance, *args, **kwargs):
            calls.append(kwargs["registered_ms"])
            if len(calls) == 1:
                raise RuntimeError("synthetic subscription failure")
            original(instance, *args, **kwargs)

        with patch.object(ExistingActivityUpdates, "__init__", once):
            await self.accept_terminal_target()
            target, = self.neutral.service._live_activity_target.confirmed.values()
            self.assertIsNone(target.updates)
            self.cache_device_status(1000)
            await asyncio.sleep(0)
            self.assertIsNotNone(target.updates)
            self.assertEqual(calls, [calls[0], calls[0]])
        self.assertNotIn(PLAYBACK_UPDATE_PATH, self.api_calls)
        await self.observe_update(position_ms=4200, item="spotify:track:"+"A"*22)
        await asyncio.wait_for(target.updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
        self.assertEqual(self.api_calls.count(PREFIX + "confirm"), 1)
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)
        self.assertEqual(self.api_calls.count(END_PATH), 1)

    async def test_subscription_retry_stops_on_revoke_and_never_extends_registration(self):
        from custom_components.djconnect.native_live_activity_update import ExistingActivityUpdates
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        with patch.object(ExistingActivityUpdates, "__init__", side_effect=RuntimeError) as create:
            await self.accept_terminal_target()
            target, = self.neutral.service._live_activity_target.confirmed.values()
            await asyncio.sleep(0)
            handle = target.subscription_retry
            self.assertIsNotNone(handle)
            self.assertEqual(create.call_count, 2)
            await self.neutral.service.live_activity_consent(self.headers,
                enabled=False, expected_revision=1, operation_id=str(uuid.uuid4()))
            await asyncio.wait_for(self.withdrawal_signal.wait(), 2)
            self.assertTrue(handle.cancelled())
            self.assertTrue(target.retired)
            self.assertIsNone(target.updates)
            self.assertIsNone(target.subscription_retry)
        self.assertEqual(self.api_calls.count(PREFIX + "confirm"), 1)
        self.assertNotIn(PLAYBACK_UPDATE_PATH, self.api_calls)

    async def test_subscription_outage_preserves_terminal_dispatch_and_cancels_pending_repair(self):
        from custom_components.djconnect.native_live_activity_update import ExistingActivityUpdates
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        with patch.object(ExistingActivityUpdates, "__init__", side_effect=RuntimeError):
            await self.accept_terminal_target()
            target, = self.neutral.service._live_activity_target.confirmed.values()
            await asyncio.sleep(0)
            handle = target.subscription_retry
            await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
            await asyncio.wait_for(self.terminal_signal.wait(), 2)
            self.assertTrue(handle.cancelled())
            self.assertIsNone(target.subscription_retry)
        self.assertEqual(self.api_calls.count(END_PATH), 1)
        self.assertNotIn(PLAYBACK_UPDATE_PATH, self.api_calls)

    async def test_registered_activity_keeps_update_and_end_across_device_status_cache_writes(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        target, = self.neutral.service._live_activity_target.confirmed.values()
        original = target.original["operation_id"]
        updates = target.updates
        strict = self.capture()
        self.cache_device_status(1000)
        self.assertFalse(strict.pair.current())
        strict.retire()
        self.assertTrue(target.pair.registration.current_widget_pair())
        await self.observe_update(position_ms=1000, item="spotify:track:" + "A" * 22)
        await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
        self.assertEqual(self.update_request["registration_operation_id"], original)
        self.cache_device_status(2000)
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)
        self.assertEqual(self.api_calls.count(END_PATH), 1)
        self.assertEqual(self.terminal_request["registration_operation_id"], original)
        self.assertEqual(self.api_calls.count(PREFIX + "confirm"), 1)

    async def test_registration_replacement_after_diagnostic_refresh_uses_exact_predecessor(self):
        await self.direct_fixture()
        previous = await self.owned_updates()
        original = self.registered_original["operation_id"]
        self.cache_device_status(1000)
        self.raw_token = b"B" * 32
        self.request.update(expected_registration_operation_id=original,
                            native_token_sha256=hashlib.sha256(self.raw_token).hexdigest())
        await self.accept_terminal_target()
        self.assertTrue(previous.closed)
        target, = self.neutral.service._live_activity_target.confirmed.values()
        self.assertNotEqual(target.original["operation_id"], original)
        self.assertEqual(target.original["expected_registration_operation_id"], original)
        self.cache_device_status(2000)
        await self.observe_update()
        await asyncio.wait_for(target.updates.task, 2)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 1)
        self.assertEqual(self.update_request["registration_operation_id"], target.original["operation_id"])

    async def test_device_cache_continuity_never_adopts_push_authority_change(self):
        from custom_components.djconnect.const import CONF_LAST_PUSH_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.cache_device_status(1000)
        persist_pair_cache(self.runtime, lambda entry, *, data: setattr(entry, "data", data),
                           field=CONF_LAST_PUSH_STATUS, value={"ios": {"push_registered": False}})
        self.cache_device_status(2000)
        await self.observe_update()
        await asyncio.wait_for(updates.task, 2)
        self.assertTrue(updates.closed)
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        self.assertNotIn(UPDATE_PATH + "/challenge", self.api_calls)
        self.assertNotIn(END_PATH + "/challenge", self.api_calls)

    async def test_device_cache_continuity_preserves_revocation_during_update(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.hold_update_challenge = True
        await self.observe_update()
        await asyncio.wait_for(self.update_challenge_entered.wait(), 2)
        self.cache_device_status(1000)
        try:
            await self.neutral.service.live_activity_consent(self.headers,
                enabled=False, expected_revision=1, operation_id=str(uuid.uuid4()))
            await asyncio.wait_for(self.withdrawal_signal.wait(), 2)
        finally:
            self.update_challenge_release.set()
        self.assertTrue(updates.closed)
        self.assertNotIn(UPDATE_PATH, self.api_calls)
        self.assertEqual(self.api_calls.count(END_PATH + "/withdraw"), 1)

    async def test_device_cache_continuity_does_not_replace_a_separate_provider(self):
        provider = SimpleNamespace(entry_id="synthetic-provider", disabled_by=None,
            state=SimpleNamespace(value="loaded"), options={}, data={
                "profile_id": "synthetic-owner", "music_backend": "spotify_direct",
                "music_account_id": "synthetic-account", "spotify_refresh_token": "SYNTHETIC-NOT-SENT"})
        self.domain[provider.entry_id] = SimpleNamespace(entry=provider)
        self.hass.config_entries.async_entries = lambda _: [self.entry, provider]
        self.entry.options["profile_backend_entry_id"] = provider.entry_id
        self.manager._history_source_contexts[self.active.session_id]["provider_entry_id"] = provider.entry_id
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.cache_device_status(1000)
        await self.observe_update()
        await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 1)
        provider.data = dict(provider.data)
        self.cache_device_status(2000)
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        self.assertFalse(self.neutral.service._live_activity_target.ending)
        self.assertNotIn(END_PATH + "/challenge", self.api_calls)

    async def test_scoped_target_preserves_legacy_separation_and_exact_update(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.assertIsNotNone(updates)
        self.assertNotIn(UPDATE_PATH, self.api_calls)
        with self.assertLogs("custom_components.djconnect.native_live_activity_update", level="DEBUG") as evidence:
            self.assertTrue(await self.observe_update(position_ms=5))
            await asyncio.wait_for(self.update_signal.wait(), 2)
            if updates.task is not None:
                await updates.task
        self.assertEqual(len(evidence.output), 1)
        self.assertIn("route=activitykit_update state=provider_accepted provider_status=200", evidence.output[0])
        self.assertTrue(await self.observe_update(position_ms=10))
        self.assertIsNone(updates.task)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 1)
        self.assertEqual(self.update_request["source_expires_at_ms"] - self.update_request["source_observed_at_ms"], 120_000)
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)
        self.assertTrue(updates.closed)
        self.assertEqual(self.api_calls.count(END_PATH), 1)

    async def test_private_playback_data_is_routed_only_with_exact_explicit_scope(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        controller = self.neutral.service._live_activity_target
        updates = next(iter(controller.confirmed.values())).updates
        # The foreground/runtime item being visible does not make it qualified.
        await self.observe_update(position_ms=5)
        self.assertNotIn(PLAYBACK_UPDATE_PATH + "/challenge", self.api_calls)
        uri = "spotify:track:" + "A" * 22
        await self.observe_update(position_ms=12345, item=uri)
        await asyncio.wait_for(self.update_signal.wait(), 2)
        if updates.task is not None:
            await updates.task
        self.assertEqual(self.update_request["playback"], {
            "item_id": hashlib.sha256(uri.encode()).hexdigest()[:24],
            "title": "never send this private title", "artist": "never send this private artist",
            "position_ms": 12345, "duration_ms": 180_000, "is_playing": True,
        })
        self.assertNotIn("do not send output name", repr(self.update_request))
        self.assertNotIn(UPDATE_PATH, self.api_calls)
        registration = self.registered_original["operation_id"]
        upgraded = await self.request_target("challenge", self.request | {"update_scope": UPDATE_SCOPE,
            "expected_registration_operation_id": registration})
        self.assertEqual(upgraded.status, 409)  # Only a new exact native Activity can select another scope.
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)
        self.assertTrue(updates.closed)
        self.assertEqual(self.api_calls.count(END_PATH), 1)

    async def test_mood_only_update_preserves_source_sample_and_original_expiration(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        await self.observe_update(position_ms=1000, item="spotify:track:" + "A" * 22)
        await asyncio.wait_for(updates.task, 2)
        original = self.update_request
        mood = "chill"
        await asyncio.sleep(1.01)
        await self.manager.async_update_mood(owner_profile_id="synthetic-owner",
            session_id=self.active.session_id, selected_mood=mood)
        if updates.task is not None:
            await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 2)
        self.assertEqual(self.update_request["playback"], original["playback"] | {"mood": mood})
        self.assertGreater(self.update_request["revision"], original["revision"])
        for field in ("source_observed_at_ms", "source_expires_at_ms"):
            self.assertEqual(self.update_request[field], original[field])

    async def test_existing_activity_receives_fresh_unchanged_playback_without_passive_grants(self):
        await self.direct_fixture()
        uri = "spotify:track:" + "E" * 22
        self.assertTrue(await self.observe_update(position_ms=1000, state="paused", item=uri))
        broadcast = self.active.broadcast
        playback = broadcast.state.playback
        self.assertFalse(broadcast.passive_grants)

        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        self.assertNotIn(PLAYBACK_UPDATE_PATH + "/challenge", self.api_calls)

        self.assertFalse(await self.observe_update(position_ms=1000, state="paused", item=uri))
        self.assertIs(broadcast.state.playback, playback)
        self.assertIsNot(broadcast.passive_observation[2], playback)
        self.assertIsNotNone(updates.task)
        await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
        self.assertEqual(self.update_request["playback"]["position_ms"], 1000)
        self.assertFalse(self.update_request["playback"]["is_playing"])

        updates.close()
        revision = broadcast.delivery_sequence
        self.assertFalse(await self.observe_update(position_ms=1000, state="paused", item=uri))
        self.assertEqual(broadcast.delivery_sequence, revision)

    async def test_fresh_track_after_busy_session_during_challenge(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        first, second = ("spotify:track:" + letter * 22 for letter in "AB")
        await self.observe_update(position_ms=1000, item=first)
        await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
        original = self.update_request["operation_id"]
        await asyncio.sleep(1.02)
        self.update_challenge_entered.clear()
        self.hold_update_challenge = True
        await self.observe_update(position_ms=1000, item=second)
        await asyncio.wait_for(self.update_challenge_entered.wait(), 2)
        held = self.update_request["operation_id"]
        with self.assertLogs("custom_components.djconnect.native_live_activity_update", level="DEBUG") as evidence:
            async with self.manager._lock:
                self.update_challenge_release.set()
                await asyncio.wait_for(updates.task, 2)
        self.assertIn("state=withheld provider_status=None", evidence.output[0])
        self.assertIn("reason=frame_busy", evidence.output[1])
        self.assertNotIn(held, str(evidence.output))
        self.assertFalse(updates.closed)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
        await asyncio.sleep(1.02)
        await self.observe_update(position_ms=2020, item=second)
        await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 2)
        self.assertNotIn(self.update_request["operation_id"], (original, held))
        self.assertEqual(self.update_request["playback"]["position_ms"], 2020)

    async def _exercise_fresh_sample(self, *, paused):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        item = "spotify:track:" + "J" * 22
        state = "paused" if paused else "playing"
        await self.observe_update(position_ms=1000, state=state, item=item)
        await asyncio.wait_for(updates.task, 2)
        original = updates.accepted_playback
        now = time.time()
        def fresh_read(seconds):
            return self.observe_update(position_ms=1000 if paused else 1000 + seconds * 1000,
                                       state=state, item=item)
        with patch("time.time", return_value=now + 91), patch.object(
                self.neutral.service, "wall", return_value=now + 91):
            self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
            if paused:
                with patch.object(self.neutral, "direct_activity_evidence", side_effect=TimeoutError):
                    await fresh_read(91)
                    await asyncio.wait_for(updates.task, 2)
                self.assertFalse(updates.closed)
                self.assertIs(updates.accepted_playback, original)
                self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
            else:
                await fresh_read(91)
                await asyncio.wait_for(updates.task, 2)
        if paused:
            with patch("time.time", return_value=now + 94), patch.object(
                    self.neutral.service, "wall", return_value=now + 94):
                await fresh_read(94)
                await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 2)
        self.assertGreater(updates.accepted_playback.stale_ms, original.stale_ms)
        self.assertNotEqual(updates.accepted_playback.operation_id, original.operation_id)

    async def test_unchanged_pause_renews_after_pre_dispatch_timeout(self):
        await self._exercise_fresh_sample(paused=True)

    async def test_long_track_renews_only_from_actual_source(self):
        await self._exercise_fresh_sample(paused=False)

    async def test_private_long_track_requires_new_source_and_later_expiry(self):
        from dataclasses import replace
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        await self.observe_update(position_ms=1000, item="spotify:track:" + "C" * 22)
        await asyncio.wait_for(self.update_signal.wait(), 2)
        if updates.task is not None:
            await updates.task
        sample = updates.last_playback_sample
        def needs_update(elapsed, advance):
            return updates._requires_playback_update(replace(sample,
                observed_ms=sample.observed_ms + elapsed, stale_ms=sample.stale_ms + advance,
                playback=sample.playback | {"position_ms": 1000 + elapsed}))
        self.assertFalse(needs_update(89_999, 89_999))
        self.assertFalse(needs_update(90_000, 0))
        self.assertTrue(needs_update(90_000, 90_000))
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)

    async def test_private_deferred_challenge_allows_fresh_same_track_after_cooldown(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        withheld = []
        async def transient_once(origin, path, body, headers, *, guard, deadline, receipt_guard=None):
            if path == PLAYBACK_UPDATE_PATH + "/challenge" and not withheld:
                guard()
                withheld.append(body)
                raise SurfacePushError(ACTIVITY_CHALLENGE_DEFERRED, 503)
            return await self.upstream(origin, path, body, headers, guard=guard, deadline=deadline, receipt_guard=receipt_guard)
        self.transport._post = transient_once
        uri = "spotify:track:" + "D" * 22
        await self.observe_update(position_ms=1000, item=uri)
        await asyncio.wait_for(updates.task, 2)
        await self.observe_update(position_ms=1100, item=uri)
        self.assertIsNone(updates.task)
        self.assertNotIn(PLAYBACK_UPDATE_PATH, self.api_calls)
        with patch.object(updates, "challenge_after", 0):
            await asyncio.sleep(1.02)
            self.assertIsNone(updates.task)
            await self.observe_update(position_ms=1200, item=uri)
        await asyncio.wait_for(self.update_signal.wait(), 2)
        if updates.task is not None:
            await updates.task
        self.assertEqual(self.api_calls.count(PLAYBACK_UPDATE_PATH), 1)
        self.assertGreater(self.update_request["revision"], withheld[0]["revision"])
        self.assertNotEqual(self.update_request["operation_id"], withheld[0]["operation_id"])
        self.assertEqual(self.update_request["playback"]["position_ms"], 1200)

    async def test_private_playback_is_cancelled_at_off_before_egress(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        self.hold_update_challenge = True
        await self.observe_update(position_ms=15, item="spotify:track:" + "B" * 22)
        await asyncio.wait_for(self.update_challenge_entered.wait(), 2)
        await self.neutral.service.live_activity_consent(self.headers,
            enabled=False, expected_revision=1, operation_id=str(uuid.uuid4()))
        await asyncio.wait_for(self.withdrawal_signal.wait(), 2)
        self.update_challenge_release.set()
        self.assertNotIn(PLAYBACK_UPDATE_PATH, self.api_calls)

    async def test_legacy_or_unconfirmed_opt_in_never_arms_update(self):
        await self.direct_fixture()
        await self.accept_terminal_target()
        controller = self.neutral.service._live_activity_target
        self.assertIsNone(next(iter(controller.confirmed.values())).updates)
        self.assertTrue(await self.observe_update())
        self.assertNotIn(UPDATE_PATH + "/challenge", self.api_calls)
        self.request["update_scope"] = UPDATE_SCOPE
        self.request["expected_registration_operation_id"] = self.registered_original["operation_id"]
        upgraded = await self.request_target("challenge", self.request)
        self.assertEqual(upgraded.status, 409)
        self.request["activity_id"] = "distinct-local-activity"
        self.request["expected_registration_operation_id"] = None
        self.omit_update_echo = True
        payload = await self.direct_confirmation_payload()
        reply = await self.request_target("confirm", payload)
        self.assertEqual(reply.status, 503)
        self.assertTrue(all(target.updates is None for target in controller.confirmed.values()))

    async def test_off_during_update_challenge_cannot_dispatch_or_be_rotated_back_on(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.hold_update_challenge = True
        await self.observe_update()
        await asyncio.wait_for(self.update_challenge_entered.wait(), 2)
        await self.neutral.service.live_activity_consent(self.headers,
            enabled=False, expected_revision=1, operation_id=str(uuid.uuid4()))
        await asyncio.wait_for(self.withdrawal_signal.wait(), 2)
        self.update_challenge_release.set()
        self.assertTrue(updates.closed)
        self.assertNotIn(UPDATE_PATH, self.api_calls)

    async def test_coalesces_only_the_latest_original_broadcast_observation(self):
        from custom_components.djconnect.session_runtime import RendererSafePlaybackProjection

        await self.direct_fixture()
        updates = await self.owned_updates()
        broadcast = self.active.broadcast
        async with self.manager._lock:
            for track in ("superseded", "latest"):
                playback = RendererSafePlaybackProjection.from_observation(
                    state="playing", media_identity=track, title="never send this")
                broadcast.passive_observation = (time.monotonic(), time.time(), playback)
                self.assertTrue(broadcast.update_playback(playback))
                await asyncio.sleep(0)
            revision = broadcast.delivery_sequence
            observed_ms = int(broadcast.passive_observation[1] * 1000)
            self.assertNotIn(UPDATE_PATH + "/challenge", self.api_calls)
        await asyncio.wait_for(self.update_signal.wait(), 2)
        self.assertEqual(self.update_request["revision"], revision)
        self.assertEqual(self.update_request["source_observed_at_ms"], observed_ms)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 1)
        updates.close()

    async def test_transient_pre_dispatch_challenge_drops_original_but_accepts_later_new_observation(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        withheld = []

        async def transient_once(origin, path, body, headers, *, guard, deadline, receipt_guard=None):
            if path == UPDATE_PATH + "/challenge" and not withheld:
                guard()
                self.api_calls.append(path)
                withheld.append(body)
                raise SurfacePushError(ACTIVITY_CHALLENGE_DEFERRED, 503)
            return await self.upstream(origin, path, body, headers, guard=guard, deadline=deadline, receipt_guard=receipt_guard)

        self.transport._post = transient_once
        with self.assertLogs("custom_components.djconnect.native_live_activity_update", level="DEBUG") as evidence:
            await self.observe_update(item="first-original")
            await asyncio.wait_for(updates.task, 2)
        self.assertIn("state=withheld provider_status=None", evidence.output[0])
        self.assertFalse(updates.closed)
        self.assertIsNone(updates.task)
        self.assertIn(UPDATE_PATH + "/challenge", self.api_calls)
        self.assertNotIn(UPDATE_PATH, self.api_calls)
        self.assertGreater(updates.challenge_after, updates.controller.service.monotonic() + 14)
        # A newer genuine event still cannot bypass relay backpressure.
        await self.observe_update(item="old-observation-during-cooldown")
        self.assertIsNone(updates.task)
        self.assertEqual(self.api_calls.count(UPDATE_PATH + "/challenge"), 1)
        # Move the suspended clock boundary in the fixture; no timer or replay
        # can run merely because time advances.
        with patch.object(updates, "challenge_after", 0):
            await asyncio.sleep(1.02)
            self.assertIsNone(updates.task)
            await self.observe_update(item="distinct-new-observation")
            await asyncio.wait_for(self.update_signal.wait(), 2)
            if updates.task is not None:
                await updates.task
        self.assertEqual(self.api_calls.count(UPDATE_PATH + "/challenge"), 2)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 1)
        self.assertGreater(self.update_request["revision"], withheld[0]["revision"])
        self.assertNotEqual(self.update_request["operation_id"], withheld[0]["operation_id"])
        self.assertEqual(self.update_request["registration_operation_id"], withheld[0]["registration_operation_id"])
        self.assertEqual(self.update_request["consent_generation"], withheld[0]["consent_generation"])

    async def test_terminal_capture_cancels_pending_update_before_terminal_commit(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.hold_update_challenge = True
        await self.observe_update()
        await asyncio.wait_for(self.update_challenge_entered.wait(), 2)
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)
        self.update_challenge_release.set()
        self.assertTrue(updates.closed)
        self.assertNotIn(UPDATE_PATH, self.api_calls)
        self.assertEqual(self.api_calls.count(END_PATH), 1)

    async def test_apns_backpressure_keeps_direct_updates_for_later_observations(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        upstream = self.upstream
        sent = []

        async def reject_one(origin, path, body, headers, **options):
            result = await upstream(origin, path, body, headers, **options)
            if path == PLAYBACK_UPDATE_PATH:
                sent.append(body["request"]["operation_id"])
                if len(sent) == 1:
                    result.body.update(state="provider_rejected", provider_status=429)
            return result

        with patch.object(self.transport, "_post", side_effect=reject_one):
            await self.observe_update(position_ms=1000, item="spotify:track:" + "A" * 22)
            await asyncio.wait_for(updates.task, 2)
            self.assertFalse(updates.closed)
            self.assertGreater(updates.challenge_after, updates.controller.service.monotonic() + 14)
            await self.observe_update(position_ms=1000, item="spotify:track:" + "B" * 22)
            self.assertIsNone(updates.task)
            await asyncio.sleep(1.05)
            with patch.object(updates, "challenge_after", 0):
                await self.observe_update(position_ms=2020, item="spotify:track:" + "B" * 22)
                await asyncio.wait_for(updates.task, 2)
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(*sent)
        self.assertFalse(updates.closed)
        self.assertEqual(self.update_request["playback"]["position_ms"], 2020)

    async def test_new_track_does_not_invalidate_an_inflight_direct_receipt(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        upstream = self.upstream
        in_flight, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def hold_first_receipt(origin, path, body, headers, **options):
            result = await upstream(origin, path, body, headers, **options)
            if path == PLAYBACK_UPDATE_PATH:
                sent.append(body["request"]["operation_id"])
                if len(sent) == 1:
                    in_flight.set()
                    await release.wait()
            return result

        with patch.object(self.transport, "_post", side_effect=hold_first_receipt):
            await self.observe_update(position_ms=1000, item="spotify:track:" + "A" * 22)
            task = updates.task
            await asyncio.wait_for(in_flight.wait(), 2)
            try:
                await asyncio.sleep(1.05)
                await self.observe_update(position_ms=2020, item="spotify:track:" + "B" * 22)
            finally:
                release.set()
            await asyncio.wait_for(task, 2)
        self.assertFalse(updates.closed)
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(*sent)
        self.assertEqual(self.update_request["playback"]["position_ms"], 2020)

    async def test_unknown_update_never_reissues_and_later_update_and_terminal_succeed(self):
        await self.direct_fixture()
        updates = await self.owned_updates()
        self.update_unknown = True
        with self.assertLogs("custom_components.djconnect.native_live_activity_update", level="DEBUG") as evidence:
            await self.observe_update()
            await asyncio.wait_for(self.update_signal.wait(), 2)
            if updates.task is not None:
                await updates.task
        self.assertIn("state=unknown provider_status=None", evidence.output[0])
        self.assertFalse(updates.closed)
        self.assertIsNone(updates.task)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 1)
        original = self.update_request["operation_id"]
        self.update_unknown = False
        await asyncio.sleep(1.02)
        await self.observe_update(state="paused", item="other")
        await asyncio.wait_for(updates.task, 2)
        self.assertEqual(self.api_calls.count(UPDATE_PATH), 2)
        self.assertNotEqual(original, self.update_request["operation_id"])
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)

    async def test_explicit_relay_backpressure_defers_one_fresh_operation_inside_original_window(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        upstream = self.upstream
        attempted = []

        async def busy_once(origin, path, body, headers, *, guard, deadline, receipt_guard=None):
            if path == PLAYBACK_UPDATE_PATH:
                attempted.append(body["request"])
                if len(attempted) == 1:
                    guard()
                    return IssuerHTTPReply(409, {
                        "error": "live_activity_update_backpressure", "retry_after_ms": 1})
            return await upstream(origin, path, body, headers, guard=guard, deadline=deadline,
                                  receipt_guard=receipt_guard)

        self.transport._post = busy_once
        await self.observe_update(position_ms=1000, item="spotify:track:" + "C" * 22)
        await asyncio.wait_for(updates.task, 3)
        self.assertEqual(len(attempted), 2)
        self.assertNotEqual(attempted[0]["operation_id"], attempted[1]["operation_id"])
        for key in ("revision", "source_observed_at_ms", "source_expires_at_ms", "playback"):
            self.assertEqual(attempted[0][key], attempted[1][key])
        self.assertTrue(self.update_signal.is_set())
        self.assertFalse(updates.closed)

    async def test_explicit_relay_backpressure_prefers_latest_original_over_old_frame(self):
        await self.direct_fixture()
        self.request["update_scope"] = PLAYBACK_UPDATE_SCOPE
        await self.accept_terminal_target()
        updates = next(iter(self.neutral.service._live_activity_target.confirmed.values())).updates
        upstream = self.upstream
        attempted = []

        async def change_while_busy(origin, path, body, headers, *, guard, deadline, receipt_guard=None):
            if path == PLAYBACK_UPDATE_PATH:
                attempted.append(body["request"])
                if len(attempted) == 1:
                    guard()
                    await self.observe_update(position_ms=2000, item="spotify:track:" + "D" * 22)
                    return IssuerHTTPReply(409, {
                        "error": "live_activity_update_backpressure", "retry_after_ms": 1})
            return await upstream(origin, path, body, headers, guard=guard, deadline=deadline,
                                  receipt_guard=receipt_guard)

        self.transport._post = change_while_busy
        await self.observe_update(position_ms=1000, item="spotify:track:" + "C" * 22)
        await asyncio.wait_for(updates.task, 3)
        self.assertEqual(len(attempted), 2)
        self.assertGreater(attempted[1]["revision"], attempted[0]["revision"])
        self.assertEqual(attempted[1]["playback"]["position_ms"], 2000)
        self.assertTrue(self.update_signal.is_set())
        self.assertFalse(updates.closed)

    async def test_actual_committed_session_end_dispatches_only_the_original_activity(self):
        await self.direct_fixture()
        await self.accept_terminal_target()
        origin = self.active.session_id
        with self.assertLogs(
            "custom_components.djconnect.native_live_activity_terminal", level="DEBUG",
        ) as evidence:
            end = await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=origin)
            self.assertEqual(end.session_id, origin)
            await asyncio.wait_for(self.terminal_signal.wait(), 2)
        self.assertEqual(evidence.output, [
            "DEBUG:custom_components.djconnect.native_live_activity_terminal:DJConnect push evidence: "
            "channel=live_activity route=activitykit_end state=provider_accepted provider_status=200",
        ])
        self.assertEqual(self.api_calls.count(END_PATH + "/challenge"), 1)
        self.assertEqual(self.api_calls.count(END_PATH), 1)
        self.assertEqual(self.terminal_request["registration_operation_id"], self.registered_original["operation_id"])
        self.assertIsNone(await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=origin))
        self.assertEqual(self.api_calls.count(END_PATH), 1)

    async def test_explicit_opt_out_while_terminal_challenge_is_open_blocks_dispatch(self):
        await self.direct_fixture()
        await self.accept_terminal_target()
        self.revoke_before_terminal_dispatch = True
        await self.manager.async_end(owner_profile_id="synthetic-owner", session_id=self.active.session_id)
        await asyncio.wait_for(self.terminal_signal.wait(), 2)
        await asyncio.wait_for(self.withdrawal_signal.wait(), 2)
        self.assertEqual(self.api_calls.count(END_PATH + "/challenge"), 1)
        self.assertNotIn(END_PATH, self.api_calls)
        self.assertEqual(self.api_calls.count(END_PATH + "/withdraw"), 1)

    async def check_inflight_first_role_off(self, ordering):
        await self.direct_fixture()
        self.held_confirmation = ordering
        payload = await self.direct_confirmation_payload()
        in_flight = asyncio.create_task(self.request_target("confirm", payload))
        try:
            await asyncio.wait_for(self.first_confirm_entered.wait(), 2)
            retained, = self.neutral.service._live_activity_target.confirming.values()
            self.assertEqual(retained.challenge["challenge_id"], payload["challenge_id"])
            off_id = str(uuid.uuid4())
            off = await self.neutral.service.live_activity_consent(self.headers,
                enabled=False, expected_revision=1, operation_id=off_id)
            self.assertEqual(off["revision"], 2)
            self.assertEqual(off, await self.neutral.service.live_activity_consent(self.headers,
                enabled=False, expected_revision=1, operation_id=off_id))
            later = await self.neutral.service.live_activity_consent(self.headers,
                enabled=True, expected_revision=2, operation_id=str(uuid.uuid4()))
            await asyncio.wait_for(self.withdrawal_signal.wait(), 2)
            self.assertEqual(self.withdrawn_generation, self.registered_original["consent_generation"])
            self.assertNotEqual(self.withdrawn_generation, later["operation_id"])
        finally:
            self.first_confirm_release.set()
        result = await asyncio.wait_for(in_flight, 2)
        self.assertIn(result.status, (403, 503))
        self.assertEqual(self.api_calls.count(PREFIX + "withdraw-first"), 1)
        self.assertNotIn(END_PATH, self.api_calls)

    async def test_off_during_first_confirm_uses_exact_negative_challenge_before_api_commit(self):
        await self.check_inflight_first_role_off("before_commit")

    async def test_off_during_first_confirm_purges_exact_old_consent_after_api_commit(self):
        await self.check_inflight_first_role_off("after_commit")

    async def test_failed_original_session_transition_produces_no_terminal_attempt(self):
        await self.direct_fixture()
        await self.accept_terminal_target()
        with patch.object(self.manager._persistent_sessions, "async_transition",
                          side_effect=OSError("synthetic transition failure")):
            ending = asyncio.create_task(self.manager.async_end(
                owner_profile_id="synthetic-owner", session_id=self.active.session_id))
            with self.assertRaises(OSError):
                await ending
        self.assertNotIn(END_PATH + "/challenge", self.api_calls)
        self.assertNotIn(END_PATH, self.api_calls)
        self.assertEqual(self.neutral.service._live_activity_target.ending, set())

    async def test_off_on_during_upstream_challenge_cannot_disclose_original_nonce(self):
        await self.direct_fixture()
        self.end_consent_during_challenge = True
        result = await self.request_target("challenge", self.request)
        self.assertEqual(result.status, 403, result.body)
        self.assertNotIn("challenge", json.loads(result.body))
        self.assertEqual(self.neutral.service._live_activity_target.pending, {})

    async def test_direct_readiness_requires_separate_actual_neutral_receipt_and_terminal_scope(self):
        await self.direct_fixture()
        view = NativeLiveActivityReadinessView(self.hass, direct=True)
        params = dict(self.scope, consent_revision=1,
                      transport_operation_id=self.request["transport_operation_id"])
        query = urlencode(params)

        def request():
            return SimpleNamespace(
                rel_url=SimpleNamespace(raw_path=view.url, raw_query_string=query),
                can_read_body=False, query=SimpleNamespace(items=lambda: parse_qsl(query)),
                headers=self.headers)

        self.central_state = "stale"
        with fixture.ReadinessTests.transport(self) as network:
            self.assertEqual((await view.get(request())).status, 403)
            network.assert_not_called()
        self.central_state = "registered"
        value = {"version": 1, "ready": True, "installation_id": "synthetic-ha",
            "platform": "ipados", "apns_environment": "production",
            "token_role": "live_activity_update", "terminal_end_only": True}
        session = self.reply_session(value=value)
        with fixture.ReadinessTests.transport(self, session):
            result = await view.get(request())
        self.assertEqual(result.status, 200, result.body)
        self.assertEqual(json.loads(result.body), {**self.scope, "contract_version": 1, "ready": True,
            "installation_id": "synthetic-ha", "consent_revision": 1,
            "token_role": "live_activity_update", "terminal_end_only": True})
        url, args = session.calls[0]
        self.assertEqual(url, "https://api.djconnect.dev/v1/push/live-activity/ordinary/readiness")
        self.assertEqual(args["params"], {key: params[key] for key in
            ("platform", "apns_environment", "transport_operation_id")})
        cached_read = self.reply_session(value=value, before_headers=self.storage.async_load)
        with fixture.ReadinessTests.transport(self, cached_read):
            cached = await view.get(request())
        self.assertEqual(cached.status, 200, cached.body)
        self.assertEqual(json.loads(cached.body), json.loads(result.body))
        self.assertEqual(len(cached_read.calls), 1)
        unavailable = self.reply_session(value=value | {"terminal_end_only": False})
        with fixture.ReadinessTests.transport(self, unavailable):
            self.assertEqual((await view.get(request())).status, 503)

    async def test_private_cover_can_wait_for_exact_inflight_playback_receipt(self):
        await self.direct_fixture()
        self.request.update(update_scope=PLAYBACK_UPDATE_SCOPE, platform="ios")
        await self.accept_terminal_target()
        controller = self.neutral.service._live_activity_target
        updates = next(iter(controller.confirmed.values())).updates
        self.hold_update_receipt = True
        await self.observe_update(position_ms=4200, item="spotify:track:" + "A" * 22)
        try:
            await asyncio.wait_for(self.update_signal.wait(), 2)
            request = {key: self.request[key] for key in ("activity_id", "presentation_id", "presentation_generation")}
            request.update(contract_version=1, revision=self.update_request["revision"],
                           item_id=self.update_request["playback"]["item_id"],
                           registration_operation_id=self.registered_original["operation_id"])
            reply = await self.request_target("cover-v1", request)
            self.assertEqual(reply.status, 409, reply.body)
            self.assertEqual(json.loads(reply.body)["error"], "activity_cover_receipt_pending")
            self.assertEqual((await self.request_target("cover-v1", request | {"item_id": "f" * 24})).status, 403)
        finally:
            self.update_receipt_release.set()
            if updates.task is not None:
                await updates.task
        self.assertIsNotNone(updates.accepted_playback)
        self.assertEqual((await self.request_target("cover-v1", request)).status, 404)

    async def test_private_iphone_cover_requires_exact_current_accepted_frame(self):
        await self._assert_private_cover_requires_exact_current_accepted_frame("ios")

    async def test_private_ipad_cover_requires_exact_current_accepted_frame(self):
        await self._assert_private_cover_requires_exact_current_accepted_frame("ipados")

    async def test_recovered_ipad_can_register_update_and_fetch_only_the_current_cover(self):
        await self._assert_private_cover_requires_exact_current_accepted_frame("ipados", recovered=True)
        self.assertTrue(self.runtime.surface_pair_registration.widget_only)
        self.assertIsNone(self.neutral.registered_ios_recipient(self.runtime, self.device))

    async def _assert_private_cover_requires_exact_current_accepted_frame(self, platform, *, recovered=False):
        from unittest.mock import patch
        await self.direct_fixture(recovered=recovered)
        if recovered:
            response, _ = await self.direct_readiness()
            self.assertEqual(response.status, 200, response.body)
        self.request.update(update_scope=PLAYBACK_UPDATE_SCOPE, platform=platform)
        await self.accept_terminal_target()
        controller = self.neutral.service._live_activity_target
        updates = next(iter(controller.confirmed.values())).updates
        uri = "spotify:track:" + "A" * 22
        await self.observe_update(position_ms=4200, item=uri)
        await asyncio.wait_for(self.update_signal.wait(), 2)
        if updates.task is not None:
            await updates.task
        update = updates.accepted_playback
        self.assertIsNotNone(update)
        request = {key: self.request[key] for key in ("activity_id", "presentation_id", "presentation_generation")}
        request.update(contract_version=1, revision=update.revision, item_id=update.playback["item_id"],
                       registration_operation_id=self.registered_original["operation_id"])
        missing = await self.request_target("cover-v1", request)
        self.assertEqual(missing.status, 404, missing.body)
        self.cache_device_status(5000)
        descriptor = {"slot": "now_playing", "subject": {"uri": uri}, "asset_id": "cover",
                      "expires_at": "2099-01-01T00:00:00+00:00", "height": 72, "width": 72,
                      "bytes_sha256": hashlib.sha256(b"image").hexdigest()}
        with patch("custom_components.djconnect.native_live_activity_cover._qualified_rich_artwork",
                   return_value=([descriptor], {"cover": (b"image", "image/png")}, {})):
            result = await self.request_target("cover-v1", request)
            self.assertEqual(result.status, 200, result.body)
            self.assertEqual(json.loads(result.body)["expires_at_ms"], update.stale_ms)
            self.assertEqual(base64.b64decode(json.loads(result.body)["image_b64"]), b"image")
            for key, value in (("revision", update.revision+1), ("item_id", "f"*24),
                               ("registration_operation_id", "wrong"), ("presentation_id", "wrong"),
                               ("presentation_generation", "wrong"), ("activity_id", "wrong")):
                self.assertEqual((await self.request_target("cover-v1", request | {key: value})).status, 403)
            updates.close()
            self.assertEqual((await self.request_target("cover-v1", request)).status, 403)
