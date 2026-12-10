"""Authenticated stock Watch routes with real Core pair/SQLite and mock-only protected RPC."""
import base64
import json

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from tests import watch_moment_protected_assembly_cases as fixture
from custom_components.djconnect.direct_rich_wire import canonical, digest
from custom_components.djconnect.watch_moment_first_key import ROLE
from custom_components.djconnect.watch_moment_owner import _now_ms
from custom_components.djconnect.push_evidence import PushOutcome
from custom_components.djconnect.watch_moment_pre_key_scope import watch_pre_key_scope_statement, watch_pre_key_scope_transcript
from custom_components.djconnect.watch_moment_relay_runtime import (
    AUDIENCE, PROOF_DOMAIN, SNAPSHOT_DOMAIN, SNAPSHOT_REQUEST_DOMAIN, BoundWatchRPC, Machine, SnapshotVerifiedWatchRelay,
)
from custom_components.djconnect.watch_moment_runtime import PROTECTED_WATCH_RELAY, StockWatchMomentRuntime


def _spki(key):
    return key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def _signature(key, data):
    r, s = utils.decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _seal(key, payload, encoded):
    return {"payload":payload, "signature_b64url":base64.urlsafe_b64encode(_signature(key, encoded)).decode().rstrip("=")}


class SignedRPC(BoundWatchRPC):
    def __init__(self, test):
        self.test = test
        self.machine_key, self.owner_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
        self.machine = Machine(test.scope.installation, "fixture-credential", 2, test.admission.receiver.audience, _now_ms()+60_000)
        self.live = True
        self.overrides = {}
        self.calls = []
        self.proofs = []
        self.bound = None

    def capture(self, pair, scope):
        return self.machine if scope == self.test.scope and pair.hass is self.test.hass else None

    def current(self, machine):
        return self.live and machine == self.machine

    async def sign_machine(self, machine, transcript, guard):
        guard()
        assert machine is self.machine
        return _signature(self.machine_key, transcript)

    def verify(self, proof, action, wire, domain):
        version, encoded, signature = proof.split(".")
        assert version == "v1"
        claim_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        raw = base64.urlsafe_b64decode(signature + "==")
        claims = json.loads(claim_bytes)
        assert claims["installation"] == self.machine.installation and claims["credential_id"] == self.machine.credential_id
        assert claims["machine_generation"] == self.machine.generation and claims["action"] == action
        assert claims["issued_at_ms"] <= _now_ms() < claims["submit_before_ms"]
        assert claims["request_sha256"] == digest([domain, AUDIENCE, ROLE, action, json.loads(wire)])
        derived = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        self.machine_key.public_key().verify(derived, canonical([PROOF_DOMAIN,AUDIENCE,ROLE,claims]), ec.ECDSA(hashes.SHA256()))
        self.proofs.append(action)

    async def watch_owner_snapshot(self, proof, wire, guard):
        guard()
        self.verify(proof, "owner_snapshot", wire, SNAPSHOT_REQUEST_DOMAIN)
        scope, native, pin = self.test.scope, self.test.admission, self.test.pin
        original = json.loads(wire)
        at = _now_ms()
        payload = {"version":1,"installation":scope.installation,"credential_id":self.machine.credential_id,
            "machine_generation":self.machine.generation,"device_id":scope.device,"client_nonce":original["client_nonce"],
            "pair_binding":scope.pair_binding,"pair_generation":scope.pair_generation,"profile_binding":scope.profile_binding,
            "receiver":native.receiver.receiver,"incarnation":native.receiver.incarnation,"epoch":native.receiver.epoch,
            "key_fingerprint":native.receiver.key_fingerprint,"registration_id":scope.registration,"apns_environment":scope.apns_environment,
            "watch_build":native.watch_build,"apns_token_sha256":native.registration_token_sha256,
            "protected_release_receipt_sha256":native.protected_release_sha256,"ha_user_hash":native.owner_hash,
            "pre_key_issuer_sha256":pin.public_key_sha256,"pre_key_issuer_generation":pin.generation,
            "pre_key_issuer_spki_b64":base64.b64encode(pin.public_key_spki).decode(),
            "preference":{"enabled":1,"sealed":0,"revision":native.preference_revision,
             "body_sha256":native.preference_body_sha256,"operation":native.preference_operation},
            "first_key_sha256":None,"preference_accepted_at_ms":at-1,"issued_at_ms":at,"expires_at_ms":at+5000,
            **self.overrides}
        return _seal(self.owner_key,payload,canonical([SNAPSHOT_DOMAIN,payload]))

    async def watch_enrollment(self, proof, action, wire, guard):
        guard()
        self.verify(proof, action, wire, "DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1")
        self.calls.append(action)
        data = json.loads(wire)
        native = self.bound.native
        if action == "pre_key_scope":
            at = _now_ms()
            statement = watch_pre_key_scope_statement(native,self.bound.deployment.pre_key_pin.generation,
                                                data,at,min(at+3000,native.expires_at_ms))
            return _seal(self.test.key,statement,watch_pre_key_scope_transcript(statement))
        function = getattr(self.test.private, action.removeprefix("native_"))
        return await function(native, guard) if data is None else await function(native, data, guard)

    async def watch_publication(self, proof, action, wire, guard):
        guard()
        self.verify(proof, action, wire, "DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1")
        self.calls.append(action)
        function = getattr(self.test.upstream_owner, action.removeprefix("publication_"))
        return await function(json.loads(wire))

    def owner(self, snapshot):
        self.bound = snapshot
        return self.test.upstream_owner


