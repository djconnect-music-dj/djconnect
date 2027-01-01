"""Closed HTTP adapter tests with a scoped synthetic aiohttp module; zero network."""
import asyncio
import base64
import json
import sys
import types
import unittest
from unittest.mock import patch

from tests.test_surface_issuer_owner import capture
from custom_components.djconnect.host_wake_target_wire import CORRELATION_HEADER
from custom_components.djconnect.native_installation_runtime import InstallationHTTPS
from custom_components.djconnect.surface_issuer_transport import ACTIVITY_CHALLENGE_DEFERRED, FirstKeyHTTPS, IssuerHTTPS
from custom_components.djconnect.surface_issuer_wire import PREFIX
from custom_components.djconnect.surface_push_contract import SurfacePushError


class IssuerHTTPBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original = capture()
        e = self.original.expected
        self.envelope = {'payload': {'contract_version': 1, 'purpose': 'surface_push',
            'action': 'status', 'operation_id': e.operation_id, 'delegation_id': e.delegation_id,
            'delegation_revision': 1, 'key_thumbprint': e.key_thumbprint}, 'signature': 'A' * 86}
        self.calls, self.settings, self.timeout = [], [], []
        self.raw, self.status, self.on_read = b'{"success":false}', 200, None
        self.closed, self.guard_count, self.reads = 0, 0, 0
        self.headers = {'Content-Type': 'application/json'}
        test = self
        class Headers(dict):
            def getall(self, key, default):
                value = self.get(key)
                return default if value is None else value if isinstance(value, list) else [value]
        class Response:
            def __init__(self):
                self.status = test.status
                self.content = self
                self.remaining = bytearray(test.raw)
                self.headers = Headers(test.headers)
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_):
                test.closed += 1
            async def read(self, limit):
                test.reads += 1
                if test.on_read:
                    await test.on_read()
                chunk = bytes(self.remaining[:limit])
                del self.remaining[:limit]
                return chunk
        class Session:
            def __init__(self, **kw):
                test.settings.append(kw)
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_):
                test.closed += 1
            def post(self, url, **kw):
                test.calls.append((url, kw))
                return Response()
        def timeout(**kw):
            test.timeout.append(kw)
            return kw
        self.cookies = object()
        module = types.SimpleNamespace(ClientSession=Session,
            DummyCookieJar=lambda: self.cookies, ClientTimeout=timeout)
        self.module = patch.dict(sys.modules, {'aiohttp': module})
        self.module.start()
        self.addCleanup(self.module.stop)
        self.transport = IssuerHTTPS(monotonic=lambda: 100.0)

    def guard(self):
        self.guard_count += 1

    async def send(self, **kw):
        return await self.transport.post_once(self.original, 'status', self.envelope,
            guard=self.guard, deadline=110.0, **kw)

    async def test_one_exact_origin_post_dedicated_session_no_ambient_authority_or_redirect(self):
        result = await self.send()
        self.assertEqual(result.body, {'success': False})
        self.assertEqual(len(self.calls), 1)
        url, kw = self.calls[0]
        self.assertEqual(url, self.original.origin + PREFIX + 'status')
        self.assertEqual(self.settings[0]['trust_env'], False)
        self.assertIs(self.settings[0]['cookie_jar'], self.cookies)
        self.assertIsNone(self.settings[0]['auth'])
        self.assertIsNone(kw['proxy'])
        self.assertIsNone(kw['auth'])
        self.assertFalse(kw['allow_redirects'])
        self.assertEqual(set(kw['headers']), {'Content-Type', 'Accept', 'Accept-Encoding'})
        self.assertEqual(kw['headers']['Accept-Encoding'], 'identity')
        self.assertNotIn('Authorization', kw['headers'])
        self.assertEqual(self.timeout, [{'total': 10.0}])
        self.assertEqual(self.closed, 2)
        self.assertGreaterEqual(self.guard_count, 6)

    async def test_ordinary_target_confirm_requires_one_exact_correlation_header(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        for invalid in (None, "A" * 64, ["a" * 64, "a" * 64]):
            with self.subTest(invalid=invalid):
                self.headers[CORRELATION_HEADER] = invalid
                with self.assertRaisesRegex(SurfacePushError, "surface_issuer_response_invalid"):
                    await transport.post_host_wake_target("confirm", {}, "djci_example",
                        guard=self.guard, deadline=110.0)
        self.headers[CORRELATION_HEADER] = "a" * 64
        reply = await transport.post_host_wake_target("confirm", {}, "djci_example", guard=self.guard, deadline=110.0)
        self.assertEqual(reply.target_request_sha256, "a" * 64)
        self.assertEqual(self.calls[-1][0],
            "https://api.djconnect.dev/v1/push/host-app-wake/enrollment/ordinary/target/confirm")
        self.assertIsNone((await transport.post_host_wake_target("challenge", {}, "djci_example",
            guard=self.guard, deadline=110.0)).target_request_sha256)

    async def test_only_transient_role_reads_are_eligible_for_retry(self):
        from custom_components.djconnect.native_widget_project_role import PATH, READ_DEFERRED

        async def send(path):
            with self.assertRaises(SurfacePushError) as error:
                await self.transport._post(self.original.origin, path, {}, {}, guard=self.guard, deadline=110.0)
            return error.exception.code

        for status in (403, 429, 500, 502, 503, 504):
            self.status = status
            self.assertEqual(await send(PATH) == READ_DEFERRED, status in (502, 503, 504))
            self.assertNotEqual(await send("/v1/push/native/key/register"), READ_DEFERRED)
        self.status, self.raw = 200, b"invalid"
        self.assertNotEqual(await send(PATH), READ_DEFERRED)

        async def timeout():
            raise TimeoutError

        self.on_read = timeout
        self.assertEqual(await send(PATH), READ_DEFERRED)

    async def test_registration_diagnostics_distinguish_relay_response_and_timeout(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        self.status = 403
        self.headers["Content-Type"] = "text/html"
        self.headers["CF-Ray"] = "1234567890abcdef-AMS"
        self.raw = b"fixture-private-response"
        with self.assertLogs("custom_components.djconnect.surface_issuer_transport", "DEBUG") as logs:
            with self.assertRaisesRegex(SurfacePushError, "surface_issuer_outcome_unknown") as error:
                await transport.post_paired_transport("register", {"proof": "fixture-private-proof"},
                    "fixture-private-token", guard=self.guard, deadline=110.0)
            self.assertEqual(error.exception.status, 502)
        self.assertIn("lane=paired_transport phase=response_status http_status=403 response_format=other "
                      "relay_ray=1234567890abcdef-AMS", logs.output[0])
        self.assertNotIn("fixture-private", logs.output[0])
        self.assertEqual(self.reads, 0)
        self.status = 200
        self.headers["Content-Type"] = "application/json"
        self.headers["CF-Ray"] = "fixture-private-ray"

        async def timeout():
            raise TimeoutError("fixture-private-timeout")

        self.on_read = timeout
        with self.assertLogs("custom_components.djconnect.surface_issuer_transport", "DEBUG") as logs:
            with self.assertRaisesRegex(SurfacePushError, "surface_issuer_outcome_unknown"):
                await transport.post_first_key("register", {}, "fixture-private-token",
                    currentness={}, guard=self.guard, deadline=110.0)
        self.assertIn("lane=widget_first_key phase=response_body http_status=200 failure=timeout", logs.output[0])
        self.assertNotIn("fixture-private", logs.output[0])

    async def test_widget_role_diagnostics_distinguish_selection_and_enrolment(self):
        for suffix, lane, expected in (
                ("project-widget-role/status", "widget_role_selection", "native_project_widget_role_read_rejected"),
                ("enrol", "widget_role_enrolment", "surface_issuer_outcome_unknown")):
            with self.subTest(lane=lane):
                self.status, self.raw = 403, b"fixture-private-response"
                with self.assertLogs("custom_components.djconnect.surface_issuer_transport", "WARNING") as logs:
                    with self.assertRaisesRegex(SurfacePushError, expected) as error:
                        await self.transport._post(self.original.origin,
                            "/v1/push/native/installation/issuer/" + suffix, {"proof": "fixture-private-proof"},
                            {"Authorization": "Bearer fixture-private-token"}, guard=self.guard, deadline=110.0)
                    self.assertEqual(error.exception.status, 502)
                self.assertIn(f"lane={lane} phase=response_status http_status=403", logs.output[0])
                self.assertNotIn("fixture-private", logs.output[0])
                self.assertNotIn("X-DJConnect-Registration-Diagnostic", self.calls[-1][1]["headers"])
        self.assertEqual(self.reads, 0)

    async def test_registration_reads_only_one_allowlisted_relay_diagnostic(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        self.status = 503
        header = "X-DJConnect-Registration-Diagnostic"
        for value, expected in (("apple_certificate_status", "apple_certificate_status"),
                (["signed_release", "registration_store"], None), ("fixture-secret", None)):
            with self.subTest(value=value):
                self.headers[header] = value
                with self.assertLogs("custom_components.djconnect.surface_issuer_transport", "WARNING") as logs:
                    with self.assertRaisesRegex(SurfacePushError, "surface_issuer_outcome_unknown") as error:
                        await transport.post_paired_transport("register", {}, "djci_example",
                            guard=self.guard, deadline=110.0)
                self.assertEqual(error.exception.status, 502)
                self.assertIn(f"relay_diagnostic={expected}", logs.output[0])
                self.assertNotIn("fixture-secret", logs.output[0])
                self.assertEqual(self.calls[-1][1]["headers"][header], "1")
        self.assertEqual(self.reads, 0)

    async def test_first_key_register_can_send_maximum_attestation(self):
        proof = base64.b64encode(bytes(16_384)).decode("ascii")
        body = {"apple_proof": {"kind": "attestation", "proof_b64": proof}}
        transport = FirstKeyHTTPS(self.original.origin, machine_headers=lambda _: {
            "CF-Access-Client-Id": "fixture-client", "CF-Access-Client-Secret": "fixture-secret",
        }, monotonic=lambda: 100.0)
        await transport.post_first_key("register", body,
            "djci_example", currentness={"fixture": True}, guard=self.guard, deadline=110.0)
        url, request = self.calls[0]
        self.assertEqual(url, self.original.origin + "/v1/push/native/key/register")
        self.assertEqual(request["headers"]["Authorization"], "Bearer djci_example")
        self.assertEqual(request["headers"]["X-DJC-First-Key-Currentness"], '{"fixture":true}')
        self.assertFalse(request["allow_redirects"])
        self.assertEqual(json.loads(request["data"]), body)
        self.assertGreater(len(request["data"]), 16_384)

    async def test_first_key_limits_apply_to_the_entire_serialized_request(self):
        transport = FirstKeyHTTPS(self.original.origin, machine_headers=lambda _: {
            "CF-Access-Client-Id": "fixture-client", "CF-Access-Client-Secret": "fixture-secret",
        }, monotonic=lambda: 100.0)
        for action, limit in (("register", 32_768), ("challenge", 16_384),
                ("status/challenge", 16_384), ("status", 16_384)):
            with self.subTest(action=action):
                await transport.post_first_key(action,
                    {"pad": "x" * (limit - 10)}, "djci_example", currentness={"fixture": True},
                    guard=self.guard, deadline=110.0)
                self.assertEqual(len(self.calls[-1][1]["data"]), limit)
                sent = len(self.calls)
                with self.assertRaises(SurfacePushError) as error:
                    await transport.post_first_key(action,
                        {"pad": "x" * (limit - 9)}, "djci_example", currentness={"fixture": True},
                        guard=self.guard, deadline=110.0)
                self.assertEqual(error.exception.status, 413)
                self.assertEqual(len(self.calls), sent)

    async def test_retirement_requires_its_own_machine_identity(self):
        body = {"event_id": "fixture"}
        transport = FirstKeyHTTPS(self.original.origin, monotonic=lambda: 100.0)
        with self.assertRaisesRegex(SurfacePushError, "native_machine_authority_unavailable"):
            await transport.post_retirement(body, guard=self.guard, deadline=110.0)
        self.assertEqual(self.calls, [])
        selected_origins = []

        def machine_headers(origin):
            selected_origins.append(origin)
            return {"CF-Access-Client-Id": "fixture-client",
                    "CF-Access-Client-Secret": "fixture-secret"}

        transport = FirstKeyHTTPS(self.original.origin, machine_headers=machine_headers,
                                   monotonic=lambda: 100.0)
        await transport.post_retirement(body, guard=self.guard, deadline=110.0)
        url, request = self.calls[0]
        self.assertEqual(selected_origins, [self.original.origin])
        self.assertEqual(url, self.original.origin + "/v1/push/native/key/retire")
        self.assertEqual(request["data"], b'{"event_id":"fixture"}')
        self.assertIn("CF-Access-Client-Id", request["headers"])
        self.assertNotIn("Authorization", request["headers"])
        self.assertFalse(request["allow_redirects"])

    async def test_first_key_owner_change_rejects_response(self):
        transport = FirstKeyHTTPS(self.original.origin, machine_headers=lambda _: {
            "CF-Access-Client-Id": "fixture-client", "CF-Access-Client-Secret": "fixture-secret",
        }, monotonic=lambda: 100.0)
        current = True

        def guard():
            if not current:
                raise SurfacePushError("pairing_changed", 403)

        async def retire():
            nonlocal current
            current = False

        self.on_read = retire
        with self.assertRaisesRegex(SurfacePushError, "pairing_changed"):
            await transport.post_first_key("register", {}, "djci_example", currentness={"fixture": True},
                guard=guard, deadline=110.0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.closed, 2)

    async def test_compression_and_nonjson_rejected_before_any_body_read(self):
        for headers in ({'Content-Type': 'text/html'},
                {'Content-Type': 'application/json', 'Content-Encoding': 'gzip'},
                {'Content-Type': 'application/json', 'Content-Encoding': 'br'},
                {'Content-Type': 'application/json', 'Content-Encoding': 'identity, gzip'},
                {'Content-Type': 'application/json; charset=utf-16'},
                {'Content-Type': ['application/json', 'text/html']},
                {'Content-Type': 'application/json', 'Content-Encoding': ['identity', 'gzip']}, {}):
            self.headers = headers
            before = self.reads
            with self.subTest(headers=headers):
                with self.assertRaises(SurfacePushError):
                    await self.send()
                self.assertEqual(self.reads, before)
        self.assertIs(self.settings[-1].get('auto_decompress'), False)

    async def test_ordinary_json_utf8_identity_positive_control_no_auto_unpacking(self):
        self.headers = {'Content-Type': 'application/json; charset=UTF-8', 'Content-Encoding': 'identity'}
        result = await self.send()
        self.assertEqual(result.body, {'success': False})
        self.assertIs(self.settings[-1].get('auto_decompress'), False)

    async def test_only_event_can_read_a_bounded_negative_provider_receipt(self):
        self.status = 502
        self.raw = b'{"success":false,"operation_state":"provider_rejected"}'

        async def post(action):
            return await self.transport._post("https://local.test", "/v1/push/surface/" + action, {}, {},
                                              guard=self.guard, deadline=110.0)
        with self.assertRaises(SurfacePushError):
            await post("register")
        self.assertEqual(self.reads, 0)
        result = await post("event")
        self.assertEqual(result.status, 502)
        self.assertEqual(result.body["operation_state"], "provider_rejected")
        self.raw = b'{"success":true,"operation_state":"provider_accepted"}'
        with self.assertRaises(SurfacePushError):
            await post("event")

    async def test_redirect_and_failure_are_unknown_without_retry_or_parsing_body(self):
        for code in (301, 302, 307, 308, 401, 404, 429, 500):
            self.status, self.raw = code, b'private upstream content'
            before = len(self.calls)
            with self.subTest(code=code), self.assertRaisesRegex(SurfacePushError, 'surface_issuer_outcome_unknown'):
                await self.send()
            self.assertEqual(len(self.calls), before + 1)

    async def test_only_exact_effect_free_activity_challenge_can_report_backpressure(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        self.raw = b"private upstream body cannot appear in errors"
        for status in (429, 502, 503, 504, 403, 404, 307):
            for action in ("challenge", "update"):
                self.status = status
                expected = (ACTIVITY_CHALLENGE_DEFERRED if action == "challenge" and status in (429, 502, 503, 504)
                            else "surface_issuer_outcome_unknown")
                before = len(self.calls)
                with self.subTest(status=status, action=action), self.assertRaisesRegex(SurfacePushError, expected):
                    await transport.post_activity_update(action, {}, "djci_example", guard=self.guard, deadline=110.0)
                self.assertEqual(len(self.calls), before + 1)
        self.assertEqual(self.reads, 0)

    async def test_host_wake_dispatch_retains_exact_relay_correlation(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        send = transport.post_host_wake_dispatch
        with self.assertRaisesRegex(SurfacePushError, "surface_issuer_response_invalid"):
            await send("dispatch", {}, "djci_example", guard=self.guard, deadline=110.0)
        self.headers[CORRELATION_HEADER] = "a" * 64
        reply = await send("dispatch", {}, "djci_example", guard=self.guard, deadline=110.0)
        self.assertEqual(reply.target_request_sha256, "a" * 64)
        self.status = 202
        self.headers.pop(CORRELATION_HEADER)
        reply = await send("dispatch", {}, "djci_example", guard=self.guard, deadline=110.0)
        self.assertIsNone(reply.target_request_sha256)

    async def test_explicit_activity_disposition_is_only_read_on_update_routes(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        self.status = 409
        self.raw = b'{"error":"live_activity_update_backpressure","retry_after_ms":100}'
        result = await transport.post_activity_playback_update(
            "update", {}, "djci_example", guard=self.guard, deadline=110.0)
        self.assertEqual(result.status, 409)
        self.assertEqual(result.body, {"error": "live_activity_update_backpressure", "retry_after_ms": 100})
        with self.assertRaisesRegex(SurfacePushError, "surface_issuer_outcome_unknown"):
            await self.send()

    async def test_activity_challenge_connection_loss_never_reclassifies_dispatch(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        async def offline():
            raise OSError("private upstream address")
        self.on_read = offline
        for action, expected in (("challenge", ACTIVITY_CHALLENGE_DEFERRED), ("update", "surface_issuer_outcome_unknown")):
            before = len(self.calls)
            with self.subTest(action=action), self.assertRaisesRegex(SurfacePushError, expected):
                await transport.post_activity_update(action, {}, "djci_example", guard=self.guard, deadline=110.0)
            self.assertEqual(len(self.calls), before + 1)

    async def test_overlarge_or_duplicate_or_nonutf8_response_cannot_become_ack(self):
        for raw in (b'{"x":true,"x":false}', b'{"x":"\xff"}', b' ' * 8193):
            self.raw = raw
            before = len(self.calls)
            with self.subTest(size=len(raw)), self.assertRaises(SurfacePushError):
                await self.send()
            self.assertEqual(len(self.calls), before + 1)

    async def test_original_expiry_before_send_has_zero_session_or_request(self):
        with self.assertRaises(SurfacePushError):
            await self.transport.post_once(self.original, 'status', self.envelope,
                guard=self.guard, deadline=100.0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.settings, [])

    async def test_owner_loss_during_body_read_blocks_return_and_closes_both_contexts(self):
        def stale():
            raise SurfacePushError('synthetic_original_owner_lost')
        async def read():
            self.guard = stale
        self.on_read = read
        # Transport captures original callable; its underlying authority changes.
        valid = [True]
        def guard():
            if not valid[0]:
                stale()
        async def lose():
            valid[0] = False
        self.on_read = lose
        with self.assertRaises(SurfacePushError):
            await self.transport.post_once(self.original, 'status', self.envelope,
                guard=guard, deadline=110.0)
        self.assertEqual(self.closed, 2)
        self.assertEqual(len(self.calls), 1)

    async def test_activity_receipt_guard_cannot_authorize_sending_or_survive_owner_loss(self):
        transport = InstallationHTTPS(monotonic=lambda: 100.0)
        owner_current = True

        def send_guard():
            self.assertFalse(self.calls, "Only the receipt guard may run after the POST starts")

        def receipt_guard():
            self.assertEqual(len(self.calls), 1)
            if not owner_current:
                raise SurfacePushError("original_owner_lost", 403)

        async def revoke_owner():
            nonlocal owner_current
            owner_current = False

        self.on_read = revoke_owner
        with self.assertRaisesRegex(SurfacePushError, "original_owner_lost"):
            await transport.post_activity_playback_update("update", {}, "djci_example",
                guard=send_guard, receipt_guard=receipt_guard, deadline=110.0)
        self.assertEqual(self.closed, 2)
        self.assertEqual(len(self.calls), 1)

    async def test_cancellation_is_propagated_never_converted_to_ack_or_retry(self):
        async def cancelled():
            raise asyncio.CancelledError
        self.on_read = cancelled
        with self.assertRaises(asyncio.CancelledError):
            await self.send()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.closed, 2)


    def private_transport(self, *, origin=None):
        from custom_components.djconnect.surface_widget_private_transport import (
            PrivateWidgetHTTPS, WidgetAccessBinding,
        )
        generation = object()
        self.access_generation = generation
        binding = WidgetAccessBinding(origin or self.original.origin, generation,
            lambda: self.access_generation, "fixture-access-id", "fixture-access-secret")
        return PrivateWidgetHTTPS(binding, monotonic=lambda: 100.0)

    async def test_private_issuer_and_redeem_preserve_separate_proofs(self):
        transport = self.private_transport()
        await transport.post_once(self.original, "status", self.envelope,
            guard=self.guard, deadline=110.0)
        await transport.redeem(self.original, self.envelope, "djce_" + "A" * 43,
            guard=self.guard, deadline=110.0)
        self.assertEqual([url for url, _ in self.calls], [
            self.original.origin + PREFIX + "status",
            self.original.origin + "/v1/push/surface/enrollment/redeem"])
        issuer, redeem = [kw["headers"] for _, kw in self.calls]
        for headers in (issuer, redeem):
            self.assertEqual(headers["CF-Access-Client-Id"], "fixture-access-id")
            self.assertEqual(headers["CF-Access-Client-Secret"], "fixture-access-secret")
        self.assertNotIn("Authorization", issuer)
        self.assertEqual(redeem["Authorization"], "Bearer djce_" + "A" * 43)

    async def test_private_transport_rejects_mismatched_origin_and_management_path(self):
        transport = self.private_transport(origin="https://other.example")
        with self.assertRaisesRegex(SurfacePushError, "surface_widget_origin_changed"):
            await transport.post_once(self.original, "status", self.envelope,
                guard=self.guard, deadline=110.0)
        with self.assertRaisesRegex(SurfacePushError, "surface_widget_operation_invalid"):
            await transport.post_once(self.original, "../enrollment/revoke", self.envelope,
                guard=self.guard, deadline=110.0)
        self.assertEqual(self.calls, [])

    async def test_private_transport_discards_success_after_access_rotation(self):
        transport = self.private_transport()

        async def rotate():
            self.access_generation = object()

        self.on_read = rotate
        with self.assertRaisesRegex(SurfacePushError, "surface_widget_access_changed"):
            await transport.post_once(self.original, "status", self.envelope,
                guard=self.guard, deadline=110.0)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.calls[0][1]["allow_redirects"])

    async def test_private_relay_uses_only_admitted_widget_bearer(self):
        from custom_components.djconnect.surface_push_purpose import SurfacePurposeCredential

        transport = self.private_transport()
        capture = self.original
        expires = capture.expected.original_grant_expires_ms
        purpose = SurfacePurposeCredential(
            "djcs_" + "A" * 43, capture.origin, "fixture", capture.expected.delegation_id,
            capture.expected.scope_digest, capture.binding_id, capture.device_binding,
            capture.owner_binding, capture.grant_binding, capture.source_binding,
            capture.policy_json, expires - 1000, 100.0, lambda: True,
            wall=lambda: expires - 1000, monotonic=lambda: 100.0, private_transport=transport)
        body = {key: getattr(capture, key) for key in
            ("binding_id", "device_binding", "owner_binding")}
        admission = types.SimpleNamespace(purpose=purpose, validate=self.guard)
        from custom_components.djconnect.surface_push_relay import post_once
        await post_once(None, None, "status", body, admission)
        url, request = self.calls[0]
        self.assertEqual(url, capture.origin + "/v1/push/surface/status")
        self.assertEqual(request["headers"]["Authorization"], "Bearer " + purpose.bearer)
        self.assertEqual(request["headers"]["CF-Access-Client-Id"], "fixture-access-id")
        purpose.withdraw()
        with self.assertRaisesRegex(SurfacePushError, "surface_purpose_withdrawn"):
            await transport.relay(admission, "status", body, deadline=110.0)
        self.assertEqual(len(self.calls), 1)
