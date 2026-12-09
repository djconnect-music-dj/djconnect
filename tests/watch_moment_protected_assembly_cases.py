"""Actual paired Watch product views, with deliberately inert authorities."""
import asyncio
from dataclasses import replace
import hashlib
import json
import unittest
import uuid

from aiohttp import web

from tests import test_watch_moment_first_key as first_fixture
from tests import test_watch_moment_pre_key_scope as scope_fixture
from tests import test_watch_moment_preference_http as pref_fixture

from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.push_evidence import PushOutcome
from custom_components.djconnect.watch_moment_enrollment_port import (
    WatchMomentEnrollmentPort,
    WatchMomentProtectedEnrollmentPeer,
)
from custom_components.djconnect.watch_moment_first_key import ROLE
from custom_components.djconnect.watch_moment_owner import WATCH_MOMENT_OWNER, _now_ms
from custom_components.djconnect.watch_moment_protected_assembly import (
    WatchMomentDeploymentAdmission,
    WatchMomentDeploymentAuthority,
    mount_watch_moment_protected_routes,
    prepare_watch_moment_protected_assembly,
)


class _Observations(WatchMomentDeploymentAuthority):
    """No boot authority / Apple evidence / credentials / network used."""

    def __init__(self, hass, rows):
        self.hass = hass
        self.rows = rows

    def current_admissions(self, hass):
        return self.rows if hass is self.hass else ()


class _RouterHTTP:
    """Real aiohttp router and HA 2026.12 method shape, no listener."""

    def __init__(self, *, break_at=None, after_register=None, extra_method=False):
        self.app = web.Application()
        self.views = []
        self.break_at = break_at
        self.after_register = after_register
        self.extra_method = extra_method

    @staticmethod
    async def inert(_request):
        return web.Response(status=403)

    def register_view(self, view):
        self.views.append(view)
        if len(self.views) == self.break_at:
            raise RuntimeError("synthetic mount failure")
        for method in ("get", "post"):
            if handler := getattr(view, method, None):
                self.app.router.add_route(method, view.url, handler)
        if self.extra_method:
            self.app.router.add_route("DELETE", view.url, self.inert)
        if self.after_register:
            self.after_register()


class WatchMomentProtectedAssemblyTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = scope_fixture.WatchMomentPreKeyScopeTests.asyncTearDown
    save_credential = scope_fixture.WatchMomentPreKeyScopeTests.save_credential
    save_install = scope_fixture.WatchMomentPreKeyScopeTests.save_install
    select = scope_fixture.WatchMomentPreKeyScopeTests.select
    upstream = scope_fixture.WatchMomentPreKeyScopeTests.upstream
    issue_token = scope_fixture.WatchMomentPreKeyScopeTests.issue_token
    issue_proof = scope_fixture.WatchMomentPreKeyScopeTests.issue_proof
    publish = scope_fixture.WatchMomentPreKeyScopeTests.publish
    settle = scope_fixture.WatchMomentPreKeyScopeTests.settle
    widget_consent = scope_fixture.WatchMomentPreKeyScopeTests.widget_consent
    _bind = scope_fixture.WatchMomentPreKeyScopeTests._bind
    _pair = scope_fixture.WatchMomentPreKeyScopeTests._pair
    _get = scope_fixture.WatchMomentPreKeyScopeTests._get
    _database_snapshot = scope_fixture.WatchMomentPreKeyScopeTests._database_snapshot
    event = scope_fixture.WatchMomentPreKeyScopeTests.event
    _intent = scope_fixture.WatchMomentPreKeyScopeTests._intent
    make_views = scope_fixture.WatchMomentPreKeyScopeTests.make_views
    challenge_fields = first_fixture.WatchMomentFirstKeyTests.challenge_fields
    proof = first_fixture.WatchMomentFirstKeyTests.proof
    register_fields = first_fixture.WatchMomentFirstKeyTests.register_fields
    status_fields = first_fixture.WatchMomentFirstKeyTests.status_fields
    key_http = first_fixture.WatchMomentFirstKeyTests.post
    scope_http = scope_fixture.WatchMomentPreKeyScopeTests.post
    preference_http = pref_fixture.WatchPreferenceViewTests.http

    async def asyncSetUp(self):
        await scope_fixture.WatchMomentPreKeyScopeTests.asyncSetUp(self)
        self.domain.pop(WATCH_MOMENT_OWNER)
        self.upstream_owner = pref_fixture.Preferences(self.authority.preference)
        self.authority = self.upstream_owner
        self.admission_source = WatchMomentDeploymentAdmission(
            "development", ROLE, str(uuid.uuid4()), self.scope, self.admission.receiver, self.admission.owner_hash,
            self.admission.registration_token_sha256, self.admission.protected_release_sha256,
            self.admission.watch_build, self.pin, _now_ms()+20_000,
        )
        self.deploy = _Observations(self.hass,(self.admission_source,))

    def prepare(self, **overrides):
        return prepare_watch_moment_protected_assembly(self.hass, **{
            "deployment":self.deploy,"owner_port":self.upstream_owner,
            "native_port":self.private,"pre_key_port":self.issuer,**overrides,
        })

    async def install_fixture(self):
        candidate = self.prepare()
        self.assertIsNotNone(candidate)
        self.owner = candidate.owner
        self.views = {view.url.rsplit("/",1)[1]:view for view in candidate.views}
        self.addCleanup(candidate.close)
        self.assertNotIn(WATCH_MOMENT_OWNER,self.domain)
        self.assertEqual((await self.prefer())[0],403)  # prepared views are inert
        self.assertTrue(candidate.bind_owner_after_mount())  # fixture only, no HTTP mount
        return candidate

    async def prefer(self, write=None, **options):
        self.view = self.views["preference"]
        return await self.preference_http(write,**options)

    async def scope_request(self, operation):
        self.view = self.views["scope"]
        return await self.scope_http({**scope_fixture._REQUEST,"expected_consent_operation":operation})

    def observed_on(self, operation):
        signed_body = next(command for _receiver,command,_sig in self.upstream_owner.preference_commands
                           if command["action"]=="preference-write" and command["operation"]==operation)
        body_hash = hashlib.sha256(json.dumps(signed_body,separators=(",",":")).encode()).hexdigest()
        self.admission = self.private.admission = replace(
            self.admission, preference_operation=operation, preference_body_sha256=body_hash)
        return body_hash

    async def test_default_one_exact_selection_and_never_automatically_register(self):
        self.assertIsNone(prepare_watch_moment_protected_assembly(self.hass))
        self.assertNotIn(WATCH_MOMENT_OWNER,self.domain)
        self.assertIsNone(self.prepare(pre_key_port=None))
        self.assertIsNone(self.prepare(owner_port=None))
        self.assertIsNone(self.prepare(native_port=None))
        for selection in (
            (), (self.admission_source,self.admission_source),
            (replace(self.admission_source,distribution="testflight"),),
            (replace(self.admission_source,role="watch_widget"),),
            (replace(self.admission_source,expires_at_ms=_now_ms()-1),),
            (replace(self.admission_source,receiver=replace(self.admission_source.receiver,installation="other")),),
            (replace(self.admission_source,pre_key_pin=replace(self.pin,installation="other")),),
        ):
            with self.subTest(count=len(selection)):
                self.deploy.rows=selection
                self.assertIsNone(self.prepare())
                self.assertNotIn(WATCH_MOMENT_OWNER,self.domain)
        self.deploy.rows=(self.admission_source,)
        assembly=await self.install_fixture()
        self.assertIsNone(self.prepare())
        self.assertIs(assembly.owner,self.domain[WATCH_MOMENT_OWNER])
        self.assertEqual(set(self.views),{"preference","scope","challenge","register","status"})
        self.assertFalse(any(view.url in {x.url for x in assembly.views} for view in native_pair_enrollment_views(self.hass)))
        self.assertFalse(self.private.calls)
        self.assertFalse(self.upstream_owner.preference_commands)
        assembly.close()
        self.assertNotIn(WATCH_MOMENT_OWNER,self.domain)
        self.assertEqual((await self.prefer())[0],403)  # references to old views do not reopen

    def mount(self, **overrides):
        return mount_watch_moment_protected_routes(self.hass, **{
            "deployment": self.deploy, "owner_port": self.upstream_owner,
            "native_port": self.private, "pre_key_port": self.issuer, **overrides,
        })

    async def test_mount_is_default_off_and_binds_only_after_exact_routes(self):
        def confirm_inert():
            self.assertNotIn(WATCH_MOMENT_OWNER, self.domain)
        self.hass.http = http = _RouterHTTP(after_register=confirm_inert)
        self.assertIsNone(mount_watch_moment_protected_routes(self.hass))
        self.assertIsNone(self.mount(native_port=None))
        self.assertEqual(list(http.app.router.routes()), [])
        assembly = self.mount()
        self.assertIsNotNone(assembly)
        self.addCleanup(assembly.close)
        self.assertIs(assembly.owner, self.domain[WATCH_MOMENT_OWNER])
        self.assertEqual(set(http.views), set(assembly.views))
        self.assertEqual({(route.resource.canonical.rsplit("/", 1)[1], route.method) for route in http.app.router.routes()},
                         {("preference", "GET"), ("preference", "POST"), ("scope", "POST"),
                          ("challenge", "POST"), ("register", "POST"), ("status", "POST")})
        self.assertIsNone(self.mount())
        self.assertFalse(self.private.calls)
        self.assertFalse(self.upstream_owner.preference_commands)
        assembly.close()
        self.assertNotIn(WATCH_MOMENT_OWNER, self.domain)
        self.assertIsNone(self.mount())  # no second registration in this process

    async def test_signed_realm_not_ha_hostname_controls_generic_selection(self):
        self.hass.http = http = _RouterHTTP()
        source = self.admission_source
        new_installation = "synthetic-second-installation"
        receiver = replace(source.receiver, installation=new_installation)
        pin = replace(source.pre_key_pin, installation=new_installation)
        scope = replace(source.scope, installation=new_installation, apns_environment="production")
        self.deploy.rows = (replace(source, scope=scope, receiver=receiver, pre_key_pin=pin),)
        self.assertIsNone(self.mount())  # Sandbox/development evidence cannot cross to production.
        self.assertEqual(list(http.app.router.routes()), [])
        self.deploy.rows = (replace(source, scope=scope, receiver=receiver, pre_key_pin=pin, distribution="testflight"),)
        candidate = self.prepare()
        self.assertIsNotNone(candidate)  # Only an inert assembly is created; no provider.
        candidate.close()
        self.assertEqual(list(http.app.router.routes()), [])
        self.assertNotIn(WATCH_MOMENT_OWNER, self.domain)
        self.assertFalse(self.private.calls)

    async def test_preexisting_route_and_wrong_signing_realm_never_mount(self):
        self.hass.http = http = _RouterHTTP()
        self.deploy.rows = (replace(self.admission_source, distribution="testflight"),)
        self.assertIsNone(self.mount())
        self.assertEqual(list(http.app.router.routes()), [])
        self.deploy.rows = (self.admission_source,)
        busy_path = self.prepare().views[0].url
        http.app.router.add_route("GET", busy_path, http.inert)
        self.assertIsNone(self.mount())
        self.assertEqual(len(list(http.app.router.routes())), 1)
        self.assertFalse(http.views)
        self.assertNotIn(WATCH_MOMENT_OWNER, self.domain)

    async def test_partial_mount_fails_inert_and_cannot_retry(self):
        self.hass.http = http = _RouterHTTP(break_at=3)
        self.assertIsNone(self.mount())
        self.assertEqual(len(http.views), 3)
        self.assertNotIn(WATCH_MOMENT_OWNER, self.domain)
        self.views = {"preference": http.views[0]}
        self.assertEqual((await self.prefer())[0], 403)
        http.break_at = None
        self.assertIsNone(self.mount())
        self.assertEqual(len(http.views), 3)
        self.assertFalse(self.private.calls)
        self.assertFalse(self.upstream_owner.preference_commands)

    async def test_mount_rechecks_authority_and_actual_methods(self):
        for mutation in ("authority", "extra-verb"):
            with self.subTest(mutation=mutation):
                self.domain.pop("watch_moment_protected_mount_attempt", None)  # isolate unrelated synthetic HA
                self.deploy.rows = (self.admission_source,)
                def retire_selection():
                    self.deploy.rows = ()
                self.hass.http = http = _RouterHTTP(
                    after_register=retire_selection if mutation == "authority" else None,
                    extra_method=mutation == "extra-verb",
                )
                self.assertIsNone(self.mount())
                self.assertTrue(http.views)
                self.assertNotIn(WATCH_MOMENT_OWNER, self.domain)
                self.assertFalse(self.private.calls)
                self.assertFalse(self.upstream_owner.preference_commands)

    async def test_enrollment_rpc_port_joins_exact_admission_and_does_not_retry(self):
        requests = []
        test = self

        class Peer(WatchMomentProtectedEnrollmentPeer):
            active = True

            def current_admission(self, scope):
                return test.admission if self.active and scope == test.admission.scope else None

            def issuer_is_current(self, pin, admission):
                return self.active and pin == test.pin and admission == test.admission

            async def exchange(self, *, audience, role, action, request_sha256, body, admission, guard):
                guard()
                self_test.assertEqual(audience, "djconnect-watch-moment-private-actor-v1")
                self_test.assertEqual(role, ROLE)
                self_test.assertEqual(admission, test.admission)
                requests.append((action, request_sha256, body))
                if action == "native_register":
                    self.active = False
                return {"fixture": True}

        self_test = self
        peer = Peer()
        port = WatchMomentEnrollmentPort(peer)
        self.assertIsNone(port.current_admission(replace(self.admission.scope, apns_environment="production")))
        self.assertEqual(port.current_admission(self.admission.scope), self.admission)
        self.assertTrue(port.issuer_is_current(self.pin, self.admission))
        leaf = await port.challenge(self.admission, lambda: None)
        self.assertEqual(leaf, {"fixture": True})
        self.assertEqual(requests[0], (
            "native_challenge",
            hashlib.sha256(b'["DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1","djconnect-watch-moment-private-actor-v1","watch_moment_alert","native_challenge",null]').hexdigest(),
            b"null",
        ))
        self.assertIsNone(await port.status(self.admission, {"extra": True}, lambda: None))
        self.assertEqual(len(requests), 1)
        with self.assertRaises(PermissionError):
            await port.register(self.admission, {"version":1,"operation_id":"fixture","key_id_b64":"AA==",
                                                  "attestation_b64":"AA=="}, lambda: None)
        self.assertEqual([action for action, _, _ in requests], ["native_challenge","native_register"])
        self.assertIsNone(port.current_admission(self.admission.scope))

    async def test_normal_paired_product_choice_scope_first_key_status_and_publication(self):
        await self.install_fixture()
        self.assertEqual((await self.prefer(headers=self.headers))[0],401)
        baseline=await self.prefer()
        self.assertEqual((baseline[0],baseline[1]["enabled"],baseline[1]["revision"]),(200,False,0))
        self.assertEqual((await self.scope_request("ON-original"))[0],403)
        after_on = await self.prefer(pref_fixture._write("explicit-native-on",0,True))
        self.assertEqual((after_on[0],after_on[1]["operation_id"],after_on[1]["enabled"]),(200,"explicit-native-on",True))
        body_hash=self.observed_on("explicit-native-on")
        code,scope=await self.scope_request("explicit-native-on")
        self.assertEqual(code,200,scope)
        self.assertEqual(scope["consent_generation"],self.admission.consent_generation)
        code,challenge=await self.key_http("challenge",self.challenge_fields())
        self.assertEqual(code,200,challenge)
        code,receipt=await self.key_http("register",self.register_fields())
        self.assertEqual(code,200,receipt)
        self.assertEqual(await self.key_http("status",self.status_fields()),(200,receipt))
        self.upstream_owner.evidence=replace(
            self.evidence, owner_hash=self.admission.owner_hash,
            registration_token_sha256=self.admission.registration_token_sha256,
            native_release_sha256=self.admission.protected_release_sha256,
            preference_operation=self.admission.preference_operation,preference_body_sha256=body_hash,
        )
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"],"eligible")
        async def original_is_retained():
            return True

        event=self.event("single-watch-owner-event")
        self.assertEqual(await self.owner.send_once(self.watch_runtime,self.scope.device,event,original_is_retained),
                         (PushOutcome.PROVIDER_ACCEPTED,200))
        self.assertEqual(await self.owner.send_once(self.watch_runtime,self.scope.device,event,original_is_retained),
                         (PushOutcome.WITHHELD,None))
        self.assertEqual(self.upstream_owner.provider_effects,1)
        self.assertEqual([x[1]["action"] for x in self.upstream_owner.preference_commands],
                         ["preference-read","preference-write","preference-read"])

    async def test_wrong_receiver_release_and_producer_target_stop_before_ports(self):
        candidate=await self.install_fixture()
        starting=self.upstream_owner.preference
        self.upstream_owner.preference=replace(starting,receiver=replace(starting.receiver,receiver="other-receiver"))
        self.assertEqual((await self.prefer())[0],403)
        self.assertFalse(self.upstream_owner.preference_commands)
        self.upstream_owner.preference=starting
        self.assertEqual((await self.prefer(pref_fixture._write("explicit-native-on",0,True)))[0],200)
        self.observed_on("explicit-native-on")
        self.private.admission=replace(self.admission,protected_release_sha256="7"*64)
        self.assertEqual((await self.scope_request("explicit-native-on"))[0],403)
        self.assertEqual((await self.key_http("challenge",self.challenge_fields()))[0],403)
        self.assertEqual(self.issuer.read_count,0)
        self.assertFalse(self.private.calls)
        with self.assertRaises(PermissionError):
            await candidate.owner.authority.challenge({"ha_install_id":"other","ha_user_hash":self.admission.owner_hash,
                                                       "device_id":self.scope.device})
        with self.assertRaises(PermissionError):
            await candidate.owner.authority.claim_once(replace(self.scope,profile_binding="8"*32).preference_coordinate(),
                                                        "other-event",_now_ms()+10_000)
        self.assertFalse(self.upstream_owner.offered)
        self.assertFalse(self.upstream_owner.claims)

    async def test_lost_admission_before_binding_leaves_inert_views_and_no_owner(self):
        candidate = self.prepare()
        self.assertIsNotNone(candidate)
        self.views = {view.url.rsplit("/",1)[1]:view for view in candidate.views}
        self.deploy.rows=()
        self.assertFalse(candidate.bind_owner_after_mount())
        self.deploy.rows=(self.admission_source,)
        self.assertFalse(candidate.bind_owner_after_mount())
        self.assertNotIn(WATCH_MOMENT_OWNER,self.domain)
        self.assertEqual((await self.prefer())[0],403)
        self.assertFalse(self.upstream_owner.preference_commands)
        self.assertFalse(self.private.calls)

    async def test_scope_revoked_during_signed_reply_latches_even_if_old_assignment_returns(self):
        await self.install_fixture()
        self.assertEqual((await self.prefer(pref_fixture._write("explicit-native-on",0,True)))[0],200)
        self.observed_on("explicit-native-on")
        wait, resume = asyncio.Event(), asyncio.Event()

        async def after_signature():
            wait.set()
            await resume.wait()

        self.issuer.hold_signed_reply=after_signature
        pending=asyncio.create_task(self.scope_request("explicit-native-on"))
        await asyncio.wait_for(wait.wait(),2)
        self.deploy.rows=(self.admission_source,replace(self.admission_source,generation=str(uuid.uuid4())))
        resume.set()
        self.assertEqual((await pending)[0],403)
        self.deploy.rows=(self.admission_source,)
        self.assertEqual((await self.scope_request("explicit-native-on"))[0],403)
        self.assertEqual((await self.prefer())[0],403)
        self.assertEqual(self.issuer.read_count,1)
        self.assertFalse(self.private.calls)
