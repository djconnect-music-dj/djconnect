"""Authenticated native Watch intents and separately signed protected metadata readback."""
import asyncio
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
import unittest

from multidict import CIMultiDict

from tests import test_native_pair_enrollment as enrollment
from tests import test_watch_moment_first_key as first_fixture
from tests import test_watch_moment_owner as watch_fixture

from custom_components.djconnect.domain.storage import STORE_KEY
from custom_components.djconnect.native_pair_enrollment_http import native_pair_enrollment_views
from custom_components.djconnect.watch_moment_first_key import ROLE
from custom_components.djconnect.watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentOwner
from custom_components.djconnect.watch_moment_preference_http import watch_moment_preference_views
from custom_components.djconnect.watch_preference_client import WatchPreferenceReceipt


def _write(operation, revision, enabled):
    return {"version":1,"scope":ROLE,"operation_id":operation,"expected_revision":revision,"enabled":enabled}


class Preferences(watch_fixture.SyntheticWatchOwnerAuthority):
    """Synthetic actor transport only. Core's pair, owner and signed codec run."""

    def __init__(self, base):
        super().__init__()
        self.preference = replace(base, revision=0)
        self.actor = {"incarnation":base.receiver.incarnation,"revision":0,"operation":None,"enabled":0,"sealed":0}
        self.offline = False
        self.snapshot_down = False
        self.receipt_override = {}
        self.read_wait = None

    def preference_enrollment(self, scope):
        if self.snapshot_down:
            raise OSError("fixture: owner snapshot unavailable")
        return self.preference

    async def post_preference(self, receiver, body, signature):
        command = json.loads(body)
        self.preference_commands.append((receiver, command, signature))
        if self.offline:
            raise OSError("fixture: private actor unavailable")
        if command["action"] == "preference-read":
            if self.read_wait:
                await self.read_wait()
            return {**self.actor, **self.receipt_override}
        if command["action"] != "preference-write" or command["expected_version"] != self.actor["revision"]:
            return None
        self.actor.update({"revision":command["expected_version"]+1,"operation":command["operation"],
                           "enabled":int(command["enabled"])})
        self.preference = replace(self.preference,revision=self.actor["revision"])
        return dict(self.actor)


