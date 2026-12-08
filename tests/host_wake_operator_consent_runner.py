"""A distinct authenticated HTTP task reads one actual paired SQLite original."""
import asyncio
import base64
from hashlib import sha256
import importlib
import json
import os
from pathlib import Path
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
from multidict import CIMultiDict

from tests import test_host_wake_child_runtime as fixture
from tests.test_http_voice_helpers import install_http_stubs
from custom_components.djconnect.direct_rich_wire import RichError, canonical, digest
from custom_components.djconnect.host_wake_proxy_attempt import role_resolve_request


def encoded(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class OperatorConsentTests(fixture.HostWakeChildRuntimeTests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        install_http_stubs()
        cls.port = importlib.import_module("custom_components.djconnect.host_wake_operator_consent")
        cls.paired_http = importlib.import_module("custom_components.djconnect.host_wake_http")

    async def activate_fixture_keys(self, *, intake=False):
        for module in (self.port, self.paired_http):
            real_response = patch.object(module, "web", web)
            real_response.start()
            self.addCleanup(real_response.stop)
        self.api_key = ec.generate_private_key(ec.SECP256R1())
        self.core_key = ec.generate_private_key(ec.SECP256R1())
        self.installation_id = self.entry.data["ha_install_id"]
        self.entry.options.update({"djconnect_install_token": "djci_" + "A" * 43,
            "ha_install_id": self.installation_id, "api_base_url": "https://synthetic.invalid"})
        path = Path(self.temp.name) / "operator-consent.json"
        path.write_bytes(canonical({"purpose": "host-wake-operator-consent-v1",
            "installation_id": self.installation_id,
            **({"api_intake_origin": "https://protected-api.synthetic.invalid"} if intake else {}),
            "api_verify_spki_b64url": encoded(self.api_key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)),
            "core_signing_pkcs8_b64url": encoded(self.core_key.private_bytes(
                serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
        }))
        path.chmod(0o600)

        async def executor(callback, *args):
            return callback(*args)

        self.hass.async_add_executor_job = executor
        with patch.dict(os.environ, {"DJCONNECT_HOST_WAKE_OPERATOR_CONSENT_FILE": str(path)}):
            await self.port.async_setup_operator_consent(self.hass)
        self.broker = self.rich.host_wake_operator_consent
        self.assertIsNotNone(self.broker)

    async def held_original(self):
        ready = asyncio.get_running_loop().create_future()

        async def owner():
            attempt, handoff = await self.live_activity_handoff()
            prepare = handoff["prepare"]
            parent = self.rich.purposes[prepare["purpose_id"]]
            role = role_resolve_request(prepare, attempt.pair, parent.original, parent.context)
            ready.set_result((parent, handoff, role["scope"]))
            await self.broker.hold(attempt, canonical(handoff))

        task = asyncio.create_task(owner())
        def fail_before_ready(done):
            if not ready.done():
                error = done.exception()
                ready.set_exception(error or AssertionError("Owner ended before capture"))
        task.add_done_callback(fail_before_ready)
        self.addAsyncCleanup(self.stop_holder, task)
        return task, *await asyncio.wait_for(ready, 3)

    async def stop_holder(self, task):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def packet(self, handoff, scope, **fields):
        wire = self.port.wire
        now = wire.utc_ms()
        return {"version": wire.VERSION, "audience": wire.AUDIENCE, "installation_id": self.installation_id,
            "authorization_id": "synthetic-original-api-authorization", "handoff_id": handoff["handoff_id"],
            "prepare_request_sha256": fixture.request_sha256("prepare", handoff["prepare"]),
            "scope_sha256": digest(scope), "signed_artifact_sha256": self.signed_host.artifact_sha256,
            "signed_environment_receipt_sha256": self.signed_host.signed_environment_receipt_sha256,
            "nonce": encoded(os.urandom(32)), "issued_at_ms": now, "expires_at_ms": now + 8000, **fields}

    def signed(self, packet, *, key=None):
        data = canonical(packet)
        key = self.api_key if key is None else key
        signature = self.signature(key, b"DJC-HOST-WAKE-CONSENT-REQUEST-V1\n", data)
        return data, {"Content-Type": "application/json", self.port.wire.REQUEST_SIGNATURE: signature}

    @staticmethod
    def signature(key, domain, body):
        raw = key.sign(domain + body, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(raw)
        return encoded(r.to_bytes(32, "big") + s.to_bytes(32, "big"))

    def client(self):
        router = web.Application()
        router.router.add_post(self.port.wire.PATH, self.port.OperatorConsentView(self.hass).post)
        for operation in ("handoff", "prepare"):
            paired_view = self.paired_http.HostWakeView(self.hass, operation)
            router.router.add_post(paired_view.url, paired_view.post)
        return TestClient(TestServer(router))

    async def test_real_http_signed_response_uses_exact_owner_task_and_rejects_replay(self):
        await self.activate_fixture_keys()
        _, parent, handoff, scope = await self.held_original()
        wire = self.port.wire
        request = self.packet(handoff, scope)
        data, headers = self.signed(request)
        slot = self.broker.pending[handoff["handoff_id"]]
        async with self.client() as client:
            response = await client.post(wire.PATH, data=data, headers=headers)
            self.assertEqual(response.status, 200)
            result = await response.read()
            signature = base64.urlsafe_b64decode(response.headers[wire.RESPONSE_SIGNATURE] + "==")
            der = encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
            self.core_key.public_key().verify(der, b"DJC-HOST-WAKE-CONSENT-RESPONSE-V1\n" + result,
                ec.ECDSA(hashes.SHA256()))
            body = json.loads(result)
            self.assertEqual(body["request_sha256"], sha256(data).hexdigest())
            self.assertEqual(body["scope_sha256"], digest(scope))
            self.assertEqual(body["nonce"], request["nonce"])
            self.assertEqual(body["original_generation"], parent.generation)
            self.assertEqual(body["original_purpose_id"], parent.original.purpose_id)
            self.assertEqual(body["original_authorize_request_sha256"], parent.original.request_hash)
            self.assertLess(body["observed_at_ms"], body["handoff_expires_at_ms"])
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn(handoff["prepare"]["native_key_id_b64"], result.decode())
            replay = await client.post(wire.PATH, data=data, headers=headers)
            self.assertEqual(replay.status, 403)
            second, fresh = self.signed(self.packet(handoff, scope))
            repeated = await client.post(wire.PATH, data=second, headers=fresh)
            self.assertEqual(repeated.status, 200)
        self.assertEqual(slot.authorization_id, request["authorization_id"])
        self.assertEqual(await self.service.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT count(*) FROM djconnect_host_wake_children")), (0,))

    async def test_http_refuses_wrong_signer_scope_authorization_and_closed_original(self):
        await self.activate_fixture_keys()
        task, parent, handoff, scope = await self.held_original()
        wire = self.port.wire
        async with self.client() as client:
            bad = [self.signed(self.packet(handoff, scope), key=self.core_key),
                self.signed(self.packet(handoff, scope, scope_sha256="f" * 64)),
                self.signed(self.packet(handoff, scope,
                    signed_environment_receipt_sha256="c" * 64)),
                self.signed(self.packet(handoff, scope, installation_id="synthetic-wrong-install")),
                self.signed(self.packet(handoff, scope, issued_at_ms=1, expires_at_ms=2))]
            for unsigned, wrong_headers in bad:
                rejected = await client.post(wire.PATH, data=unsigned, headers=wrong_headers)
                self.assertEqual(rejected.status, 403)
                self.assertNotIn(wire.RESPONSE_SIGNATURE, rejected.headers)
            valid, expected_headers = self.signed(self.packet(handoff, scope))
            self.assertEqual((await client.post(wire.PATH, data=valid, headers=expected_headers)).status, 200)
            other, different = self.signed(self.packet(handoff, scope, authorization_id="synthetic-other-role"))
            self.assertEqual((await client.post(wire.PATH, data=other, headers=different)).status, 403)
            parent.retire()
            retired, signed = self.signed(self.packet(handoff, scope))
            self.assertEqual((await client.post(wire.PATH, data=retired, headers=signed)).status, 403)
        await self.stop_holder(task)
        self.assertEqual(self.broker.pending, {})

    async def test_paired_intake_notifies_protected_scheduler_and_needs_independent_ready_role(self):
        await self.activate_fixture_keys(intake=True)
        seed, handoff = await self.live_activity_handoff()
        seed.close()
        prepare = handoff["prepare"]
        parent = self.rich.purposes[prepare["purpose_id"]]
        scope = role_resolve_request(prepare, parent.context.pair, parent.original, parent.context)["scope"]
        wire, api = self.port.wire, self.port.api
        actor_id = "synthetic-approved-operator-role"
        queued = asyncio.Event()
        outgoing = []
        reading = []
        factory = self

        class Reply:
            status = 202

            def __init__(self, value):
                self.payload = canonical(value)
                self.headers = CIMultiDict({"Content-Type": "application/json", wire.REQUEST_SIGNATURE:
                    factory.signature(factory.api_key, b"DJC-HOST-WAKE-CONSENT-INTENT-ACK-V1\n", self.payload)})
                self.content = self

            async def iter_chunked(self, _):
                yield self.payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        class Session:
            def __init__(self, **options):
                factory.assertFalse(options["trust_env"])
                factory.assertFalse(options["auto_decompress"])

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                queued.set()

            def post(self, url, *, data, headers, allow_redirects, timeout):
                factory.assertEqual(url, "https://protected-api.synthetic.invalid" + wire.INTAKE_PATH)
                factory.assertFalse(allow_redirects)
                factory.assertLessEqual(timeout.total, 5)
                factory.assertNotIn("Authorization", headers)
                factory.assertEqual(headers["Accept-Encoding"], "identity")
                signature = base64.urlsafe_b64decode(headers[wire.RESPONSE_SIGNATURE] + "==")
                der = encode_dss_signature(int.from_bytes(signature[:32], "big"),
                    int.from_bytes(signature[32:], "big"))
                factory.core_key.public_key().verify(der, b"DJC-HOST-WAKE-CONSENT-INTENT-V1\n" + data,
                    ec.ECDSA(hashes.SHA256()))
                value = json.loads(data)
                factory.assertEqual(value["role_scope"], scope)
                factory.assertEqual(value["handoff_id"], handoff["handoff_id"])
                factory.assertEqual(value["scope_sha256"], digest(scope))
                factory.assertEqual(value["original_generation"], parent.generation)
                factory.assertEqual(value["original_authorize_request_sha256"], parent.original.request_hash)
                outgoing.append(value)
                return Reply({"version": wire.VERSION, "audience": wire.AUDIENCE,
                    "intent_request_sha256": sha256(data).hexdigest(), "nonce": value["nonce"],
                    "handoff_id": handoff["handoff_id"], "authorization_id": actor_id,
                    "accepted_at_ms": wire.utc_ms()})

        async def lookup(channel, route, body):
            channel._current()  # The separate existing install-auth read owns the paired task.
            self.assertEqual(route, "authorization/resolve")
            sent = json.loads(body)
            self.assertEqual(sent["scope"], scope)
            reading.append(route)
            channel.close()
            if len(reading) == 1:
                return 503, canonical({"version": api.VERSION, "success": False,
                    "error": "host_wake_authorization_unavailable"})
            return 200, canonical({**self.role, "authorization_id": actor_id,
                "request_sha256": api.request_hash(route, sent), "scope_sha256": digest(scope)})

        isolated = SimpleNamespace(ClientSession=Session, ClientTimeout=lambda **args: SimpleNamespace(**args),
            DummyCookieJar=object)
        paired = {**self.headers, "Content-Type": "application/json"}
        async with self.client() as client:
            with patch.object(self.port, "aiohttp", isolated), patch.object(self.port.HostWakeApiChannel, "post", lookup), \
                    patch.object(self.port, "_PROBE_DELAYS", (.025, .04)):
                pending = asyncio.create_task(client.post(wire.PAIRED_PATH, data=canonical(handoff), headers=paired))
                self.addAsyncCleanup(self.stop_holder, pending)
                await asyncio.wait_for(queued.wait(), 2)
                self.assertEqual(len(outgoing), 1)
                self.assertEqual(reading, [])
                self.assertFalse(pending.done())
                premature = self.paired_http.HostWakeView(self.hass, "prepare").url
                reply = await client.post(premature, data=canonical(prepare), headers=paired)
                self.assertEqual(reply.status, 403)
                self.assertFalse(self.rich.host_wake_children.children)
                request, signed_headers = self.signed(self.packet(handoff, scope, authorization_id=actor_id))
                consent = await client.post(wire.PATH, data=request, headers=signed_headers)
                self.assertEqual(consent.status, 200)
                ready = await asyncio.wait_for(pending, 2)
                self.assertEqual(ready.status, 200)
                self.assertEqual(await ready.json(), {"contract_version": 1, "handoff_id": handoff["handoff_id"],
                    "prepare_request_sha256": fixture.request_sha256("prepare", prepare), "state": "role_ready"})
        self.assertEqual(reading, ["authorization/resolve", "authorization/resolve"])
        real_prepare = fixture.HostWakeAttempt(self.hass, self.headers)
        self.ram_attempts.append(real_prepare)
        real_prepare.bind_parent("prepare", prepare)
        self.assertEqual(self.broker.preparation_authorization(real_prepare, prepare), actor_id)
        with self.assertRaises(RichError):
            self.broker.preparation_authorization(real_prepare, {**prepare, "native_token_sha256": "f" * 64})
        self.assertEqual(await self.service.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT count(*) FROM djconnect_host_wake_children")), (0,))

    async def test_original_resource_timeout_closes_pending_and_never_reserves_a_child(self):
        await self.activate_fixture_keys()
        attempt, handoff = await self.live_activity_handoff()
        raw = canonical(handoff)
        check = attempt.check
        with patch.object(attempt, "check", side_effect=lambda: min(check(), .02)):
            with self.assertRaises(RichError) as expired:
                await self.broker.hold(attempt, raw)
        self.assertEqual(expired.exception.status, 503)
        self.assertEqual(self.broker.pending, {})
        self.assertFalse(attempt.parent.closed)
        self.assertEqual(await self.service.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT count(*) FROM djconnect_host_wake_children")), (0,))

    async def test_http_rejects_noncanonical_body_and_ambient_credentials_before_lookup(self):
        await self.activate_fixture_keys()
        _, _, handoff, scope = await self.held_original()
        wire = self.port.wire
        request = self.packet(handoff, scope)
        data, headers = self.signed(request)
        async with self.client() as client:
            for body, values in ((b" " + data, headers),
                    (data, {**headers, "Authorization": "Bearer synthetic-not-operator"}),
                    (data, {**headers, "Origin": "https://synthetic.invalid"}),
                    (data, {**headers, "Content-Type": "text/plain"})):
                rejection = await client.post(wire.PATH, data=body, headers=values)
                self.assertEqual(rejection.status, 403)
                self.assertNotIn(wire.RESPONSE_SIGNATURE, rejection.headers)
            self.assertNotIn(request["nonce"], self.broker.nonces)
            success = await client.post(wire.PATH, data=data, headers=headers)
            self.assertEqual(success.status, 200)

    async def test_owner_retry_never_reserves_or_restores_same_display_parent(self):
        await self.activate_fixture_keys()
        task, _, handoff, _ = await self.held_original()
        await self.stop_holder(task)
        attempt = fixture.HostWakeAttempt(self.hass, self.headers)
        self.ram_attempts.append(attempt)
        changed = {**handoff, "handoff_id": str(uuid.uuid4()),
            "prepare": {**handoff["prepare"], "operation_id": str(uuid.uuid4())}}
        with self.assertRaises(RichError) as rejected:
            await self.broker.hold(attempt, canonical(changed))
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(self.broker.pending, {})
        self.assertEqual(await self.service.async_in_transaction(lambda tx: tx.fetchone(
            "SELECT count(*) FROM djconnect_host_wake_children")), (0,))
