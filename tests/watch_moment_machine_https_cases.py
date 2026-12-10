"""No-egress checks of the exact native Watch machine bridge wire."""

import asyncio
import base64
import json
import unittest
from unittest.mock import patch

from multidict import CIMultiDict

# isort: off
from tests import watch_stock_relay_runtime_cases as stock
from custom_components.djconnect import watch_moment_machine_https as bridge
from custom_components.djconnect.direct_rich_wire import canonical, digest
from custom_components.djconnect.watch_moment_first_key import ROLE
from custom_components.djconnect.watch_moment_relay_runtime import (
    AUDIENCE,
    SNAPSHOT_REQUEST_DOMAIN,
    SnapshotVerifiedWatchRelay,
)
# isort: on


_ENDPOINT = "https://watch-project-bridge.example" + bridge.MACHINE_PATH
_NOW = 100_000
_NONCE = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
_CAUSE = "DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1"


def _b64(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _proof(action, original, **overrides):
    domain = SNAPSHOT_REQUEST_DOMAIN if action == "owner_snapshot" else _CAUSE
    claims = {"version": 1, "installation": "synthetic-ha", "credential_id": "synthetic-credential",
              "machine_generation": 1, "action": action,
              "request_sha256": digest([domain, AUDIENCE, ROLE, action, original]),
              "issued_at_ms": _NOW, "submit_before_ms": _NOW + 8_000, **overrides}
    return "v1." + _b64(canonical(claims)) + "." + _b64(bytes(range(64)))


class _Context:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value

    async def __aexit__(self, *exc):
        return False


class _Response:
    def __init__(self, status=200, raw=b'{"version":1}', headers=None, length=None):
        self.status = status
        self.raw = raw
        self.headers = CIMultiDict(headers if headers is not None else {"Content-Type": "application/json"})
        self.content_length = length
        self.content = self

    async def iter_chunked(self, size):
        for offset in range(0, len(self.raw), size):
            yield self.raw[offset:offset + size]


class _HTTP:
    def __init__(self, response):
        self.response = response
        self.config = []
        self.calls = []

    def factory(self, **kwargs):
        self.config.append(kwargs)
        return _Context(self)

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        data = self.response(url, kwargs) if callable(self.response) else self.response
        return _Context(data)


class _Bridge(bridge.HTTPSBoundWatchRPC):
    """Test adapter deliberately supplies no production custody."""

    def capture(self, pair, scope):
        return None

    def current(self, machine):
        return False

    async def sign_machine(self, machine, transcript, guard):
        raise AssertionError("no test custody")

    def owner(self, snapshot):
        return None


class MachineHTTPSTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapter = _Bridge(project_bridge_endpoint=_ENDPOINT)
        self.http = _HTTP(_Response())
        self.now = _NOW
        self.guards = 0
        self.revoked = False
        for override in (
            patch.object(bridge, "_now_ms", side_effect=lambda: self.now),
            patch.object(bridge.aiohttp, "ClientSession", side_effect=self.http.factory),
        ):
            override.start()
            self.addCleanup(override.stop)

    def guard(self):
        self.guards += 1
        if self.revoked:
            raise PermissionError("test owner withdrawn")

    async def enroll(self, action="native_challenge", original=None, *, proof=None, wire=None):
        return await self.adapter.watch_enrollment(
            _proof(action, original) if proof is None else proof, action,
            canonical(original).decode() if wire is None else wire, self.guard,
        )

    def test_is_abstract_and_accepts_only_exact_fixed_https_origin(self):
        with self.assertRaises(TypeError):
            bridge.HTTPSBoundWatchRPC(project_bridge_endpoint=_ENDPOINT)
        for endpoint in (
            "http://watch.example" + bridge.MACHINE_PATH, "https://127.0.0.1" + bridge.MACHINE_PATH,
            "https://watch.example:443" + bridge.MACHINE_PATH, "https://x@watch.example" + bridge.MACHINE_PATH,
            "https://watch.example" + bridge.MACHINE_PATH + "?", "https://watch.example" + bridge.MACHINE_PATH + "#f",
            "https://watch.example/v1/watch/preference", "https://watch.example" + bridge.MACHINE_PATH + "/",
            "HTTPS://watch.example" + bridge.MACHINE_PATH, None,
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                _Bridge(project_bridge_endpoint=endpoint)

    async def test_exact_native_actions_and_no_ambient_credential(self):
        inputs = (
            ("native_challenge", None),
            ("pre_key_scope", _NONCE),
            ("native_register", {"test": 'unicode é " slash \\'}),
            ("native_status", {"test": False}),
            ("publication_challenge", {"test": "mint"}),
            ("publication_dispatch", {"test": "do-once"}),
            ("owner_snapshot", {"device_id": "exact-device", "version": 1, "client_nonce": _NONCE}),
        )
        for action, original in inputs:
            proof, wire = _proof(action, original), canonical(original).decode()
            if action == "owner_snapshot":
                reply = await self.adapter.watch_owner_snapshot(proof, wire, self.guard)
            elif action.startswith("publication"):
                reply = await self.adapter.watch_publication(proof, action, wire, self.guard)
            else:
                reply = await self.adapter.watch_enrollment(proof, action, wire, self.guard)
            self.assertEqual(reply, {"version": 1})
            url, call = self.http.calls[-1]
            self.assertEqual(url, _ENDPOINT)
            self.assertIs(call["allow_redirects"], False)
            self.assertIs(call["ssl"], True)
            self.assertEqual(call["headers"], {"Content-Type": "application/json", "Accept": "application/json"})
            self.assertEqual(json.loads(call["data"]), {"version": 1, "wire": wire, "action": action, "proof": proof})
            self.assertIs(self.http.config[-1]["trust_env"], False)
            self.assertIs(self.http.config[-1]["auto_decompress"], False)
            self.assertIsInstance(self.http.config[-1]["cookie_jar"], bridge.aiohttp.DummyCookieJar)
        self.assertEqual(len(self.http.calls), len(inputs))

    async def test_deny_other_action_body_role_audience_nonce_and_foreign_wire(self):
        self.assertIsNone(await self.enroll("native_status", {"x": 1}, proof=_proof("native_register", {"x": 1})))
        self.assertIsNone(await self.enroll("native_status", {"x": 1}, wire='{"x":2}'))
        self.assertIsNone(await self.enroll("native_register", {"x": 1}, wire='{"x":1,"x":1}'))
        self.assertIsNone(await self.enroll("native_challenge", {}))
        self.assertIsNone(await self.enroll("pre_key_scope", "short"))
        self.assertIsNone(await self.enroll("pre_key_scope", _NONCE, wire=canonical("A" * 43).decode()))
        for audience, role in (("bad-audience", ROLE), (AUDIENCE, "watch_smart_stack")):
            proof = _proof("native_challenge", None, request_sha256=digest(
                [_CAUSE, audience, role, "native_challenge", None]))
            self.assertIsNone(await self.enroll(proof=proof))
        self.assertIsNone(await self.adapter.watch_publication(
            _proof("native_register", {"x": 1}), "native_register", '{"x":1}', self.guard))
        owner = {"device_id": "exact-device", "version": 1, "client_nonce": _NONCE}
        changed = dict(owner, device_id="other-owner")
        self.assertIsNone(await self.adapter.watch_owner_snapshot(
            _proof("owner_snapshot", owner), canonical(changed).decode(), self.guard))
        self.assertFalse(self.http.calls)

    async def test_deny_stale_invalid_proof_and_oversize_requests_before_io(self):
        for proof in (
            _proof("native_challenge", None, issued_at_ms=_NOW-8_000, submit_before_ms=_NOW),
            _proof("native_challenge", None, issued_at_ms=_NOW+1),
            _proof("native_challenge", None, submit_before_ms=_NOW+8_001),
            _proof("native_challenge", None, machine_generation=True),
            _proof("native_challenge", None, installation="bad /"),
            _proof("native_challenge", None).rsplit(".", 1)[0] + "." + "A" * 84 + "AB",
            "A" * 4_097,
        ):
            with self.subTest(proof_length=len(proof)):
                self.assertIsNone(await self.enroll(proof=proof))
        self.assertIsNone(await self.enroll("native_register", {"x": "é" * 8_192}))
        self.assertFalse(self.http.calls)

    async def test_no_retry_after_redirect_auth_denial_or_ambiguous_dispatch(self):
        for outcome in (_Response(307, headers={"Location": "https://elsewhere.example"}),
                        _Response(403), _Response(404), _Response(503),
                        bridge.aiohttp.ClientConnectionError("synthetic"), TimeoutError()):
            with self.subTest(outcome=type(outcome).__name__):
                self.http.calls.clear()
                self.http.response = outcome
                self.assertIsNone(await self.adapter.watch_publication(
                    _proof("publication_dispatch", {}), "publication_dispatch", "{}", self.guard))
                self.assertEqual(len(self.http.calls), 1)

    async def test_invalid_or_unbounded_responses_do_not_cross_boundary(self):
        for response in (
            _Response(raw=b"[]"),
            _Response(raw=b'{"a":1,"a":2}'),
            _Response(raw=b'{"a":NaN}'),
            _Response(raw=b'{"a":0.1}'),
            _Response(raw=b'{"a":"' + b"x" * 32_768 + b'"}'),
            _Response(length=32_769),
            _Response(headers={"Content-Type": "text/html"}),
            _Response(headers=[("Content-Type","application/json"),("Content-Type","text/html")]),
            _Response(headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}),
        ):
            with self.subTest(response=response):
                self.http.response = response
                self.assertIsNone(await self.enroll())
        self.http.response = _Response(202, headers={"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(await self.enroll(), {"version": 1})

    async def test_guard_after_response_and_deadline_no_post_after_revocation(self):
        def revoke(_url, _kwargs):
            self.revoked = True
            return _Response()

        self.http.response = revoke
        with self.assertRaises(PermissionError):
            await self.enroll()
        self.assertEqual(len(self.http.calls), 1)
        with self.assertRaises(PermissionError):
            await self.enroll()
        self.assertEqual(len(self.http.calls), 1)
        self.revoked = False

        def delayed(_url, _kwargs):
            self.now += 8_000
            return _Response()

        self.http.response = delayed
        self.assertIsNone(await self.enroll())
        self.assertEqual(len(self.http.calls), 2)

    async def test_actual_timeout_exit_releases_awaiter_and_does_not_retry(self):
        class Waits(_Response):
            async def iter_chunked(self, size):
                await asyncio.sleep(10)
                yield b"null"

        self.http.response = Waits()
        proof = _proof("native_challenge", None, submit_before_ms=_NOW + 20)
        self.assertIsNone(await asyncio.wait_for(self.enroll(proof=proof), 1))
        self.assertEqual(len(self.http.calls), 1)


class _SignedBridge(bridge.HTTPSBoundWatchRPC):
    """Real fixture signature / pair checks with synthetic HTTP, no provider."""

    def __init__(self, source):
        super().__init__(project_bridge_endpoint=_ENDPOINT)
        self.source = source

    def capture(self, pair, scope):
        return self.source.capture(pair, scope)

    def current(self, machine):
        return self.source.current(machine)

    async def sign_machine(self, machine, transcript, guard):
        return await self.source.sign_machine(machine, transcript, guard)

    def owner(self, snapshot):
        return self.source.owner(snapshot)


class SignedBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_rejects_signed_other_owner_target_wrong_nonce_and_stale(self):
        fixture = stock.StockRelayRuntimeTests(methodName="test_stock_signed_scope_first_key_and_replay_containment")
        await fixture.asyncSetUp()
        try:
            rpc = fixture.rpc = stock.SignedRPC(fixture)
            binding = _SignedBridge(rpc)
            relay = SnapshotVerifiedWatchRelay(fixture.hass, binding, stock._spki(rpc.owner_key))
            pair = type("Pair", (), {"hass": fixture.hass})()
            overrides = {}

            class SignedHTTP(_HTTP):
                def post(self, url, **kwargs):
                    self.calls.append((url, kwargs))
                    outbound = json.loads(kwargs["data"])

                    class Reads:
                        async def __aenter__(self):
                            rpc.overrides = overrides
                            seal = await rpc.watch_owner_snapshot(outbound["proof"], outbound["wire"], lambda: None)
                            return _Response(raw=canonical(seal))

                        async def __aexit__(self, *exc):
                            return False

                    return Reads()

            http = SignedHTTP(None)
            with patch.object(bridge.aiohttp, "ClientSession", side_effect=http.factory):
                await relay.refresh(fixture.hass, pair, fixture.scope, lambda: None)
                self.assertIsNotNone(relay.resolve(fixture.hass, fixture.scope))
                for wrong in (
                    {"pair_generation": "foreign-generation"},
                    {"client_nonce": _NONCE},
                    {"expires_at_ms": bridge._now_ms() - 1},
                ):
                    overrides.clear()
                    overrides.update(wrong)
                    await relay.refresh(fixture.hass, pair, fixture.scope, lambda: None)
                    self.assertIsNone(relay.resolve(fixture.hass, fixture.scope))
            self.assertEqual(len(http.calls), 4)
            self.assertEqual(rpc.proofs, ["owner_snapshot"] * 4)
        finally:
            await fixture.asyncTearDown()
