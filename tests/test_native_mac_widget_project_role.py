"""Actual paired SQLite/Core P-256; only Relay and Apple boundaries synthetic."""
import base64
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.serialization import load_der_public_key

from tests import test_native_installation_runtime as fixtures
from custom_components.djconnect import native_widget_issuer as issuer
from custom_components.djconnect import native_widget_project_role as project
from custom_components.djconnect import native_widget_reauthorization as reauth
from custom_components.djconnect.surface_issuer_transport import IssuerHTTPReply
from custom_components.djconnect.surface_push_contract import SurfacePushError
from custom_components.djconnect.surface_push_service import SurfacePushService
from custom_components.djconnect.surface_push_wire import canonical


def verify(spki, wire, signature):
    raw = base64.urlsafe_b64decode(signature + "==")
    load_der_public_key(spki).verify(utils.encode_dss_signature(
        int.from_bytes(raw[:32]), int.from_bytes(raw[32:])),
        canonical(wire).encode(), ec.ECDSA(hashes.SHA256()))


class NativeMacWidgetProjectRoleTests(unittest.IsolatedAsyncioTestCase):
    platform = "macos"
    realm = "sandbox"

    async def asyncSetUp(self):
        self.client = "ios" if self.platform == "ipados" else self.platform
        self.locator = {} if self.client == "macos" else {
            "project_release_platform": self.platform, "apns_environment": self.realm}

        f = self.fixture = fixtures.NativeInstallationRuntimeTests()
        await f.asyncSetUp()
        self.native = await f.production(client_type=self.client)
        store = fixtures.fixture.PrivateStore(Path(f.temp.name) / "mac-widget-key", "mac-widget-key")
        storage = patch("custom_components.djconnect.native_installation_key_custody._store", return_value=store)
        storage.start()
        self.addCleanup(storage.stop)
        now = int(self.native.wall())
        self.clock = [float(now), 1000.0]
        self.native.wall = lambda: self.clock[0]
        self.native.monotonic = lambda: self.clock[1]
        f.entry.modified_at = 1
        f.runtime.authorize_device_request = lambda headers, device, client: (
            headers.get("Authorization") == "Bearer " + f.runtime.device_token
            and device == f.runtime.pairing_device_id and client == self.client)
        self.source = {"backend_id": "synthetic-backend", "music_account_id": "synthetic-account",
            "provider_entry_id": "synthetic-provider", "provider_account_id": "synthetic-provider-account"}
        self.authority = SimpleNamespace(runtime=f.runtime, context=SimpleNamespace(profile_id="synthetic-owner"),
            binding="b"*64, device="d"*64, owner="e"*64, validate_now=lambda: None)
        async def resolve(*_):
            return self.authority
        a = patch("custom_components.djconnect.hybrid_service.PairedAuthority.resolve", resolve)
        b = patch("custom_components.djconnect.reply_artwork.source_admission",
                  side_effect=lambda *_: (dict(self.source), lambda: self.source_is_current))
        self.source_is_current = True
        a.start()
        b.start()
        self.addCleanup(a.stop)
        self.addCleanup(b.stop)
        self.surface = SurfacePushService(f.hass, SimpleNamespace(), f.persistence)
        f.domain["surface_push_service"] = self.surface
        self.original = self.native.transport._post
        self.native.transport._post = self.relay
        self.calls = []
        self.builds = {"40601": "a"*64, "40625": "c"*64}
        self.role_exists = False
        self.current_publication = None
        self.anchors = (None, None)
        self.modify_status = lambda reply: reply
        self.first_spki = None
        self.identity = {"device_id": f.runtime.pairing_device_id, "client_type": self.client}
        # The paired iOS fixture already completed its explicit first consent.
        if self.client != "ios":
            await self.native.consent(f.headers, enabled=True, operation_id=str(uuid.uuid4()), expected_revision=0)

    async def asyncTearDown(self):
        await self.surface.close()
        await self.fixture.asyncTearDown()
        self.fixture.doCleanups()

    async def relay(self, origin, path, body, headers, *, guard, deadline):
        guard()
        self.calls.append(path)
        self.assertEqual(headers.get("Authorization"), "Bearer " + fixtures.TOKEN)
        self.assertEqual(origin, "https://api.djconnect.dev")
        now = int(self.clock[0] * 1000)
        if path == "/v1/push/native/key/register":
            self.first_spki = base64.b64decode(body["core_public_key_spki_b64"])
            return await self.original(origin, path, body, headers, guard=guard, deadline=deadline)
        if path == project.PATH:
            receipt, publication, build, nonce = (body[x] for x in
                ("first_key_receipt", "publication_operation_id", "project_release_build", "nonce"))
            for k, v in self.locator.items():
                self.assertEqual(body[k], v)
            domain = "DJC-MOBILE-PROJECT-WIDGET-ROLE-STATUS-V1" if self.locator else project.DOMAIN
            verify(self.first_spki, [domain, "POST", path, receipt, publication, build, nonce, *self.locator.values()],
                   body["core_signature_b64url"])
            equals = publication == (self.current_publication if self.role_exists else receipt["operation_id"])
            if not equals or build not in self.builds or (not self.role_exists and build != "40601"):
                return IssuerHTTPReply(403, {"error": "MODEL-unqualified"})
            result = {"contract_version": 1, "platform": self.platform, "role": "watch_smart_stack" if self.client == "watchos" else "widgetkit",
                      "apns_environment": self.realm,
                      "app_attest_environment": "development" if self.locator and self.realm == "sandbox" else "production", "project_release_build": build,
                "publication_operation_id": publication, "nonce": nonce,
                "first_key_receipt_sha256": issuer._hash(receipt),
                "release_descriptor_sha256": self.builds[build],
                "expires_at_ms": now+4000, "grant_expires_at_ms": now+900000,
                "prior_grant_binding": self.anchors[0], "prior_source_binding": self.anchors[1]}
            return IssuerHTTPReply(200, self.modify_status(result))
        if path == issuer._ENROL or path.startswith(reauth._PREFIX):
            receipt, d = body["first_key_receipt"], body["delegation"]
            self.assertEqual(d["policy"]["target"]["extension_bundle_id"], "dev.djconnect.mac.track-insight-widget" if self.client == "macos" else "dev.djconnect.ios.watch.complications" if self.client == "watchos" else "dev.djconnect.ios.track-insight-widget")
            self.assertEqual(d["policy"]["original_grant_expires_at_ms"], now+900000)
            self.assertEqual(d["policy"]["apns_environment"], self.realm)
            if path == issuer._ENROL:
                self.anchors = (d["grant_binding"], d["source_binding"])
                self.assertEqual(set(body)-{"contract_version", "first_key_receipt", "delegation", "signature"},
                    {"project_release_platform"})
                t = [issuer._ROLE_DOMAIN, "POST", path, receipt, d, project.SUFFIX, self.platform]
            else:
                self.assertEqual((d["grant_binding"], d["source_binding"]), self.anchors)
                build = body["project_release_build"]
                self.assertIn(build, self.builds)
                if path.endswith("challenge"):
                    t = [reauth._DOMAIN, "POST", path, receipt, body["publication_operation_id"], d,
                         project.SUFFIX, self.platform, build]
                    verify(self.first_spki, t, body["signature"])
                    return IssuerHTTPReply(200, {"contract_version": 1, "api_audience": "djc-native-push/1",
                        "challenge_id": "model-role-challenge", "challenge_nonce": "A"*43,
                        "expires_at_ms": now+60000, "publication_operation_id": body["publication_operation_id"],
                        "first_key_receipt_sha256": issuer._hash(receipt), "delegation_sha256": issuer._hash(d)})
                c = body["challenge"]
                t = [reauth._DOMAIN, "POST", reauth._PREFIX+"challenge", receipt, c["publication_operation_id"], d,
                     project.SUFFIX, self.platform, build]
            if path == issuer._ENROL:
                verify(self.first_spki, t, body["signature"])
            key_hash = issuer.public_key_thumbprint(d["public_key"])
            scope = issuer._hash([issuer.DOMAIN, "delegation", d["delegation_id"], 1, d["install_id"],
                d["device_binding"], d["owner_binding"], d["grant_binding"], d["source_binding"], d["binding_id"],
                key_hash, d["policy"]])
            ack = {"contract_version": 1, "success": True, "state": "enrolled", "replayed": False,
                "delegation_id": d["delegation_id"], "delegation_revision": 1, "key_thumbprint": key_hash,
                "scope_digest": scope, "expires_at_ms": d["policy"]["original_grant_expires_at_ms"],
                "enrol_operation_id": d["operation_id"], "install_credential_id": receipt["install_credential_id"],
                "native_operation_id": receipt["operation_id"], "native_api_installation_id": receipt["api_installation_id"],
                "native_registry_generation": receipt["registry_generation"],
                "enrolment_sha256": hashlib.sha256(canonical(t).encode()).hexdigest()}
            self.role_exists = True
            self.current_publication = receipt["operation_id"]
            if path != issuer._ENROL:
                self.current_publication = c["publication_operation_id"]
                ack.update(publication_operation_id=c["publication_operation_id"],
                           reauthorization_challenge_id=c["challenge_id"])
            return IssuerHTTPReply(200, ack)
        return await self.original(origin, path, body, headers, guard=guard, deadline=deadline)

    async def enrol(self, build="40601"):
        challenge = await self.native.challenge(self.fixture.headers, **self.identity)
        return await self.native.register(self.fixture.headers, **self.identity, operation_id=challenge["operation_id"],
            apple_proof=self.fixture.proof(), project_release_build=build, **self.locator)

    async def prepare_rotation(self, receipt, build):
        self.controller = reauth.NativeWidgetReauthorization(self.native)
        self.native._widget_reauthorization = self.controller
        payload = {**self.identity, **self.locator, "operation_id": issuer._operation(int(self.clock[0]*1000)),
                   "first_key_receipt": receipt, "project_release_build": build,
                   "current_publication_operation_id": self.current_publication}
        await self.native.consent(self.fixture.headers, enabled=False, operation_id=str(uuid.uuid4()), expected_revision=1)
        await self.native.consent(self.fixture.headers, enabled=True, operation_id=str(uuid.uuid4()), expected_revision=2)
        return payload

    def record_device_status(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        runtime = self.fixture.runtime
        before = runtime.surface_pair_registration
        persist_pair_cache(runtime, lambda entry, *, data: setattr(entry, "data", data),
                           field=CONF_LAST_DEVICE_STATUS, value={"ready": True})
        self.assertIsNot(before, runtime.surface_pair_registration)
        self.assertIs(before.acknowledgement, runtime.surface_pair_registration.acknowledgement)

    async def test_device_status_between_challenge_and_original_registration_keeps_exact_owner(self):
        f = self.fixture
        code, challenge = await f.post("challenge", client_type=self.client)
        self.assertEqual(code, 200)
        self.record_device_status()
        code, result = await f.post("register", operation_id=challenge["operation_id"], client_type=self.client,
                                    apple_proof=f.proof(), project_release_build="40601", **self.locator)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["project_widget_role"]["publication_operation_id"], challenge["operation_id"])
        self.assertEqual(self.calls.count("/v1/push/native/key/register"), 1)
        self.assertEqual(self.calls.count(issuer._ENROL), 1)
        self.assertEqual((await f.post("register", operation_id=challenge["operation_id"], client_type=self.client,
                                      apple_proof=f.proof()))[0], 409)
        self.assertEqual(self.calls.count("/v1/push/native/key/register"), 1)

    async def test_device_status_after_ack_permits_receipt_only_not_a_second_role(self):
        f = self.fixture
        receipt = (await self.enrol())["first_key_receipt"]
        self.record_device_status()
        post = self.native.transport._post

        async def status_reply(origin, path, body, headers, *, guard, deadline):
            guard()
            if path == "/v1/push/native/key/status/challenge":
                self.calls.append(path)
                return IssuerHTTPReply(200, {**body, "api_audience": "djc-native-push/1",
                    **{k: receipt[k] for k in ("install_credential_id", "pairing_generation",
                                               "core_key_thumbprint", "expires_at_ms")},
                    "status_nonce_id": "test-status", "status_nonce": "A"*43,
                    "status_nonce_expires_at_ms": int(self.clock[0]*1000)+5000})
            if path == "/v1/push/native/key/status":
                self.calls.append(path)
                return IssuerHTTPReply(200, receipt)
            return await post(origin, path, body, headers, guard=guard, deadline=deadline)

        self.native.transport._post = status_reply
        self.assertEqual(await f.post("status", operation_id=receipt["operation_id"], client_type=self.client),
                         (200, receipt))
        self.assertEqual(self.calls.count("/v1/push/native/key/status"), 1)
        self.assertEqual(self.calls.count("/v1/push/native/key/register"), 1)
        self.assertEqual(self.calls.count(issuer._ENROL), 1)
        with self.assertRaises(SurfacePushError):
            await self.native.take_registered_enrollment(receipt["operation_id"])

    async def test_changed_lineage_even_with_same_ack_cannot_continue_registration(self):
        f = self.fixture
        _, challenge = await f.post("challenge", client_type=self.client)
        self.record_device_status()
        f.runtime.surface_pair_registration.credential_cache_lineage = object()
        code, result = await f.post("register", operation_id=challenge["operation_id"], client_type=self.client,
                                    apple_proof=f.proof())
        self.assertEqual((code, result), (409, {"error": "native_pair_operation_unavailable"}))
        self.assertNotIn("/v1/push/native/key/register", self.calls)

    async def test_device_status_cannot_turn_unsubmitted_challenge_into_status_or_extend_deadline(self):
        f = self.fixture
        _, challenge = await f.post("challenge", client_type=self.client)
        self.record_device_status()
        operation = {"operation_id": challenge["operation_id"], "client_type": self.client}
        self.assertEqual((await f.post("status", **operation))[0], 409)
        self.clock[1] += 121
        self.assertEqual((await f.post("register", **operation, apple_proof=f.proof()))[0], 403)
        self.assertNotIn("/v1/push/native/key/register", self.calls)
        self.assertNotIn("/v1/push/native/key/status/challenge", self.calls)

    async def test_device_status_followed_by_consent_withdrawal_blocks_original_proof(self):
        f = self.fixture
        _, challenge = await f.post("challenge", client_type=self.client)
        self.record_device_status()
        await self.native.consent(f.headers, enabled=False, operation_id=str(uuid.uuid4()), expected_revision=1)
        code, _ = await f.post("register", operation_id=challenge["operation_id"], client_type=self.client,
                               apple_proof=f.proof())
        self.assertIn(code, (403, 409))
        self.assertNotIn("/v1/push/native/key/register", self.calls)

    async def test_status_conflict_logs_only_static_reason_and_keeps_wire_opaque(self):
        f = self.fixture
        _, challenge = await f.post("challenge", client_type=self.client)
        device = f.runtime.pairing_device_id
        operation = challenge["operation_id"]
        expected = (409, {"error": "native_pair_operation_unavailable"})
        with self.assertLogs("custom_components.djconnect.native_pair_enrollment", "DEBUG") as logs:
            for requested in (operation, str(uuid.uuid4())):
                self.assertEqual(await f.post("status", operation_id=requested, client_type=self.client), expected)
            self.native.pending[device] = (self.clock[1]+1, None)
            self.assertEqual(await f.post("status", operation_id=operation, client_type=self.client), expected)
            self.native.pending.clear()
            self.assertEqual(await f.post("status", operation_id=operation, client_type=self.client), expected)
        self.assertEqual([record.getMessage() for record in logs.records],
            ["Native push first key operation unavailable action=status reason=" + reason
             for reason in ("wrong_phase", "different_operation", "busy", "absent")])
        self.assertNotIn("/v1/push/native/key/status/challenge", self.calls)

    def interrupt_role_read(self, *, twice=False, expire=False, withdraw=False):
        post = self.native.transport._post
        reads = []

        async def transient(origin, path, body, headers, *, guard, deadline):
            if path == project.PATH:
                reads.append((canonical(body), deadline))
                if expire:
                    self.clock[1] = deadline
                if withdraw:
                    self.source_is_current = False
                if twice or len(reads) == 1:
                    raise SurfacePushError(project.READ_DEFERRED, 503)
            return await post(origin, path, body, headers, guard=guard, deadline=deadline)

        self.native.transport._post = transient
        return reads

    async def test_transient_role_read_before_enrol_reuses_original_signature_and_deadline(self):
        reads = self.interrupt_role_read()
        result = await self.enrol()
        self.assertIn("project_widget_role", result)
        self.assertEqual(len(reads), 2)
        self.assertEqual(reads[0], reads[1])
        self.assertEqual(self.calls.count("/v1/push/native/key/register"), 1)
        self.assertEqual(self.calls.count(issuer._ENROL), 1)

    async def test_role_read_retry_bound(self):
        reads = self.interrupt_role_read(twice=True)
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertEqual(len(reads), 2)
        self.assertNotIn(issuer._ENROL, self.calls)

    async def test_role_read_cannot_outlive_deadline(self):
        reads = self.interrupt_role_read(expire=True)
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertEqual(len(reads), 1)
        self.assertNotIn(issuer._ENROL, self.calls)

    async def test_role_read_cannot_outlive_source(self):
        reads = self.interrupt_role_read(withdraw=True)
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertEqual(len(reads), 1)
        self.assertNotIn(issuer._ENROL, self.calls)

    async def test_real_core_key_and_signed_role_admit_distinct_future_build(self):
        positive = await self.enrol()
        first = positive["first_key_receipt"]
        self.assertEqual(positive["project_widget_role"]["project_release_build"], "40601")
        payload = await self.prepare_rotation(first, "40625")
        result = await self.controller.challenge(payload, self.fixture.headers)
        statement = [reauth._DOMAIN, "POST", reauth._PREFIX+"register", result["challenge"],
            first, result["delegation"], project.SUFFIX, self.platform, "40625"]
        self.assertEqual(base64.b64decode(result["client_data_hash_b64"]), hashlib.sha256(canonical(statement).encode()).digest())
        reply = await self.controller.register({**self.identity, "operation_id": payload["operation_id"],
            "apple_proof": {"kind": "assertion", "key_id_b64": "A"*43+"=",
                            "proof_b64": base64.b64encode(b"MODEL assertion").decode()}}, self.fixture.headers)
        self.assertEqual(reply["project_widget_role"]["project_release_build"], "40625")
        self.assertEqual(reply["project_widget_role"]["publication_operation_id"], payload["operation_id"])
        self.assertEqual(self.calls.count(project.PATH), 3)

    async def test_build_only_never_falls_back_to_legacy_or_fabricates_ready(self):
        with self.assertRaises(SurfacePushError):
            await self.enrol("40625")
        self.assertEqual(self.calls.count(project.PATH), 1)
        self.assertNotIn(issuer._ENROL, self.calls)
        self.assertFalse(self.role_exists)

    async def test_wrong_role_and_unsafe_realm_cannot_get_an_issuer_grant(self):
        self.modify_status = lambda result: {**result, "role": "moments_alert"}
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertNotIn(issuer._ENROL, self.calls)
        for platform, realm in (("ios", "sandbox"), ("watchos", "sandbox"), ("macos", "production")):
            with self.subTest(platform=platform, realm=realm), self.assertRaises(SurfacePushError):
                project.validate_locator(platform, realm, "40601")

    async def test_stale_nonce_and_deadline_do_not_enrol(self):
        self.modify_status = lambda result: {**result, "nonce": "A"*43,
                                             "expires_at_ms": int(self.clock[0]*1000)}
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertNotIn(issuer._ENROL, self.calls)

    async def test_catalogue_removed_after_challenge_prevents_register_effect(self):
        first = (await self.enrol())["first_key_receipt"]
        payload = await self.prepare_rotation(first, "40625")
        await self.controller.challenge(payload, self.fixture.headers)
        del self.builds["40625"]
        with self.assertRaises(SurfacePushError):
            await self.controller.register({**self.identity, "operation_id": payload["operation_id"],
                "apple_proof": {"kind": "assertion", "key_id_b64": "A"*43+"=", "proof_b64": "AA=="}},
                self.fixture.headers)
        self.assertNotIn(reauth._PREFIX+"register", self.calls)

    async def test_real_http_project_envelope_is_not_legacy_first_key_shape(self):
        code, result = await self.fixture.post("challenge", client_type=self.client)
        self.assertEqual(code, 200, result)
        op = result["operation_id"]
        code, result = await self.fixture.post("register", client_type=self.client, operation_id=op,
            apple_proof=self.fixture.proof(), project_release_build="40601", **self.locator)
        self.assertEqual(code, 200, result)
        self.assertEqual(set(result), {"contract_version", "first_key_receipt", "project_widget_role"})
        self.assertEqual(result["first_key_receipt"]["operation_id"], op)
        self.assertEqual(result["project_widget_role"]["publication_operation_id"], op)

    async def test_off_during_authoritative_read_prevents_successor_publication(self):
        first = (await self.enrol())["first_key_receipt"]
        payload = await self.prepare_rotation(first, "40625")
        original = self.native.transport._post

        async def withdraw(origin, path, body, headers, *, guard, deadline):
            result = await original(origin, path, body, headers, guard=guard, deadline=deadline)
            if path == project.PATH:
                self.native.transport._post = original
                await self.native.consent(self.fixture.headers, enabled=False, operation_id=str(uuid.uuid4()),
                                          expected_revision=3)
            return result

        self.native.transport._post = withdraw
        with self.assertRaises(SurfacePushError):
            await self.controller.challenge(payload, self.fixture.headers)
        self.assertNotIn(reauth._PREFIX+"challenge", self.calls)
        self.assertNotIn(reauth._PREFIX+"register", self.calls)

    async def test_release_status_for_other_first_key_is_not_authority(self):
        self.modify_status = lambda result: {**result, "first_key_receipt_sha256": "0"*64,
                                            "publication_operation_id": str(uuid.uuid4())}
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertNotIn(issuer._ENROL, self.calls)

    async def test_lost_rotation_ack_recovers_current_publication_from_retained_journal(self):
        first = (await self.enrol())["first_key_receipt"]
        original = await self.prepare_rotation(first, "40625")
        await self.controller.challenge(original, self.fixture.headers)
        proof = {"kind": "assertion", "key_id_b64": "A"*43+"=",
                 "proof_b64": base64.b64encode(b"MODEL assertion").decode()}
        await self.controller.register({**self.identity, "operation_id": original["operation_id"],
                                        "apple_proof": proof}, self.fixture.headers)

        # The Worker committed the role, the client missed the ACK, and Core
        # lost its in-memory controller in a restart.
        self.controller = reauth.NativeWidgetReauthorization(self.native)
        self.native._widget_reauthorization = self.controller
        recovery = {**original, "operation_id": issuer._operation(int(self.clock[0]*1000))}
        self.assertNotEqual(recovery["current_publication_operation_id"], self.current_publication)
        await self.controller.challenge(recovery, self.fixture.headers)
        ready = await self.controller.register({**self.identity, "operation_id": recovery["operation_id"],
                                                "apple_proof": proof}, self.fixture.headers)
        self.assertEqual(ready["project_widget_role"]["publication_operation_id"], recovery["operation_id"])
        self.assertEqual(self.calls.count(reauth._PREFIX+"register"), 2)
        self.assertEqual(self.calls.count("/v1/push/native/key/register"), 1)

    async def test_unrelated_prior_binding_fails_before_successor_challenge(self):
        first = (await self.enrol())["first_key_receipt"]
        payload = await self.prepare_rotation(first, "40625")
        self.modify_status = lambda result: {**result, "prior_source_binding": "f"*64}
        with self.assertRaises(SurfacePushError):
            await self.controller.challenge(payload, self.fixture.headers)
        self.assertNotIn(reauth._PREFIX+"challenge", self.calls)

    async def test_prior_binding_changed_between_challenge_and_register_fails_closed(self):
        first = (await self.enrol())["first_key_receipt"]
        payload = await self.prepare_rotation(first, "40625")
        await self.controller.challenge(payload, self.fixture.headers)
        self.modify_status = lambda result: {**result, "prior_grant_binding": "f"*64}
        with self.assertRaises(SurfacePushError):
            await self.controller.register({**self.identity, "operation_id": payload["operation_id"],
                "apple_proof": {"kind": "assertion", "key_id_b64": "A"*43+"=", "proof_b64": "AA=="}},
                self.fixture.headers)
        self.assertNotIn(reauth._PREFIX+"register", self.calls)

    async def test_changed_local_source_cannot_claim_prior_binding_for_new_owner_scope(self):
        first = (await self.enrol())["first_key_receipt"]
        payload = await self.prepare_rotation(first, "40625")
        self.source["music_account_id"] = "different-synthetic-local-source"
        with self.assertRaises(SurfacePushError):
            await self.controller.challenge(payload, self.fixture.headers)
        self.assertNotIn(reauth._PREFIX+"challenge", self.calls)


