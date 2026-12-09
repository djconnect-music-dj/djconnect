"""Actual paired Watch scope view and real ES256; no issuer provisioning or devices."""

import asyncio
import base64
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
import unittest

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from multidict import CIMultiDict

from tests import test_native_pair_enrollment as enrollment
from tests import test_watch_moment_first_key as first_fixture

from custom_components.djconnect.domain.storage import STORE_KEY
from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.watch_moment_first_key import ROLE, watch_moment_first_key_views
from custom_components.djconnect.watch_moment_owner import _now_ms
from custom_components.djconnect.watch_moment_pre_key_scope import (
    WatchMomentPreKeyPin,
    WatchMomentPreKeySource,
    watch_moment_pre_key_scope_views,
    watch_pre_key_scope_statement,
    watch_pre_key_scope_transcript,
)
from custom_components.djconnect.watch_moment_preference_http import watch_moment_preference_views

_NONCE = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
_REQUEST = {"version":1,"scope":ROLE,"nonce":_NONCE,
            "expected_consent_revision":1,"expected_consent_operation":"ON-original"}


class ScopeFixture(WatchMomentPreKeySource):
    def __init__(self, protected_key):
        self.key = protected_key
        self.sign_with = protected_key
        self.pinned = None
        self.current = True
        self.overrides = {}
        self.read_count = 0
        self.hold_read = None
        self.hold_signed_reply = None
        self.mode = "valid"

    def issuer_is_current(self, pin, admission):
        return self.current and pin is self.pinned

    async def read_scope_seal(self, admission, nonce, guard):
        guard()
        self.read_count += 1
        if self.hold_read:
            await self.hold_read()
        guard()
        if self.mode == "missing":
            return None
        at = _now_ms()
        payload = {**watch_pre_key_scope_statement(admission, self.pinned.generation, nonce, at, at+10_000),
                   **self.overrides}
        raw = self.sign_with.sign(watch_pre_key_scope_transcript(payload), ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(raw)
        signature = base64.urlsafe_b64encode(r.to_bytes(32,"big")+s.to_bytes(32,"big")).decode().rstrip("=")
        if self.mode == "signed_other":
            payload["registration_id"] = "post-signature-substitution"
        if self.mode == "alternate_encoding":
            signature += "=="
        if self.hold_signed_reply:
            await self.hold_signed_reply()
        return {"payload":payload,"signature_b64url":signature}


class WatchMomentPreKeyScopeTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = first_fixture.WatchMomentFirstKeyTests.asyncTearDown
    save_credential = first_fixture.WatchMomentFirstKeyTests.save_credential
    save_install = first_fixture.WatchMomentFirstKeyTests.save_install
    select = first_fixture.WatchMomentFirstKeyTests.select
    upstream = first_fixture.WatchMomentFirstKeyTests.upstream
    issue_token = first_fixture.WatchMomentFirstKeyTests.issue_token
    issue_proof = first_fixture.WatchMomentFirstKeyTests.issue_proof
    publish = first_fixture.WatchMomentFirstKeyTests.publish
    settle = first_fixture.WatchMomentFirstKeyTests.settle
    widget_consent = first_fixture.WatchMomentFirstKeyTests.widget_consent
    _bind = first_fixture.WatchMomentFirstKeyTests._bind
    _pair = first_fixture.WatchMomentFirstKeyTests._pair
    _get = first_fixture.WatchMomentFirstKeyTests._get
    _database_snapshot = first_fixture.WatchMomentFirstKeyTests._database_snapshot
    event = first_fixture.WatchMomentFirstKeyTests.event
    _intent = first_fixture.WatchMomentFirstKeyTests._intent

    async def asyncSetUp(self):
        await first_fixture.WatchMomentFirstKeyTests.asyncSetUp(self)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.issuer = ScopeFixture(self.key)
        spki = self.key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.pin = WatchMomentPreKeyPin(self.scope.installation,"protected-epoch-a",spki,hashlib.sha256(spki).hexdigest(),
                                        _now_ms()+30_000)
        self.issuer.pinned = self.pin
        self.view, = self.make_views()

    def make_views(self, **replace_options):
        return watch_moment_pre_key_scope_views(self.hass, **{
            "owner":self.owner,"authority":self.private,"source":self.issuer,"pin":self.pin,**replace_options,
        })

    async def post(self, payload=None, *, headers=None, raw=None, suffix=""):
        request_headers = CIMultiDict(self.watch_headers if headers is None else headers)
        request_headers.add("Content-Type","application/json")
        body = json.dumps(_REQUEST if payload is None else payload).encode() if raw is None else raw
        response = await self.view.post(SimpleNamespace(
            raw_path=self.view.url+suffix,headers=request_headers,content_length=len(body),content=enrollment.Body(body),
        ))
        self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertEqual(response.headers["Referrer-Policy"],"no-referrer")
        self.assertNotIn("SYNTHETIC-watch-bearer",response.body.decode())
        return response.status,json.loads(response.body)

    async def test_unmounted_even_when_separate_preference_and_first_key_factories_exist(self):
        self.assertEqual(watch_moment_pre_key_scope_views(self.hass),())
        self.assertEqual(self.make_views(source=None),())
        self.assertEqual(self.make_views(pin=replace(self.pin,public_key_sha256="9"*64)),())
        self.assertFalse(any(view.url==self.view.url for view in native_pair_enrollment_views(self.hass)))
        self.assertFalse(any(view.url==self.view.url for view in watch_moment_first_key_views(
            self.hass,owner=self.owner,authority=self.private)))
        self.assertFalse(any(view.url==self.view.url for view in watch_moment_preference_views(self.hass,owner=self.owner)))

    async def test_exact_native_scope_reads_no_challenge_proof_registration_or_choice(self):
        before = await self._database_snapshot()
        before_status = self.watch_runtime.push_status.copy()
        code, result = await self.post()
        self.assertEqual(code,200,result)
        self.assertEqual(set(result), {
            "version","scope","state","nonce","expires_at_ms","installation","receiver","incarnation","epoch",
            "key_fingerprint","ha_user_hash","device_id","registration_id","apns_token_sha256","apns_environment",
            "protected_release_receipt_sha256","watch_build","app_attest_environment","consent_generation",
        })
        self.assertEqual((result["version"],result["scope"],result["state"],result["nonce"]),(1,ROLE,"pre_key_scope",_NONCE))
        self.assertEqual(result["device_id"], self.scope.device)
        self.assertEqual(result["registration_id"], self.scope.registration)
        self.assertEqual(result["consent_generation"],self.admission.consent_generation)
        self.assertEqual(result["protected_release_receipt_sha256"],self.admission.protected_release_sha256)
        self.assertEqual(await self._database_snapshot(),before)
        self.assertEqual(self.watch_runtime.push_status,before_status)
        self.assertEqual(self.private.calls,[])
        self.assertFalse(self.authority.preference_commands)
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"],"unknown")

    async def test_phone_bearer_extra_fields_and_noncanonical_nonce_denied_before_issuer(self):
        self.assertEqual((await self.post(headers=self.headers))[0],401)
        self.assertEqual((await self.post(headers={**self.watch_headers,"Authorization":"Bearer not-paired"}))[0],401)
        self.assertEqual((await self.post(headers={**self.watch_headers,"Cookie":"not-native"}))[0],400)
        self.assertEqual((await self.post(suffix="?from=widget"))[0],400)
        for payload in (
            {**_REQUEST,"version":True}, {**_REQUEST,"scope":"watch_widget"}, {**_REQUEST,"nonce":"A"*42+"B"},
            {**_REQUEST,"receiver":"lookup-hint"}, {**_REQUEST,"apple_proof":"not-allowed"},
            {**_REQUEST,"expected_consent_revision":True}, {**_REQUEST,"expected_consent_revision":0},
            {**_REQUEST,"expected_consent_revision":"1"}, {**_REQUEST,"expected_consent_revision":2**53},
            {**_REQUEST,"expected_consent_operation":None}, {**_REQUEST,"expected_consent_operation":""},
            {**_REQUEST,"expected_consent_operation":"foreign/private"}, {**_REQUEST,"expected_consent_operation":"x"*161},
            {key:value for key,value in _REQUEST.items() if not key.startswith("expected_")},
            {key:value for key,value in _REQUEST.items() if key!="expected_consent_operation"},
        ):
            self.assertEqual((await self.post(payload))[0],400)
        self.assertEqual((await self.post(raw=b'{"version":1,"scope":"watch_moment_alert","nonce":null,"nonce":"x"}'))[0],400)
        self.assertEqual(self.issuer.read_count,0)

    def _accept_new_choice(self, revision, operation):
        self.private.admission = replace(
            self.private.admission, preference_revision=revision, preference_operation=operation,
            preference_body_sha256="b"*64,
        )
        self.authority.preference = replace(self.authority.preference, revision=revision)

    async def test_same_token_requires_exact_positive_revision_and_operation_before_issuer(self):
        later_operation = "ON.next_2~confirmed"
        self._accept_new_choice(2, later_operation)
        for payload in (
            _REQUEST,  # an old real ON, not a malformed request
            {**_REQUEST,"expected_consent_revision":2},  # current revision, wrong operation
            {**_REQUEST,"expected_consent_operation":later_operation},  # operation alone is insufficient
            {**_REQUEST,"expected_consent_revision":3,"expected_consent_operation":later_operation},  # future
        ):
            with self.subTest(payload=payload):
                self.assertEqual(await self.post(payload), (403,{"error":"watch_moment_pre_key_scope_unavailable"}))
        self.assertEqual(self.issuer.read_count,0)
        code, result = await self.post({**_REQUEST,"expected_consent_revision":2,"expected_consent_operation":later_operation})
        self.assertEqual(code,200,result)
        self.assertEqual(result["registration_id"],self.scope.registration)
        self.assertEqual(result["consent_generation"],self.private.admission.consent_generation)
        self.assertNotIn("expected_consent_revision",result)
        self.assertNotIn("expected_consent_operation",result)
        self.assertNotIn(later_operation,json.dumps(result))

    async def test_fresh_valid_old_issuer_signature_is_withheld_after_consent_changes(self):
        started, resumed = asyncio.Event(), asyncio.Event()

        async def hold():
            started.set()
            await resumed.wait()

        self.issuer.hold_signed_reply=hold
        pending=asyncio.create_task(self.post())
        await asyncio.wait_for(started.wait(),2)  # genuine seal already generated for old ON
        self._accept_new_choice(2,"new-on")
        resumed.set()
        self.assertEqual(await pending,(403,{"error":"watch_moment_pre_key_scope_unavailable"}))
        self.assertEqual(self.issuer.read_count,1)
        self.assertEqual(self.private.calls,[])
        self.assertEqual((await self.post({**_REQUEST,"expected_consent_revision":2,"expected_consent_operation":"new-on"}))[0],200)

    async def test_genuine_role_bound_signature_and_release_reject_forged_and_expired_scope(self):
        other = ec.generate_private_key(ec.SECP256R1())
        self.issuer.sign_with=other
        self.assertEqual((await self.post())[0],403)
        self.issuer.sign_with=self.key
        for overrides in (
            {"audience":"widget-first-key"}, {"version":True}, {"scope":"watch_widget"},
            {"registration_id":"other-id"}, {"core_binding_sha256":"a"*64},
            {"apns_token_sha256":"a"*64}, {"watch_build":"42002"},
            {"protected_release_receipt_sha256":"b"*64}, {"issuer_generation":"rotated-issuer"},
            {"device_id":"djconnect-ios-ABCDEF123458"}, {"consent_generation":"e"*64},
            {"epoch":True}, {"nonce":"A"*43}, {"expires_at_ms":_now_ms()-1},
            {"expires_at_ms":_now_ms()+90_000}, {"issued_at_ms":_now_ms()-10_000},
        ):
            with self.subTest(overrides=overrides):
                self.issuer.overrides = overrides
                self.assertEqual((await self.post())[0],403)
        self.issuer.overrides={}
        for mode in ("missing","signed_other","alternate_encoding"):
            self.issuer.mode=mode
            self.assertEqual((await self.post())[0],403)
        self.issuer.mode="valid"
        self.assertEqual((await self.post())[0],200)

    async def test_revocation_while_reading_and_old_route_aba_enable_no_probe(self):
        started, resumed = asyncio.Event(), asyncio.Event()

        async def hold():
            started.set()
            await resumed.wait()

        self.issuer.hold_read=hold
        pending=asyncio.create_task(self.post())
        await asyncio.wait_for(started.wait(),2)
        self.issuer.current=False
        resumed.set()
        self.assertEqual((await pending)[0],403)
        self.assertEqual(self.private.calls,[])
        self.assertEqual((await self.post())[0],403)

    async def test_old_pair_profile_and_token_generations_cannot_get_scope(self):
        self.assertEqual((await self.post())[0],200)
        self.watch_runtime.push_status[self.scope.device+"|watchos"]={
            "push_registered":True,"push_environment":"development","registration_id":"new-token",
        }
        self.assertEqual((await self.post())[0],403)
        store = self.domain[STORE_KEY]
        store.household.devices[self.scope.device].binding_generation="f"*32
        store.authority_revision+=1
        self.assertEqual((await self.post())[0],403)
        self.assertEqual(self.issuer.read_count,1)
        self.assertEqual(self.private.calls,[])

    async def test_token_rotation_while_old_signed_scope_is_in_flight(self):
        started, resumed = asyncio.Event(), asyncio.Event()

        async def hold():
            started.set()
            await resumed.wait()

        self.issuer.hold_signed_reply=hold
        pending=asyncio.create_task(self.post())
        await asyncio.wait_for(started.wait(),2)
        self.watch_runtime.push_status[self.scope.device+"|watchos"]={
            "push_registered":True,"push_environment":"development","registration_id":"rotated-token",
        }
        resumed.set()
        self.assertEqual(await pending,(403,{"error":"watch_moment_pre_key_scope_unavailable"}))
        self.assertEqual(self.issuer.read_count,1)
        self.assertEqual(self.private.calls,[])

    async def test_explicit_pending_off_fences_even_before_any_signed_preference_call(self):
        started, resumed = asyncio.Event(), asyncio.Event()

        async def hold():
            started.set()
            await resumed.wait()

        self.issuer.hold_signed_reply=hold
        pending=asyncio.create_task(self.post())
        await asyncio.wait_for(started.wait(),2)
        pair=self._pair()
        try:
            submit=self.owner.begin_preference(pair,self._intent(False))
            self.assertEqual((await self.post())[0],403)
            resumed.set()
            self.assertEqual((await pending)[0],403)
            self.assertEqual(await submit,"confirmed")
        finally:
            pair.retire()
        self.assertEqual(self.private.calls,[])