class WatchPreferenceViewTests(unittest.IsolatedAsyncioTestCase):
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
        await watch_fixture.WatchMomentOwnerTests.asyncSetUp(self)
        self.authority = Preferences(self.authority.preference)
        self.owner = WatchMomentOwner(self.hass,self.authority)
        self.domain[WATCH_MOMENT_OWNER] = self.owner
        self.view, = watch_moment_preference_views(self.hass,owner=self.owner)

    async def http(self, write=None, *, headers=None, raw=None, suffix=""):
        native = CIMultiDict(self.watch_headers if headers is None else headers)
        if write is not None and "Content-Type" not in native:
            native.add("Content-Type","application/json")
        data = (b"" if write is None else json.dumps(write).encode()) if raw is None else raw
        request = SimpleNamespace(raw_path=self.view.url+suffix,headers=native,content_length=len(data),
                                  content=enrollment.Body(data),can_read_body=bool(data))
        response = await (self.view.get(request) if write is None else self.view.post(request))
        self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertNotIn("SYNTHETIC-watch-bearer",response.body.decode())
        return response.status,json.loads(response.body)

    async def test_unmounted_by_default_and_exact_owner(self):
        self.assertEqual(watch_moment_preference_views(self.hass), ())
        self.assertFalse(any(view.url==self.view.url for view in native_pair_enrollment_views(self.hass)))
        self.domain.pop(WATCH_MOMENT_OWNER)
        self.assertEqual(watch_moment_preference_views(self.hass,owner=self.owner), ())
        self.assertEqual((await self.http())[0],403)
        self.assertFalse(self.authority.preference_commands)

    async def test_signed_baseline_read_write_and_exact_followup_no_implicit_on(self):
        baseline = (200,{"version":1,"scope":ROLE,"state":"confirmed","revision":0,
                         "operation_id":None,"enabled":False,"sealed":False})
        before = await self._database_snapshot()
        self.assertEqual(await self.http(),baseline)
        self.assertEqual([x[1]["action"] for x in self.authority.preference_commands],["preference-read"])
        self.assertFalse(self.calls)  # Not an ordinary or Widget path.
        self.assertEqual(await self.http(_write("watch-explicit-on",0,True)),(200,{
            **baseline[1],"revision":1,"operation_id":"watch-explicit-on","enabled":True,
        }))
        self.assertEqual([x[1]["action"] for x in self.authority.preference_commands],
                         ["preference-read","preference-write","preference-read"])
        frames = self.authority.frames
        for index, (_, cmd, signed) in enumerate(self.authority.preference_commands):
            with self.subTest(command=cmd):
                read = index != 1
                self.assertEqual(set(cmd),{"action","installation","receiver","epoch","key_fingerprint","incarnation",
                                          "audience","operation","expiry"} | (set() if read else {"expected_version","enabled"}))
                self.assertEqual(len(signed),86)
                self.assertTrue(frames[index][1].startswith(b"DJC-WATCH-LIFECYCLE-V1\x00"))
                body_hash=hashlib.sha256(json.dumps(cmd,separators=(",",":")).encode()).hexdigest().encode()
                self.assertTrue(frames[index][1].endswith(body_hash))
        self.assertEqual(await self._database_snapshot(),before)
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"],"unknown")

    async def test_off_latches_before_unavailable_snapshot_and_fails_closed(self):
        self.authority.actor.update(revision=1,operation=self.evidence.preference_operation,enabled=1)
        self.authority.preference = replace(self.authority.preference,revision=1)
        self.authority.evidence = self.evidence
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"],"eligible")
        self.authority.snapshot_down=True
        code, reply=await self.http(_write("offline-off",1,False))
        self.assertEqual((code,reply),(503,{"error":"watch_moment_preference_outcome_unknown"}))
        self.assertIsNotNone(self.authority.intent)
        self.assertFalse(self.authority.intent.enabled)
        self.assertFalse(self.authority.preference_commands)
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"],"unknown")
        self.authority.snapshot_down=False
        self.assertEqual((await self.http())[0],503)  # stale confirmed-server ON cannot reopen pending local OFF
        self.assertEqual((await self.http(_write("later-explicit-off",1,False)))[1]["enabled"],False)
        self.assertEqual((await self.http())[1]["operation_id"],"later-explicit-off")

    async def test_repair_during_read_rejects_old_choice_and_wrong_client_is_not_forwarded(self):
        self.assertEqual((await self.http(headers=self.headers))[0],401)
        self.assertEqual((await self.http(raw=b"{}"))[0],400)
        self.assertEqual((await self.http(suffix="?another=1"))[0],400)
        self.assertEqual((await self.http(_write("bad-float",1.0,True)))[0],400)
        self.assertEqual((await self.http({**_write("cross-family",0,True),"scope":"widgetkit"}))[0],400)
        self.assertFalse(self.authority.preference_commands)
        started, resume = asyncio.Event(), asyncio.Event()
        async def hold():
            started.set()
            await resume.wait()
        self.authority.read_wait=hold
        pending=asyncio.create_task(self.http())
        await asyncio.wait_for(started.wait(),2)
        store=self.domain[STORE_KEY]
        store.household.devices[self.scope.device].binding_generation="f"*32
        store.authority_revision+=1
        resume.set()
        self.assertIn((await pending)[0],(403,503))

    async def test_opt_out_preserved_when_revision_is_stale(self):
        self.authority.actor.update(revision=2,operation="signed-current-on",enabled=1)
        self.authority.preference = replace(self.authority.preference,revision=2)
        self.assertEqual(await self.http(_write("stale-on",0,True)),(409,{"error":"watch_moment_preference_changed"}))
        self.assertIsNone(self.authority.intent)
        self.assertEqual(await self.http(_write("stale-off",0,False)),(409,{"error":"watch_moment_preference_changed"}))
        self.assertIsNotNone(self.authority.intent)
        self.assertFalse(self.authority.intent.enabled)
        self.assertFalse(self.authority.preference_commands)
        self.assertEqual((await self.http())[0],503)

    async def test_strict_actor_receipt_and_sealed_restore_read(self):
        for mismatch in ({"enabled":1}, {"revision":True}, {"incarnation":"new"}, {"operation":"invented"},
                         {"sealed":1}, {"extra":"no"}, {"enabled":False}):
            self.authority.receipt_override=mismatch
            self.assertEqual((await self.http())[0],503)
        self.authority.receipt_override={}
        self.authority.actor.update(revision=1,operation="seal-current",enabled=0,sealed=1)
        self.authority.preference=replace(self.authority.preference,revision=1,sealed=True)
        status, receipt=await self.http()
        self.assertEqual((status,receipt["sealed"],receipt["enabled"]),(200,True,False))
        self.assertEqual((await self.http(_write("unsafe-on",1,True)))[0],403)
        pair=self._pair()
        try:
            self.assertEqual(await self.owner.read_preference(pair),WatchPreferenceReceipt(1,"seal-current",False,True))
        finally:
            pair.retire()

    async def test_outcome_unknown_never_claims_confirmed_and_preserves_exact_write_body(self):
        self.authority.offline=True
        result=await self.http(_write("on-no-receipt",0,True))
        self.assertEqual(result,(503,{"error":"watch_moment_preference_outcome_unknown"}))
        self.assertEqual(len(self.authority.preference_commands),2) # Existing exact same signed replay only.
        self.assertEqual(self.authority.preference_commands[0],self.authority.preference_commands[1])
        self.assertEqual((await self._get(self.watch_headers))[1]["channels"][1]["state"],"unknown")
