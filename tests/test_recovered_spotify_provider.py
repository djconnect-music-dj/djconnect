"""Real DJConnect lifecycle/resolver in a synthetic HA native Store fixture."""
from __future__ import annotations

import ast
import importlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as S
from unittest.mock import patch
import unittest

from tests.test_config_flow_helpers import install_homeassistant_stubs


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        install_homeassistant_stubs()
        self.pb = importlib.import_module("custom_components.djconnect.profile_backend")
        self.r = importlib.import_module("custom_components.djconnect.recovered_spotify_provider")
        cf = importlib.import_module("custom_components.djconnect.config_flow")
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.path = Path(store.name) / "core.config_entries"
        self.entry = S(entry_id="historical-owner", domain="djconnect", disabled_by=None,
                       state=S(value="setup_in_progress"), unique_id="djconnect-recovered-spotify-fixture",
                       data={}, options={})
        self.other = S(entry_id="unrelated", domain="sun", data={"unchanged": True}, options={})
        self.entries = [self.entry, self.other]
        async def read(func):
            return func()
        self.ha = S(data={}, config=S(external_url="https://ha.example"), async_add_executor_job=read,
                    config_entries=S(_store=S(path=self.path),
                        async_get_entry=lambda key: next((e for e in self.entries if e.entry_id == key), None),
                        async_entries=lambda domain: [e for e in self.entries if e.domain == domain]))
        self.mgr = cf._profile_storage(self.ha)
        self.ha.data["djconnect"][self.r.NATIVE_INSTANCE_KEY] = "exact-install"
        self.client = "a"*32
        await self.mgr.async_upsert_music_backend("spotify_direct",cf.BackendProvider.SPOTIFY_DIRECT,display_name="Spotify")
        self.profile = await self.mgr.async_create_profile("DEFAULT", profile_id="existing-profile")
        await self.mgr.async_upsert_music_account("original-account","spotify_direct",kind=cf.MusicAccountKind.PERSONAL,
            display_name="owner",linked_profile_ids=frozenset({self.profile.profile_id}),provider_account_id=self.client)
        preferences = self.profile.preferences
        from dataclasses import replace
        self.profile = await self.mgr.async_update_profile(self.profile.profile_id,
            preferences=replace(preferences,default_backend_id="spotify_direct",default_music_account_id="original-account"))
        self.entry.data = {
            self.r.ROLE:"published",
            self.r.RECEIPT:{"version":1,"entry_id":self.entry.entry_id,"install_id":"exact-install",
                 "profile_id":"existing-profile","account_id":"original-account","client_id":self.client,
                 "spotify_account_id":"immutableSpotifySubject","confirmation_id":"b"*32},
            "profile_id":"existing-profile","music_account_id":"original-account",
            self.r.NATIVE_INSTANCE_FIELD:"exact-install","music_backend":"spotify_direct","music_backend_id":"spotify_direct",
            "ha_external_url":"https://ha.example","spotify_client_id":self.client,"spotify_refresh_token":"fresh-synthetic-grant","spotify_scopes":"user-read-private",
        }
        source = Path(__file__).resolve().parents[1]/"custom_components/djconnect/__init__.py"
        names = {"async_setup","async_setup_entry","async_unload_entry","async_remove_entry"}
        functions = [node for node in ast.parse(source.read_text()).body
                     if isinstance(node,ast.AsyncFunctionDef) and node.name in names]
        import __future__
        async def fail_global(hass):
            raise AssertionError("ordinary global producer setup must remain untouched")
        self.hooks={"__name__":"custom_components.djconnect","__package__":"custom_components.djconnect",
                    "DOMAIN":"djconnect","_async_normal_integration_setup":fail_global,
                    "_LOGGER":S(error=lambda *_: None)}
        exec(compile(ast.Module(body=functions,type_ignores=[]),str(source),"exec",
                     flags=__future__.annotations.compiler_flag),self.hooks)

    def persist(self, entry_data=None):
        self.path.write_text(json.dumps({"data":{"entries":[
            {"entry_id":self.entry.entry_id,"domain":self.entry.domain,"unique_id":self.entry.unique_id,
             "disabled_by":None,"options":{},"data":self.entry.data if entry_data is None else entry_data},
            {"entry_id":self.other.entry_id,"domain":self.other.domain,"data":self.other.data},
        ]}}))

    def resolve(self):
        return self.pb.profile_backend_entry_id(self.ha,self.profile.profile_id)

    async def test_native_setup_ordinary_resolver_restart_and_removal_stay_nonclient(self):
        self.persist()
        before = self.path.read_bytes()
        household = self.mgr.household
        self.assertTrue(await self.hooks["async_setup_entry"](self.ha,self.entry))
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()  # HA has not transitioned entry to loaded.
        self.entry.state.value="loaded"
        self.assertEqual(self.resolve(),self.entry.entry_id)
        owner=self.ha.data["djconnect"][self.entry.entry_id]
        self.assertFalse(hasattr(owner,"authorize_device_request"))
        self.assertNotIn("runtime",self.ha.data["djconnect"])
        self.assertEqual(owner.get_current_spotify_credentials()["client_id"],self.client)
        auth=importlib.import_module("custom_components.djconnect.request_auth")
        self.assertIsNone(auth.resolve_runtime(self.ha,"no-reanimated-pi",{"Authorization":"Bearer inert-test"}))
        await self.mgr.async_upsert_device("test-existing-pi","raspberry_pi",linked_profile_id=self.profile.profile_id)
        alias_entry=S(data={"device_id":"test-existing-pi","profile_id":self.profile.profile_id,
                            "music_account_id":"original-account","profile_backend_entry_id":self.entry.entry_id},
                      options={})
        paired=S(entry=alias_entry,authorize_device_request=lambda *_:True,device_token="known-synthetic-pi")
        self.ha.data["djconnect"]["test-existing-pi"] = paired
        self.assertIs(auth.resolve_runtime(self.ha,"test-existing-pi",{"Authorization":"Bearer known-synthetic-pi"}),paired)
        self.assertIs(self.pb.profile_backend_runtime(self.ha,paired,provider_only=True),owner)
        self.ha.data["djconnect"].pop("test-existing-pi")
        household = self.mgr.household
        self.assertTrue(await self.hooks["async_unload_entry"](self.ha,self.entry))
        self.assertFalse(owner.available())
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()
        self.entry.state.value="setup_in_progress"
        self.assertTrue(await self.hooks["async_setup_entry"](self.ha,self.entry))
        self.entry.state.value="loaded"
        self.assertEqual(self.resolve(),self.entry.entry_id)
        await self.hooks["async_remove_entry"](self.ha,self.entry)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertIs(self.mgr.household,household)
        self.assertEqual(self.other.data,{"unchanged":True})

    async def test_never_publishes_partial_durable_or_wrong_account_even_when_marked_loaded(self):
        self.persist({**self.entry.data,self.r.ROLE:"pending"})
        self.assertFalse(await self.hooks["async_setup_entry"](self.ha,self.entry))
        self.entry.state.value="loaded"
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()
        self.entry.data[self.r.RECEIPT]["client_id"]="f"*32
        self.persist()
        self.assertFalse(await self.hooks["async_setup_entry"](self.ha,self.entry))
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()

    async def test_existing_disabled_owner_withdraws_the_published_recovery(self):
        self.persist()
        self.assertTrue(await self.hooks["async_setup_entry"](self.ha,self.entry))
        self.entry.state.value="loaded"
        self.assertEqual(self.resolve(),self.entry.entry_id)
        self.entries.append(S(entry_id="disabled-other-owner",domain="djconnect",disabled_by="user",
             data={"profile_id":self.profile.profile_id,"music_backend":"spotify_direct"},options={}))
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()


    async def test_native_writer_publishes_after_exact_flush_and_quarantines_failed_flush(self):
        transport = importlib.import_module("custom_components.djconnect.owner_spotify_recovery")
        writer_type = importlib.import_module("custom_components.djconnect.recovered_spotify_writer").NativeRecoveredSpotifyWriter
        self.entries.remove(self.entry)
        b = transport.Binding("exact-install","existing-profile","original-account",self.client,
                              "current-revision",frozenset({"user-read-private"}),"spotify_direct")
        owner = S(user=S(id="ha-owner",is_active=True,is_admin=True,is_owner=True))
        async def confirm(connection,receipt,**args):
            self.assertIs(connection,owner)
            self.assertTrue(args["approve"])
            self.assertEqual(args["confirmed_spotify_account"],"immutable")
            return b,transport.Grant("immutable","Example",b.scopes,"fresh-synthetic")
        controller=S(take_confirmed=confirm)
        ordered=[]
        failed=True
        async def add(entry):
            self.entries.append(entry)
            self.assertEqual(entry.data[self.r.ROLE],"pending")
            self.assertNotIn("spotify_refresh_token",entry.data)
            self.assertTrue(await self.hooks["async_setup_entry"](self.ha,entry))
            entry.state.value="loaded"
            with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
                self.resolve()
            ordered.append("inert")
        def update(entry,*,data):
            entry.data=data
            return True
        async def flush(_):
            if failed and self.entry.data[self.r.ROLE]=="published":
                raise ValueError("simulated native flush error")
            self.persist()
            if self.entry.data[self.r.ROLE]=="published":
                with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
                    self.resolve()
            ordered.append("durable")
        async def remove(entry_id):
            self.assertEqual(entry_id,self.entry.entry_id)
            await self.hooks["async_remove_entry"](self.ha,self.entry)
            self.entries.remove(self.entry)
            ordered.append("remove-inert")
        self.ha.config_entries.async_add=add
        self.ha.config_entries.async_update_entry=update
        self.ha.config_entries.async_remove=remove
        self.ha.config_entries.async_entry_for_domain_unique_id=lambda _domain,uid: next(
            (e for e in self.entries if getattr(e,"unique_id",None)==uid),None)
        def make(data,uid):
            self.entry.data=data
            self.entry.unique_id=uid
            self.entry.state.value="setup_in_progress"
            return self.entry
        async def native_instance(_): return "exact-install"
        writer=writer_type(self.ha,lambda _p,**kwargs:b,origin="https://ha.example",create_native=make,flush=flush,current_instance=native_instance)
        with self.assertRaisesRegex(ValueError,"simulated native flush error"):
            await writer.confirm_and_write(controller,owner,"receipt","immutable",True)
        self.assertEqual(self.entry.data[self.r.ROLE],"pending")
        self.assertNotIn("spotify_refresh_token",self.entry.data)
        self.assertNotIn("fresh-synthetic",self.path.read_text())
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()
        self.assertNotIn(self.entry,self.entries)
        failed=False
        result=await writer.confirm_and_write(controller,owner,"another-receipt","immutable",True)
        self.assertEqual(result,{"status":"provider_owner_recovered","profile":"existing-profile"})
        self.assertEqual(self.resolve(),self.entry.entry_id)
        self.assertEqual(ordered,["inert","durable","remove-inert","durable","inert","durable"])
        self.assertEqual(self.other.data,{"unchanged":True})


    async def test_real_cold_bootstrap_reads_only_profile_and_independent_ha_instance(self):
        bootstrap=importlib.import_module("custom_components.djconnect.recovered_spotify_bootstrap")
        storage=importlib.import_module("custom_components.djconnect.domain.storage")
        root=self.path.parent
        profiles=root/"djconnect_profile_platform"
        instance=root/"core.uuid"
        sqlite=root/"djconnect.sqlite3"
        profiles.write_text(json.dumps({"key":storage.STORE_KEY,"version":storage.STORE_VERSION,
                           "data":storage.household_to_storage(self.mgr.household)}))
        instance.write_text(json.dumps({"key":"core.uuid","version":1,"data":{"uuid":"a"*32}}))
        sqlite.write_bytes(b"untouched synthetic disk evidence")
        self.ha.config.path=lambda _folder,name:str(root/name)
        self.ha.data["djconnect"].pop(storage.STORE_KEY)
        self.ha.data["djconnect"].pop(self.r.NATIVE_INSTANCE_KEY)
        self.entry.data={self.r.ROLE:"pending","profile_id":self.profile.profile_id}
        original=[f.read_bytes() for f in (profiles,instance,sqlite)]
        store=S(path=profiles)
        # Constructor's normal Store provider is replaced only with the real
        # exact on-disk path; the read-only loader itself is unmodified.
        with patch.object(storage.ProfilePlatformStorage,"_create_store",staticmethod(lambda _ha:store)):
            self.assertTrue(await self.hooks["async_setup"](self.ha,{}))
        self.assertTrue(self.ha.data["djconnect"][bootstrap.DEFERRED])
        self.assertNotEqual(self.ha.data["djconnect"][self.r.NATIVE_INSTANCE_KEY],"exact-install")
        self.assertTrue(await self.hooks["async_setup_entry"](self.ha,self.entry))
        self.entry.state.value="loaded"
        with self.assertRaisesRegex(ValueError,"profile_connection_unavailable"):
            self.resolve()
        self.assertEqual([f.read_bytes() for f in (profiles,instance,sqlite)],original)
        self.assertEqual(self.other.data,{"unchanged":True})
