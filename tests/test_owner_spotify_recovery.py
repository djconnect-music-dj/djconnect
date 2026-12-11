"""Local fixture for owner identity and first-party Spotify account proof."""
from dataclasses import replace
import importlib
import json
from types import SimpleNamespace
from unittest.mock import patch
import sys
import unittest
from urllib.parse import parse_qs, urlsplit

from tests.test_spotify_backend import install_backend_stubs
from tests.test_config_flow_helpers import install_homeassistant_stubs

class OwnerPrepareTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        install_homeassistant_stubs()
        install_backend_stubs()
        self.repair = importlib.import_module("custom_components.djconnect.owner_spotify_recovery")
        self.spotify = importlib.import_module("custom_components.djconnect.spotify_oauth")
        self.binding = self.repair.Binding(
            "synthetic-install", "existing-default-id", "existing-local-account", "a"*32,
            "revision", frozenset({"user-read-private"}), "spotify_direct",
        )
        self.owner = SimpleNamespace(user=SimpleNamespace(
            id="owner", is_owner=True, is_admin=True, is_active=True
        ))
        self.grant = self.repair.Grant("syntheticSpotifyAccount", "Owner's Spotify", self.binding.scopes, "fresh-secret")
        self.calls = []
        self.time = 0
        self.controller = self.repair.OwnerSpotifyRecovery(
            lambda p: self.binding, self.exchange, external_origin="https://ha.example", now=lambda: self.time
        )

    async def exchange(self, binding, code, verifier, redirect):
        self.calls.append((binding, code, verifier, redirect))
        return self.grant

    async def begin(self):
        result = await self.controller.begin(self.owner, self.binding.profile, consent=True)
        query = parse_qs(urlsplit(result["authorize_url"]).query)
        self.assertEqual(query["show_dialog"], ["true"])
        return result["receipt"], query["state"][0], query["code_challenge"][0]

    async def test_first_party_fresh_account_explicit_user_confirmation(self):
        receipt, state, challenge = await self.begin()
        await self.controller.receive_oauth(state=state, code="first-party-code")
        self.assertEqual(challenge, self.spotify.create_code_challenge(self.calls[0][2]))
        data = await self.controller.inspect(self.owner, receipt)
        self.assertEqual(data["spotify_account"], "syntheticSpotifyAccount")
        self.assertFalse(data["previous_account_independently_verified"])
        self.assertNotIn("fresh-secret", repr(data))
        other = SimpleNamespace(user=self.owner.user)
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "session_receipt"):
            await self.controller.inspect(other, receipt)
        for account, approve in [("differentAccount", True), ("syntheticSpotifyAccount", False)]:
            with self.assertRaisesRegex(self.repair.RecoveryDenied, "account_confirmation"):
                await self.controller.take_confirmed(self.owner, receipt,
                    confirmed_spotify_account=account, approve=approve)
        confirmation = dict(confirmed_spotify_account="syntheticSpotifyAccount", approve=True)
        original, grant = await self.controller.take_confirmed(self.owner, receipt, **confirmation)
        self.assertEqual((original.profile, original.account), ("existing-default-id","existing-local-account"))
        self.assertEqual(grant.refresh_token, "fresh-secret")
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "session_receipt"):
            await self.controller.take_confirmed(self.owner, receipt, **confirmation)
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "callback_refused"):
            await self.controller.receive_oauth(state=state, code="first-party-code")

    async def test_ha_owner_boundary_expiry_and_conflict(self):
        fake_owner = SimpleNamespace(user=SimpleNamespace(id="owner", is_active=True, is_admin=True, is_owner=False))
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "ha_owner_required"):
            await self.controller.begin(fake_owner, self.binding.profile, consent=True)
        self.binding = replace(self.binding, matching_owners=1)
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "owner_or_conflict"):
            await self.begin()
        self.binding = replace(self.binding, matching_owners=0)
        receipt, state, _ = await self.begin()
        self.time = 181
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "callback_refused"):
            await self.controller.receive_oauth(state=state, code="first-party-code")
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "session_receipt"):
            await self.controller.inspect(self.owner, receipt)
        self.assertEqual(self.calls, [])

    async def test_known_subject_mismatch_is_not_applicable_for_owner_override(self):
        self.binding = replace(self.binding, existing_spotify_account="knownOtherAccount")
        receipt, state, _ = await self.begin()
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "account_mismatch"):
            await self.controller.receive_oauth(state=state, code="first-party-code")
        self.assertEqual((await self.controller.inspect(self.owner, receipt))["status"],
                         "spotify_authorization_pending_or_denied")

    async def test_binding_drift_revokes_preparation(self):
        receipt, state, _ = await self.begin()
        await self.controller.receive_oauth(state=state, code="first-party-code")
        self.binding = replace(self.binding, revision="new-revision")
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "binding_changed"):
            await self.controller.inspect(self.owner, receipt)

    async def test_websocket_uses_native_connection_and_registers_no_writes(self):
        captured = []
        fake = SimpleNamespace(websocket_command=lambda schema: lambda handler: handler,
                               async_response=lambda handler: handler,
                               async_register_command=lambda hass, handler: captured.append(handler))
        components = sys.modules["homeassistant.components"]
        vol = sys.modules["voluptuous"]
        with (patch.object(components, "websocket_api", fake, create=True),
              patch.object(vol, "All", lambda *v: v, create=True),
              patch.object(vol, "Length", lambda **v: v, create=True),
              patch.object(vol, "Match", lambda v: v, create=True)):
            self.repair.register_owner_preparation_websocket(object(), self.controller)
        self.assertEqual([handler.__name__ for handler in captured], ["start", "inspect"])
        events = []
        other = SimpleNamespace(user=SimpleNamespace(id="owner", is_admin=True, is_active=True, is_owner=False),
                                send_error=lambda *args: events.append(args))
        # A forged payload owner field is ignored even when bypassing the HA schema in a stub.
        await captured[0](None, other, {"id": 5, "profile":self.binding.profile,
                                       "consent":True, "is_owner":True})
        self.assertEqual(events, [(5, "repair_denied", "ha_owner_required")])
        self.assertEqual(self.calls, [])

    async def test_shared_callback_preserves_existing_path_and_refuses_other_origins(self):
        receipt, state, _ = await self.begin()
        path = urlsplit(self.controller.redirect).path
        req = SimpleNamespace(query=Query({"state":[state],"code":["code"]}),
                              method="GET", secure=True, host="ha.example", path=path)
        ignored = SimpleNamespace(query=Query({"state":["previous-flow-state"],"code":["code"]}))
        # Keep unit coverage independent of other tests' aiohttp stubs.
        def response_type(**kwargs):
            return SimpleNamespace(**{"status": 200, **kwargs})
        with patch.dict(sys.modules, {"aiohttp": SimpleNamespace(
            web=SimpleNamespace(Response=response_type)
        )}):
            self.assertIsNone(await self.repair.try_owner_spotify_callback(self.controller, ignored))
            req.host = "ha.other"
            denied = await self.repair.try_owner_spotify_callback(self.controller, req)
            self.assertEqual(denied.status, 400)
            self.assertEqual(denied.headers["Cache-Control"], "no-store")
            self.assertEqual(self.calls, [])
            req.host = "ha.example"
            response = await self.repair.try_owner_spotify_callback(self.controller, req)
            self.assertEqual(response.status, 200)
            self.assertNotIn(self.grant.spotify_account, response.text)
            self.assertNotIn("first-party-code", response.text)
            self.assertEqual((await self.controller.inspect(self.owner, receipt))["status"], "confirmation_required")

    async def test_provider_uses_account_id_not_legacy_or_client_and_no_redirects(self):
        session = FakeHttp({"token_type":"Bearer","scope":"user-read-private",
                            "access_token":"synthetic-access","refresh_token":"synthetic-refresh"},
                           {"account_id":"immutableAccount", "id":"legacyUser", "display_name":"Example"})
        grant = await self.repair.SpotifyFreshAccount(session)(self.binding, "code", "verifier", "https://ha.example/callback")
        self.assertEqual(grant.spotify_account, "immutableAccount")
        self.assertNotIn("synthetic-refresh", repr(grant))
        self.assertEqual(session.calls[0][1], "https://accounts.spotify.com/api/token")
        self.assertEqual(session.calls[1][1], "https://api.spotify.com/v1/me")
        self.assertFalse(any(row[2]["allow_redirects"] for row in session.calls))
        del session.me["account_id"]
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "fresh_spotify_identity_required"):
            await self.repair.SpotifyFreshAccount(session)(self.binding, "code", "verifier", "https://ha.example/callback")
        session.me_status = 302
        with self.assertRaisesRegex(self.repair.RecoveryDenied, "spotify_provider_rejected"):
            await self.repair.SpotifyFreshAccount(session)(self.binding, "code", "verifier", "https://ha.example/callback")


class Response:
    def __init__(self, body, status):
        self.body, self.status, self.content = body, status, self
    async def iter_chunked(self, _):
        yield json.dumps(self.body).encode()
    async def __aenter__(self):
        return self
    async def __aexit__(self, *_):
        return False

class FakeHttp:
    def __init__(self, token, me):
        self.token, self.me, self.calls, self.me_status = token, me, [], 200
    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return Response(self.token, 200)
    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return Response(self.me, self.me_status)

class Query(dict):
    def getall(self, key, default):
        return self.get(key, default)
    def __getitem__(self, key):
        return super().__getitem__(key)[0]
