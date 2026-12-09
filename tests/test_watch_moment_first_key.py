"""E2E view entry fixture: exact paired Watch and no real private API or provider."""
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
import unittest

from multidict import CIMultiDict

from tests import test_native_pair_enrollment as enrollment
from tests import test_watch_moment_owner as watch_fixture

from custom_components.djconnect.domain.storage import STORE_KEY
from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.watch_moment_first_key import (
    BASE, ROLE, WatchMomentNativeAdmission, WatchMomentNativeAuthority, watch_moment_first_key_views,
)
from custom_components.djconnect.watch_moment_owner import WATCH_MOMENT_OWNER, _now_ms

_APPLE_KEY = base64.b64encode(b"a" * 32).decode()
_APPLE_KEY_HASH = hashlib.sha256(_APPLE_KEY.encode()).hexdigest()
_OPERATION = "synthetic-watch-operation"
_NONCE = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
_TRANSCRIPT = "e" * 64


class PrivateFixture(WatchMomentNativeAuthority):
    """Only replaces the independently provisioned private API owner."""

    def __init__(self, admission):
        self.admission = admission
        self.calls = []
        self.pending = False
        self.receipt = None
        self.interrupt = None
        self.overrides = {}
        self.lose_reply = False

    def current_admission(self, scope):
        return self.admission

    async def challenge(self, admission, guard):
        guard()
        self.calls.append(("challenge", admission))
        self.pending = True
        if self.interrupt:
            await self.interrupt()
        guard()
        return {**admission.challenge_fields(), "operation_id": _OPERATION,
                "challenge_nonce": _NONCE, "expires_at_ms": _now_ms() + 5000, **self.overrides}

    async def register(self, admission, proof, guard):
        guard()
        self.calls.append(("register", admission, proof))
        if not self.pending or proof["operation_id"] != _OPERATION:
            return None
        self.pending = False
        self.receipt = {"version": 1, "scope": ROLE, "state": "retained", "operation_id": _OPERATION,
                        "consent_generation": admission.consent_generation, "first_key_transcript_sha256": _TRANSCRIPT,
                        "apple_key_sha256": _APPLE_KEY_HASH, "expires_at_ms": _now_ms() + 30000}
        if self.interrupt:
            await self.interrupt()
        guard()
        if self.lose_reply:
            raise OSError("fixture: uncertain upstream response")
        return {**self.receipt, **self.overrides}

    async def status(self, admission, query, guard):
        guard()
        self.calls.append(("status", admission, query))
        if self.interrupt:
            await self.interrupt()
        guard()
        return None if self.receipt is None else {**self.receipt, **self.overrides}


class WatchMomentFirstKeyTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = watch_fixture.WatchMomentOwnerTests.asyncTearDown
    save_credential = watch_fixture.WatchMomentOwnerTests.save_credential
    save_install = watch_fixture.WatchMomentOwnerTests.save_install
    select = watch_fixture.WatchMomentOwnerTests.select
    upstream = watch_fixture.WatchMomentOwnerTests.upstream
    issue_token = watch_fixture.WatchMomentOwnerTests.issue_token
    issue_proof = watch_fixture.WatchMomentOwnerTests.issue_proof
    publish = watch_fixture.WatchMomentOwnerTests.publish
    settle = watch_fixture.WatchMomentOwnerTests.settle
    widget_consent = watch_fixture.WatchMomentOwnerTests.widget_consent
    _bind = watch_fixture.WatchMomentOwnerTests._bind
    _pair = watch_fixture.WatchMomentOwnerTests._pair
    _get = watch_fixture.WatchMomentOwnerTests._get
    _database_snapshot = watch_fixture.WatchMomentOwnerTests._database_snapshot
    event = watch_fixture.WatchMomentOwnerTests.event
    _intent = watch_fixture.WatchMomentOwnerTests._intent

    async def asyncSetUp(self):
        await watch_fixture.WatchMomentOwnerTests.asyncSetUp(self)
        self.authority.evidence = None  # The first key must not require its own retained receipt.
        self.admission = WatchMomentNativeAdmission(
            self.scope, self.evidence.receiver, "1" * 64, "2" * 64, "3" * 64, "42001", "development",
            1, self.evidence.preference_operation, self.evidence.preference_body_sha256, _now_ms() + 60000,
        )
        self.private = PrivateFixture(self.admission)
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.views = {view.action: view for view in watch_moment_first_key_views(
            self.hass, owner=self.owner, authority=self.private,
        )}

    def challenge_fields(self):
        return {"version": 1, **self.admission.client_challenge_fields()}

    def proof(self):
        return {"version": 1, "operation_id": _OPERATION, "key_id_b64": _APPLE_KEY, "attestation_b64": "AA=="}

    def register_fields(self):
        return {"version": 1, "scope": ROLE, "operation_id": _OPERATION, "apple_proof": self.proof(),
                "consent_generation": self.admission.consent_generation}

    def status_fields(self):
        return {"version": 1, "scope": ROLE, "operation_id": _OPERATION,
                "consent_generation": self.admission.consent_generation, "first_key_transcript_sha256": _TRANSCRIPT,
                "apple_key_sha256": _APPLE_KEY_HASH}

    async def post(self, action, fields, *, headers=None, raw=None, suffix=""):
        view = self.views[action]
        body = json.dumps(fields).encode() if raw is None else raw
        headers = CIMultiDict(self.watch_headers if headers is None else headers)
        if "Content-Type" not in headers:
            headers.add("Content-Type", "application/json")
        response = await view.post(SimpleNamespace(
            raw_path=view.url + suffix, headers=headers, content_length=len(body), content=enrollment.Body(body),
        ))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertLess(len(response.body), 4096)
        answer = json.loads(response.body)
        self.assertNotIn("SYNTHETIC-watch-bearer", response.body.decode())
        return response.status, answer

    async def test_unmounted_by_default_and_closed_without_exact_owner(self):
        self.assertEqual(watch_moment_first_key_views(self.hass), ())
        self.assertEqual(watch_moment_first_key_views(self.hass, owner=self.owner, authority=object()), ())
        self.assertFalse(any(view.url.startswith(BASE) for view in native_pair_enrollment_views(self.hass)))
        self.assertEqual({view.url for view in self.views.values()}, {BASE + x for x in ("challenge", "register", "status")})
        self.domain.pop(WATCH_MOMENT_OWNER)
        self.assertEqual(watch_moment_first_key_views(self.hass, owner=self.owner, authority=self.private), ())
        self.assertEqual((await self.post("challenge", self.challenge_fields()))[0], 403)
        self.assertEqual(self.private.calls, [])

    async def test_actual_authenticated_surface_and_exact_opaque_forwarding(self):
        before = await self._database_snapshot()
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"], "unknown")
        code, original = await self.post("challenge", self.challenge_fields())
        self.assertEqual(code, 200)
        self.assertEqual(len(original), 19)
        self.assertEqual({key: original[key] for key in self.admission.challenge_fields()}, self.admission.challenge_fields())
        self.assertEqual(original["operation_id"], _OPERATION)
        code, receipt = await self.post("register", self.register_fields())
        self.assertEqual(code, 200)
        self.assertEqual(len(receipt), 8)
        self.assertEqual(receipt["apple_key_sha256"], _APPLE_KEY_HASH)
        self.assertEqual(receipt["first_key_transcript_sha256"], _TRANSCRIPT)
        code, status = await self.post("status", self.status_fields())
        self.assertEqual((code, status), (200, receipt))
        self.assertEqual(self.private.calls, [
            ("challenge", self.admission), ("register", self.admission, self.proof()),
            ("status", self.admission, self.status_fields()),
        ])
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"], "unknown",
                         "forwarding an ACK is not itself a Core readiness mutation")
        self.assertEqual(await self._database_snapshot(), before)
        self.assertFalse(self.calls)  # Existing Widget and mobile clients not invoked.

    async def test_rejects_wrong_client_duplicate_cross_family_and_raw_status_proof(self):
        for headers in (self.headers, {**self.watch_headers, "Authorization": "Bearer unrelated"},
                        {**self.watch_headers, "X-DJConnect-Client-Type": "ios"},
                        {**self.watch_headers, "Authorization": self.headers["Authorization"]}):
            self.assertEqual((await self.post("challenge", self.challenge_fields(), headers=headers))[0], 401)
        duplicate = CIMultiDict(self.watch_headers)
        duplicate.add("Authorization", self.watch_headers["Authorization"])
        self.assertIn((await self.post("challenge", self.challenge_fields(), headers=duplicate))[0], (400, 401))
        for key, value in (("Cookie", "test"), ("Origin", "https://not-native.invalid"), ("Content-Encoding","gzip")):
            self.assertEqual((await self.post("challenge", self.challenge_fields(), headers={**self.watch_headers,key:value}))[0],400)
        self.assertEqual((await self.post("challenge", self.challenge_fields(), suffix="?other=1"))[0], 400)
        self.assertEqual((await self.post("challenge", self.challenge_fields(), raw=b"{}" + b" " * 1200))[0], 413)
        for action, fields in (
            ("challenge", {**self.challenge_fields(), "scope": "widgetkit"}),
            ("challenge", {**self.challenge_fields(), "apns_environment": "production"}),
            ("challenge", {**self.challenge_fields(), "registration_id": "phone-id"}),
            ("register", {**self.register_fields(), "apple_proof": {**self.proof(), "version": True}}),
            ("register", {**self.register_fields(), "apple_proof": {**self.proof(), "key_id_b64": _APPLE_KEY.rstrip("=")}}),
            ("register", {**self.register_fields(), "apple_proof": {**self.proof(), "operation_id": "other-op"}}),
            ("register", {**self.register_fields(), "operation_id": "x/y"}),
            ("status", {**self.status_fields(), "apple_proof": self.proof()}),
            ("status", {**self.status_fields(), "first_key_transcript_sha256": "z" * 64}),
        ):
            with self.subTest(action=action, fields=fields):
                self.assertIn((await self.post(action, fields))[0], (400, 403))
        raw=json.dumps(self.register_fields()).encode().replace(b'"version": 1}', b'"version": 1}',1)
        raw=raw.replace(b'"key_id_b64":', b'"key_id_b64":null,"key_id_b64":', 1)
        self.assertEqual((await self.post("register", self.register_fields(),raw=raw))[0],400)
        self.assertEqual(len(self.private.calls),0)

    async def test_scope_and_consent_cannot_be_substituted(self):
        enrollment = self.authority.preference
        self.authority.preference = replace(enrollment, revision=0)
        self.assertEqual((await self.post("challenge", self.challenge_fields()))[0], 403)
        self.authority.preference = replace(enrollment, sealed=True)
        self.assertEqual((await self.post("challenge", self.challenge_fields()))[0], 403)
        self.authority.preference = enrollment
        for ignored in (
            replace(self.admission, scope=replace(self.scope, pair_generation="wrong")),
            replace(self.admission, scope=replace(self.scope, registration="wrong")),
            replace(self.admission, scope=replace(self.scope, profile_binding="4" * 32)),
            replace(self.admission, receiver=replace(self.admission.receiver, incarnation="new")),
            replace(self.admission, preference_revision=0),
            replace(self.admission, app_attest_environment="production"),
            replace(self.admission, expires_at_ms=_now_ms() - 1),
        ):
            self.private.admission = ignored
            self.assertEqual((await self.post("challenge", self.challenge_fields()))[0], 403)
        self.assertEqual(len(self.private.calls),0)

    async def test_upstream_wrong_commitment_has_no_positive_result(self):
        for mismatch in ({"version": True}, {"operation_id":"x/y"}, {"device_id":"djconnect-ios-ABCDEF123458"},
                         {"apns_environment":"production"}, {"challenge_nonce":"A"*42+"B"},
                         {"expires_at_ms":_now_ms()-1}, {"token":"unrequested"}, {"ha_user_hash":"c"*64}):
            self.private.overrides = mismatch
            self.assertEqual((await self.post("challenge", self.challenge_fields()))[0],403)
        self.private.overrides = {}
        self.assertEqual((await self.post("challenge", self.challenge_fields()))[0],200)
        self.private.overrides = {"apple_key_sha256":"0"*64}
        self.assertEqual((await self.post("register", self.register_fields()))[0],403)
        for mismatch in ({"first_key_transcript_sha256":"0"*64}, {"state":"visible"}, {"scope":"watch_widget"},
                         {"consent_generation":"0"*64}, {"operation_id":"other"}, {"unexpected":"bad"}):
            self.private.overrides = mismatch
            self.assertEqual((await self.post("status", self.status_fields()))[0],403)

    async def test_lost_register_response_goes_only_to_status_after_view_rebuild(self):
        self.assertEqual((await self.post("challenge", self.challenge_fields()))[0],200)
        self.private.lose_reply=True
        code, body = await self.post("register", self.register_fields())
        self.assertEqual((code, body), (503, {"error":"watch_moment_first_key_unavailable"}))
        self.assertEqual(len([x for x in self.private.calls if x[0]=="register"]),1)
        self.views = {x.action:x for x in watch_moment_first_key_views(self.hass,owner=self.owner,authority=self.private)}
        code, body = await self.post("status", self.status_fields())
        self.assertEqual(code,200)
        self.assertEqual(body["state"], "retained")
        self.assertEqual([x[0] for x in self.private.calls], ["challenge","register","status"])

    async def test_unflushed_off_denies_new_challenge_and_discards_inflight_result(self):
        started, exit_call = asyncio.Event(), asyncio.Event()

        async def hold():
            started.set()
            await exit_call.wait()

        self.private.interrupt = hold
        in_flight = asyncio.create_task(self.post("challenge",self.challenge_fields()))
        await asyncio.wait_for(started.wait(),2)
        pair = self._pair()
        try:
            intent = self.owner.begin_preference(pair, self._intent(False))
            self.assertEqual((await self.post("challenge",self.challenge_fields()))[0],403)
            exit_call.set()
            self.assertEqual((await in_flight)[0],403)
            self.assertEqual(await intent, "confirmed")
        finally:
            pair.retire()
        self.assertEqual([x[0] for x in self.private.calls],["challenge"])

    async def test_profile_repair_and_token_rotation_fence_old_admission(self):
        self.assertEqual((await self.post("challenge", self.challenge_fields()))[0],200)
        self.assertEqual((await self.post("register", self.register_fields()))[0],200)
        self.watch_runtime.push_status[self.scope.device+"|watchos"] = {
            "push_registered": True, "push_environment": "development", "registration_id": "synthetic-rotated",
        }
        self.assertEqual((await self.post("status",self.status_fields()))[0],403)
        store = self.domain[STORE_KEY]
        store.household.devices[self.scope.device].binding_generation="a"*32
        store.authority_revision+=1
        self.assertEqual((await self.post("challenge",self.challenge_fields()))[0],403)
        self.assertEqual([x[0] for x in self.private.calls],["challenge","register"])