class StockRelayRuntimeTests(fixture.WatchMomentProtectedAssemblyTests):
    def install_stock(self):
        self.hass.http = fixture._RouterHTTP()
        self.runtime = StockWatchMomentRuntime(self.hass)
        for view in self.runtime.views:
            self.hass.http.register_view(view)
        self.assertTrue(self.runtime.bind_after_mount())
        self.assertEqual(len(list(self.hass.http.app.router.routes())),6)  # preference GET + POST.
        self.views = {view.url.rsplit("/",1)[1]:view for view in self.runtime.views}
        self.rpc = SignedRPC(self)
        self.bridge = SnapshotVerifiedWatchRelay(self.hass,self.rpc,_spki(self.rpc.owner_key))

    async def test_stock_signed_scope_first_key_and_replay_containment(self):
        self.install_stock()
        self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0],403)
        self.assertFalse(self.rpc.proofs)
        self.domain[PROTECTED_WATCH_RELAY] = self.bridge
        self.assertEqual((await self.key_http("challenge", self.challenge_fields(), headers=self.headers))[0],401)
        self.assertFalse(self.rpc.proofs)
        self.assertEqual((await self.scope_request(self.admission.preference_operation))[0],200)
        self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0],200)
        self.assertEqual((await self.key_http("register", self.register_fields()))[0],200)
        self.assertEqual((await self.key_http("status", self.status_fields()))[0],200)
        self.assertEqual(self.rpc.calls, ["pre_key_scope","native_challenge","native_register","native_status"])
        self.assertEqual(sum(value=="owner_snapshot" for value in self.rpc.proofs),4)
        self.rpc.live = False
        self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0],503)
        self.assertEqual(len(self.rpc.calls),4)

    async def test_stock_signed_other_ha_other_generation_and_unknown_do_not_reach_actor(self):
        self.install_stock()
        self.domain[PROTECTED_WATCH_RELAY] = self.bridge
        for bad in ({"installation":"another-ha"}, {"machine_generation":3},
                    {"registration_id":"old-registration"}, {"pre_key_issuer_sha256":"f"*64},
                    {"client_nonce":"A"*43}, {"expires_at_ms":_now_ms()-1}):
            self.rpc.overrides = bad
            self.assertEqual((await self.key_http("challenge",self.challenge_fields()))[0],403,bad)
        self.assertFalse(self.rpc.calls)

    async def test_stock_publication_uses_named_role_once_after_retained_first_key(self):
        async def verified():
            return True
        self.install_stock()
        self.domain[PROTECTED_WATCH_RELAY] = self.bridge
        runtime, device = self.watch_runtime, self.scope.device
        self.rpc.overrides = {"preference_accepted_at_ms":self.original.created_at_ms-1}
        self.assertEqual(await self.runtime.owner.send_once(runtime, device, self.original, verified),
                         (PushOutcome.WITHHELD, None))
        self.assertFalse(self.rpc.calls)
        self.rpc.overrides["first_key_sha256"] = "e"*64
        self.assertEqual(await self.runtime.owner.send_once(runtime, device, self.original, verified),
                         (PushOutcome.PROVIDER_ACCEPTED, 200))
        self.assertEqual(await self.runtime.owner.send_once(runtime, device, self.original, verified),
                         (PushOutcome.WITHHELD, None))
        self.assertEqual(self.rpc.calls, ["publication_challenge", "publication_dispatch"])
        self.assertEqual(self.upstream_owner.provider_effects, 1)