class NativePhoneWidgetProjectRoleTests(NativeMacWidgetProjectRoleTests):
    platform = "ios"

    async def test_other_platform_is_not_authority(self):
        self.modify_status = lambda result: {**result, "platform": "ipados" if self.platform == "ios" else "ios"}
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertNotIn(issuer._ENROL, self.calls)


class NativeTabletWidgetProjectRoleTests(NativePhoneWidgetProjectRoleTests):
    platform = "ipados"

    async def test_ipad_widget_rotation_survives_status_write_during_credential_lookup(self):
        await self._rotate_during_credential_lookup(replace_credential=False)

    async def test_ipad_widget_rotation_rejects_replaced_install_credential(self):
        await self._rotate_during_credential_lookup(replace_credential=True)

    async def _rotate_during_credential_lookup(self, *, replace_credential):
        from custom_components.djconnect.const import CONF_DJCONNECT_INSTALL_TOKEN, CONF_LAST_DEVICE_STATUS
        from custom_components.djconnect.surface_pair_journal import persist_pair_cache

        first = (await self.enrol())["first_key_receipt"]
        payload = await self.prepare_rotation(first, "40625")
        transport = self.native.transport
        post = transport._post
        original = self.fixture.runtime.surface_pair_registration
        first_call = len(self.calls)

        async def cache_during_resolve(origin, path, body, headers, *, guard, deadline):
            if path.endswith("/resolve") and self.fixture.runtime.surface_pair_registration is original:
                persist_pair_cache(
                    self.fixture.runtime, lambda entry, *, data: setattr(entry, "data", data),
                    field=CONF_LAST_DEVICE_STATUS, value={"ready": True},
                )
                if replace_credential:
                    entry = self.fixture.entry
                    entry.options = {**entry.options, CONF_DJCONNECT_INSTALL_TOKEN: "djci_" + "Z" * 43}
            return await post(origin, path, body, headers, guard=guard, deadline=deadline)

        with patch.object(transport, "_post", side_effect=cache_during_resolve):
            if replace_credential:
                with self.assertRaises(SurfacePushError):
                    await self.controller.challenge(payload, self.fixture.headers)
                self.assertNotIn(project.PATH, self.calls[first_call:])
                self.assertNotIn(reauth._PREFIX + "challenge", self.calls[first_call:])
                return
            await self.controller.challenge(payload, self.fixture.headers)
            result = await self.controller.register({
                **self.identity, "operation_id": payload["operation_id"],
                "apple_proof": {"kind": "assertion", "key_id_b64": "A"*43+"=", "proof_b64": "AA=="},
            }, self.fixture.headers)
        self.assertIsNot(self.fixture.runtime.surface_pair_registration, original)
        self.assertEqual(result["project_widget_role"]["project_release_build"], "40625")
        self.assertEqual(result["project_widget_role"]["platform"], "ipados")
        self.assertEqual(result["project_widget_role"]["apns_environment"], self.realm)
        self.assertEqual(self.calls[first_call:].count(reauth._PREFIX + "register"), 1)


class NativePhoneProductionWidgetProjectRoleTests(NativePhoneWidgetProjectRoleTests):
    realm = "production"


class NativeTabletProductionWidgetProjectRoleTests(NativeTabletWidgetProjectRoleTests):
    realm = "production"


class NativeWatchWidgetProjectRoleTests(NativePhoneWidgetProjectRoleTests):
    platform = "watchos"

    async def test_watch_needs_its_own_role_and_pair(self):
        for client, platform in (("ios", "watchos"), ("watchos", "ios"), ("watchos", "ipados")):
            with self.assertRaises(SurfacePushError):
                project.validate_locator(client, self.realm, "40625", platform)
        self.modify_status = lambda result: {**result, "role": "widgetkit"}
        with self.assertRaises(SurfacePushError):
            await self.enrol()
        self.assertNotIn(issuer._ENROL, self.calls)


class NativeWatchProductionWidgetProjectRoleTests(NativeWatchWidgetProjectRoleTests):
    realm = "production"
