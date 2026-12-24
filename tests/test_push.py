from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]


def install_push_stubs() -> None:
    homeassistant = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
    aiohttp_client = sys.modules.setdefault(
        "homeassistant.helpers.aiohttp_client",
        types.ModuleType("homeassistant.helpers.aiohttp_client"),
    )
    homeassistant.helpers = helpers
    if not hasattr(aiohttp_client, "async_get_clientsession"):
        aiohttp_client.async_get_clientsession = lambda hass: hass.session
    package = types.ModuleType("custom_components.djconnect")
    package.__path__ = [str(ROOT / "custom_components" / "djconnect")]
    sys.modules.setdefault("custom_components.djconnect", package)


class FakeResponse:
    def __init__(self, status=200, data=None):
        self.status = status
        self.data = data if data is not None else {"success": True}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.data


class FakeSession:
    def __init__(self):
        self.calls = []
        self.response = FakeResponse()

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return self.response


class PushTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        install_push_stubs()
        cls.push = importlib.import_module("custom_components.djconnect.push")
        cls.central_api = importlib.import_module("custom_components.djconnect.central_api")

    def setUp(self) -> None:
        self.original_session = self.central_api.async_get_clientsession
        self.central_api.async_get_clientsession = lambda hass: hass.session

    def tearDown(self) -> None:
        self.central_api.async_get_clientsession = self.original_session

    def _runtime(self, *, token: str | None = "djci_test_install_token"):
        options = {
            "api_base_url": "https://api.djconnect.dev",
            "ha_install_id": "ha-install-1",
        }
        if token:
            options["djconnect_install_token"] = token
        return types.SimpleNamespace(
            entry=types.SimpleNamespace(entry_id="entry-1", data={}, options=options)
        )

    def test_status_drops_cached_registration_without_this_pair_install_credential(self):
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime(token=None)
        device = "djconnect-ios-ABCDEFGHIJKL"
        runtime.push_status = {device + "|ios": {
            "push_registered": True, "push_environment": "sandbox", "last_push_error": None,
        }}
        status = asyncio.run(self.push.async_status(
            hass, runtime, user_id=None, device_id=device, client_type="ios",
        ))
        self.assertEqual(status, {"push_supported": False, "push_registered": False,
                                 "push_environment": "sandbox", "last_push_error": "missing_install_token"})
        self.assertEqual(hass.session.calls, [])
        self.assertTrue(runtime.push_status[device + "|ios"]["push_registered"])

    def _watch_owner_probe(self):
        from unittest.mock import patch

        runtime = self._runtime()
        device = "djconnect-watchos-ABCDEFGHIJKL"
        runtime.device_token = "synthetic-watch-pair"
        runtime.entry.data.update(device_id=device, client_type="watchos")
        scope = (object(), 1, "a" * 32, "synthetic-profile")
        tag = self.push._watch_ask_dj_receipt_tag(
            runtime, "ha-install-1", device, "watch-receipt", self.push._hash_value("watch-owner"), scope,
        )
        runtime.push_status = {device + "|watchos": {
            "push_registered": True, "push_environment": "sandbox", "registration_id": "watch-receipt",
            "watch_ask_dj_owner_tag": tag,
        }}
        profile = patch.object(self.push, "_watch_ask_dj_profile", return_value=scope)
        profile.start()
        self.addCleanup(profile.stop)
        hass = types.SimpleNamespace(session=FakeSession(), data={"djconnect": {"entry-1": runtime}})
        hass.session.response = FakeResponse(data={
            "ok": True, "state": "active", "affected_categories": [], "ask_dj_v1": {"current": True},
        })

        def status(user_id="watch-owner"):
            return asyncio.run(self.push.async_status(
                hass, runtime, user_id=user_id, device_id=device, client_type="watchos",
            ))

        return hass, runtime, device, status

    def test_watch_ask_dj_status_survives_device_cache_during_and_after_readback(self):
        from custom_components.djconnect.const import CONF_LAST_DEVICE_STATUS

        hass, runtime, _, status = self._watch_owner_probe()
        response = hass.session.response

        class CacheWritten(FakeResponse):
            async def json(self):
                runtime.entry.data = {**runtime.entry.data, CONF_LAST_DEVICE_STATUS: {"online": True}}
                return await super().json()

        hass.session.response = CacheWritten(data=response.data)
        self.assertTrue(status()["watch_ask_dj_owner_ready"])
        runtime.entry.data = {**runtime.entry.data, CONF_LAST_DEVICE_STATUS: {"online": False}}
        self.assertTrue(status()["watch_ask_dj_owner_ready"])
        self.assertEqual(len(hass.session.calls), 1)

    def test_watch_ask_dj_owner_check_has_own_probe_budget(self):
        hass, runtime, _, status = self._watch_owner_probe()

        self.assertFalse(status("other-user")["watch_ask_dj_owner_ready"])
        self.assertTrue(status()["watch_ask_dj_owner_ready"])
        runtime.push_registration_probe = None
        self.assertFalse(status("other-user")["watch_ask_dj_owner_ready"])
        self.assertTrue(status()["watch_ask_dj_owner_ready"])
        self.assertEqual(len(hass.session.calls), 3)
        self.assertNotIn("ask_dj_v1", hass.session.calls[2]["json"])
        self.assertNotIn("ask_dj_v1", hass.session.calls[0]["json"])
        self.assertEqual(hass.session.calls[1]["json"]["ask_dj_v1"], {
            "expected_ha_user_hash": self.push._hash_value("watch-owner"),
        })

    def test_watch_ask_dj_revocation_clears_proof_even_on_general_probe(self):
        hass, _, _, status = self._watch_owner_probe()

        self.assertTrue(status()["watch_ask_dj_owner_ready"])
        hass.session.response = FakeResponse(data={
            "ok": True, "state": "revoked", "affected_categories": ["ask_dj"],
        })
        other = status("other-user")
        self.assertFalse(other["push_registered"])
        self.assertFalse(status()["watch_ask_dj_owner_ready"])
        self.assertEqual(len(hass.session.calls), 2)

    def test_watch_ask_dj_readback_does_not_authorize_replaced_registration(self):
        hass, runtime, device, status = self._watch_owner_probe()
        response = hass.session.response

        class ReplacedReceipt(FakeResponse):
            async def json(self):
                runtime.push_status[device + "|watchos"] = {
                    "push_registered": True, "push_environment": "sandbox", "registration_id": "replacement",
                }
                return await super().json()

        hass.session.response = ReplacedReceipt(data=response.data)
        self.assertFalse(status()["watch_ask_dj_owner_ready"])
        self.assertEqual(len(hass.session.calls), 1)

    def test_only_exact_relay_revocation_clears_selected_categories_and_requires_replacement(self):
        runtime = self._runtime()
        device = "djconnect-ios-ABCDEFGHIJKL"
        runtime.entry.data.update(device_id=device, client_type="ios")
        hass = types.SimpleNamespace(session=FakeSession(), data={"djconnect": {"entry-1": runtime}},
                                     config_entries=types.SimpleNamespace())
        hass.config_entries.async_update_entry = lambda entry, **kw: setattr(entry, "data", kw["data"])
        payload = {"device_id": device, "client_type": "ios", "push_environment": "sandbox",
                   "push_token": "a" * 64, "categories": ["ask_dj"]}
        status_args = dict(user_id=None, device_id=device, client_type="ios")

        async def scenario():
            hass.session.response = FakeResponse(data={"success": True, "id": "reg-original"})
            reply = await self.push.async_register(hass, runtime, user_id=None, payload=payload)
            self.assertEqual(reply["push_registration_id"], "reg-original")
            saved = runtime.entry.data["last_push_status"][device + "|ios"]
            self.assertEqual(self.push.stored_push_status(saved)["registration_id"], "reg-original")
            for bad in (
                {"ok": True, "state": "unknown", "affected_categories": []},
                {"ok": True, "state": "revoked", "affected_categories": ["widgetkit"]},
                {"ok": True, "state": "revoked", "affected_categories": ["ask_dj", "ask_dj"]},
            ):
                runtime.push_registration_probe = None
                hass.session.response = FakeResponse(data=bad)
                result = await self.push.async_status(hass, runtime, **status_args)
                self.assertNotIn("push_revoked_categories", result)
                self.assertTrue(result["push_registered"])
            runtime.push_registration_probe = None
            hass.session.response = FakeResponse(data={"ok": True, "state": "revoked",
                                                       "affected_categories": ["ask_dj"]})
            result = await self.push.async_status(hass, runtime, **status_args)
            self.assertEqual(result["push_revoked_categories"], ["ask_dj"])
            self.assertEqual(result["push_revoked_registration_id"], "reg-original")
            self.assertFalse(result["push_registered"])
            relay = hass.session.calls[-1]
            self.assertTrue(relay["url"].endswith("/v1/push/registration/status"))
            self.assertEqual(relay["json"], {"ha_install_id": "ha-install-1", "device_id": device,
                                             "client_type": "ios", "registration_id": "reg-original"})
            self.assertEqual(relay["headers"]["Authorization"], "Bearer djci_test_install_token")
            calls = len(hass.session.calls)
            self.assertEqual((await self.push.async_register(hass, runtime, user_id=None,
                                                            payload=payload))["error"], "push_registration_revoked")
            self.assertEqual(len(hass.session.calls), calls)
            mismatch = {**payload, "replaces_revoked_registration_id": "old-other"}
            self.assertEqual((await self.push.async_register(hass, runtime, user_id=None,
                                                            payload=mismatch))["error"],
                             "push_registration_replacement_mismatch")
            self.assertEqual(len(hass.session.calls), calls)
            hass.session.response = FakeResponse(data={"success": True, "id": "reg-replacement"})
            retry = {**payload, "replaces_revoked_registration_id": "reg-original"}
            refreshed = await self.push.async_register(hass, runtime, user_id=None, payload=retry)
            self.assertEqual(refreshed["push_registration_id"], "reg-replacement")
            self.assertEqual(hass.session.calls[-1]["json"]["replaces_revoked_registration_id"], "reg-original")
            saved = runtime.entry.data["last_push_status"][device + "|ios"]
            self.assertNotIn("revoked_categories", saved)
            self.assertEqual(self.push.stored_push_status(saved)["registration_id"], "reg-replacement")

        asyncio.run(scenario())

    def test_legacy_cached_registration_adopts_only_authenticated_exact_tombstone(self):
        runtime = self._runtime()
        device = "djconnect-ios-ABCDEFGHIJKL"
        runtime.entry.data.update(device_id=device, client_type="ios")
        hass = types.SimpleNamespace(session=FakeSession(), data={"djconnect": {"entry-1": runtime}})
        payload = {"device_id": device, "client_type": "ios", "push_environment": "sandbox",
                   "push_token": "a" * 64, "categories": ["ask_dj"]}

        async def scenario():
            self.push._remember_status(runtime, device, "ios", registered=True)
            old = await self.push.async_status(hass, runtime, user_id=None, device_id=device, client_type="ios")
            self.assertFalse(old["push_registered"])
            self.assertEqual(old["last_push_error"], "push_registration_receipt_required")
            self.assertNotIn("push_revoked_categories", old)
            revoked = {"error": "push_registration_revoked", "id": "reg-original",
                       "state": "revoked", "affected_categories": ["ask_dj"]}

            hass.session.response = FakeResponse(status=401, data=revoked)
            rejected = await self.push.async_register(hass, runtime, user_id=None, payload=payload)
            self.assertFalse(rejected["success"])
            self.assertNotIn("push_revoked_categories", rejected)

            hass.session.response = FakeResponse(status=409, data=revoked)
            rejected = await self.push.async_register(hass, runtime, user_id=None, payload=payload)
            self.assertEqual(rejected["push_revoked_registration_id"], "reg-original")
            self.assertEqual(rejected["push_revoked_categories"], ["ask_dj"])
            self.assertFalse(rejected["push_registered"])

        asyncio.run(scenario())

    def test_stale_push_write_cannot_overwrite_the_current_registration_receipt(self):
        device = "djconnect-ios-ABCDEFGHIJKL"
        payload = {"device_id": device, "client_type": "ios", "push_environment": "sandbox",
                   "push_token": "a" * 64, "categories": ["ask_dj"]}
        for operation in (self.push.async_register, self.push.async_unregister):
            with self.subTest(operation=operation.__name__):
                runtime = self._runtime()
                runtime.entry.data.update(device_id=device, client_type="ios")
                self.push._remember_status(runtime, device, "ios", registered=True,
                                           environment="production", registration_id="reg-original")

                class LateResponse(FakeResponse):
                    async def json(response):
                        self.push._remember_status(runtime, device, "ios", registered=True,
                                                   environment="production", registration_id="reg-current")
                        return await super().json()

                session = FakeSession()
                session.response = LateResponse(data={"success": True, "id": "reg-original"})
                hass = types.SimpleNamespace(session=session, data={"djconnect": {"entry-1": runtime}})
                result = asyncio.run(operation(hass, runtime, user_id=None, payload=payload))
                self.assertEqual(result, {"success": False, "error": "push_registration_scope_changed"})
                self.assertEqual(self.push._status_for(runtime, device, "ios"), {
                    "push_registered": True, "push_environment": "production", "last_push_error": None,
                    "registration_id": "reg-current",
                })

    def test_paired_push_registration_requires_the_relay_receipt(self):
        device = "djconnect-ios-ABCDEFGHIJKL"
        runtime = self._runtime()
        runtime.entry.data.update(device_id=device, client_type="ios")
        hass = types.SimpleNamespace(session=FakeSession(), data={"djconnect": {"entry-1": runtime}})
        result = asyncio.run(self.push.async_register(hass, runtime, user_id=None, payload={
            "device_id": device, "client_type": "ios", "push_environment": "sandbox",
            "push_token": "a" * 64, "categories": ["ask_dj"],
        }))
        self.assertFalse(result["push_registered"])
        self.assertEqual(result["last_push_error"], "push_registration_receipt_required")

    def test_disabled_without_relay_config_does_not_raise(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime(token=None)

        result = asyncio.run(
            self.push.async_send_event(
                hass,
                runtime,
                user_id="user-1",
                event_type="ask_dj_response",
                history_revision=1,
                source_device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
                explicit_user_request=True,
            )
        )

        self.assertFalse(result["success"])
        self.assertFalse(result["push_supported"])
        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["errors"], 1)
        self.assertTrue(result["disabled"])
        self.assertEqual(result["error"], "missing_bootstrap_proof")
        self.assertEqual(result["last_push_error"], "missing_bootstrap_proof")
        self.assertEqual(
            runtime.push_status["djconnect-ios-ABCDEFGHIJKL|ios"]["last_push_error"],
            "missing_bootstrap_proof",
        )
        self.assertEqual(hass.session.calls, [])

    def test_ha_install_id_is_persisted_without_install_token(self) -> None:
        entry = types.SimpleNamespace(entry_id="entry-1", data={}, options={})
        updates = []
        hass = types.SimpleNamespace(config_entries=types.SimpleNamespace())

        def update_entry(target, **kwargs):
            updates.append(kwargs["options"])
            target.options = kwargs["options"]

        hass.config_entries.async_update_entry = update_entry
        runtime = types.SimpleNamespace(entry=entry, config={})

        first = self.central_api.ensure_ha_install_id(runtime, hass)
        reloaded_runtime = types.SimpleNamespace(entry=entry)
        second = self.central_api.ensure_ha_install_id(reloaded_runtime, hass)

        self.assertTrue(first.startswith("ha_"))
        self.assertEqual(second, first)
        self.assertEqual(entry.options["ha_install_id"], first)
        self.assertEqual(runtime.config["ha_install_id"], first)
        self.assertEqual(updates[-1]["ha_install_id"], first)

    def test_ha_install_id_without_hass_does_not_mutate_read_only_entry_options(self) -> None:
        class ReadOnlyEntry:
            entry_id = "entry-1"
            data = {}

            @property
            def options(self):
                return {}

        runtime = types.SimpleNamespace(entry=ReadOnlyEntry(), config={})

        install_id = self.central_api.ensure_ha_install_id(runtime)

        self.assertTrue(install_id.startswith("ha_"))
        self.assertEqual(runtime.config["ha_install_id"], install_id)

    def test_surface_roles_cannot_overwrite_ordinary_app_registration(self) -> None:
        runtime = self._runtime()
        hass = types.SimpleNamespace(session=FakeSession())
        original = {"device_id": "djconnect-ios-ABCDEF123456", "client_type": "ios",
                    "apns_token": "a" * 64, "push_environment": "production",
                    "app_bundle_id": "dev.djconnect.ios"}
        for role in ("widget", "live_activity_update", "live_activity_start"):
            result = asyncio.run(self.push.async_register(hass, runtime, user_id="synthetic-owner",
                payload={**original, "token_role": role}))
            self.assertFalse(result["success"], role)
        self.assertEqual(hass.session.calls, [])
        accepted = asyncio.run(self.push.async_register(hass, runtime, user_id="synthetic-owner", payload=original))
        self.assertTrue(accepted["success"])
        self.assertEqual(len(hass.session.calls), 1)

    def test_app_moment_registration_binds_owner_incarnation_without_replacing_ask_dj_identity(self):
        from hashlib import sha256
        from custom_components.djconnect.domain.device.models import Device, DevicePairingState
        from custom_components.djconnect.domain.profile.models import Profile
        from custom_components.djconnect.domain.storage import STORE_KEY

        runtime = self._runtime()
        device_id = "djconnect-ios-ABCDEF123456"
        runtime.pairing_device_id = device_id
        profile = Profile("session-profile", "Session owner")
        device = Device(device_id, "ios", linked_profile_id=profile.profile_id,
                        pairing_state=DevicePairingState.PAIRED, binding_generation="a" * 32)
        devices = {device_id: device}
        storage = types.SimpleNamespace(household=types.SimpleNamespace(devices=devices),
            resolver=lambda: types.SimpleNamespace(resolve_bound_device=lambda _: profile))
        hass = types.SimpleNamespace(session=FakeSession(), data={"djconnect": {runtime.entry.entry_id: runtime, STORE_KEY: storage}})
        request = {"device_id": device_id, "client_type": "ios", "apns_token": "a" * 64,
                   "push_environment": "production", "app_bundle_id": "dev.djconnect.ios",
                   "categories": ["ask_dj", "dj_moments_v1"]}
        result = asyncio.run(self.push.async_register(hass, runtime, user_id=None, payload=request))
        self.assertTrue(result["success"])
        sent = hass.session.calls[-1]["json"]
        self.assertEqual(sent["ha_user_hash"], sha256(b"anonymous").hexdigest())
        original = sent["moment_owner_hash"]
        devices[device_id] = Device(device_id, "ios", linked_profile_id=profile.profile_id,
            pairing_state=DevicePairingState.PAIRED, binding_generation="b" * 32)
        self.assertNotEqual(self.push.app_moment_recipient_binding(hass, runtime, device_id, "ios"), original)

    def test_committed_ask_dj_reply_targets_one_background_device_without_replay(self) -> None:
        class TimeoutSession(FakeSession):
            def post(self, url, **kwargs):
                super().post(url, **kwargs)
                raise TimeoutError

        hass = types.SimpleNamespace(session=TimeoutSession())
        runtime = self._runtime()
        kwargs = dict(user_id=None, device_id="djconnect-ios-ABCDEFGHIJKL", client_type="ios",
                      history_revision=12, needs_confirmation=True,
                      client_message_id="E38AA4F3-F86B-4C33-BDBA-A80578C628D7")
        asyncio.run(self.push.async_send_ask_dj_device_event(hass, runtime, **kwargs, is_current=lambda: False))
        self.assertFalse(hass.session.calls)
        runtime.device_status = {"app_state": "active"}
        self.push._remember_client_activity(runtime, kwargs["device_id"], "ios")
        asyncio.run(self.push.async_send_ask_dj_device_event(hass, runtime, **kwargs, is_current=lambda: True))
        self.assertFalse(hass.session.calls)
        runtime.device_status = {"app_state": "background"}
        self.push._remember_client_activity(runtime, kwargs["device_id"], "ios")
        asyncio.run(self.push.async_send_ask_dj_device_event(hass, runtime, **kwargs, is_current=lambda: True))
        self.assertEqual(len(hass.session.calls), 1)
        request = hass.session.calls[0]
        self.assertTrue(request["url"].endswith("/v1/push/event"))
        self.assertEqual(request["json"]["target_device_id"], kwargs["device_id"])
        self.assertEqual(request["json"]["client_types"], ["ios"])
        self.assertEqual(request["json"]["ha_user_hash"], self.push._hash_value(None))
        self.assertEqual(request["json"]["event_type"], "ask_dj_device_confirm")
        self.assertEqual(request["json"]["history_revision"], 12)
        self.assertEqual(request["json"]["client_message_id"], kwargs["client_message_id"].lower())

    def test_ask_dj_push_requires_a_usable_reply_locator_before_any_send(self):
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()
        for platform in ("ios", "macos", "watchos"):
            for locator in (None, "", "legacy-value", "a" * 36):
                with self.subTest(platform=platform, locator=locator):
                    asyncio.run(self.push.async_send_ask_dj_device_event(
                        hass, runtime, user_id=None, device_id=f"djconnect-{platform}-ABCDEFGHIJKL",
                        client_type=platform, history_revision=12, client_message_id=locator,
                        needs_confirmation=False, is_current=lambda: self.fail("unusable locator")))
        self.assertFalse(hass.session.calls)

    def test_ask_dj_push_logs_only_bounded_relay_counts(self) -> None:
        for response, expected in (
            ({"matched": 1, "delivered": 1, "failed": 0}, "matched=1 apns_accepted=1 failed=0"),
            ({"matched": 0, "delivered": 0, "failed": 0}, "matched=0 apns_accepted=0 failed=0"),
            ({"matched": 0, "delivered": 1, "failed": 0}, "state=unknown provider_status=None"),
            ({"matched": "unexpected-value", "delivered": True, "failed": 2},
             "matched=None apns_accepted=None failed=None"),
        ):
            with self.subTest(expected=expected):
                session = FakeSession()
                session.response = FakeResponse(data={"ok": True, **response})
                with self.assertLogs("custom_components.djconnect.push", "DEBUG") as logs:
                    asyncio.run(self.push.async_send_ask_dj_device_event(
                        types.SimpleNamespace(session=session), self._runtime(),
                        user_id="test-owner", device_id="djconnect-ios-ABCDEFGHIJKL",
                        client_type="ios", history_revision=12,
                        client_message_id="E38AA4F3-F86B-4C33-BDBA-A80578C628D7",
                        needs_confirmation=False, is_current=lambda: True,
                    ))
                self.assertEqual(len(session.calls), 1)
                self.assertIn("channel=ask_dj route=relay_ios", logs.output[-1])
                self.assertNotIn("state=provider_accepted", logs.output[-1])
                self.assertIn(expected, logs.output[-1])
                for private_value in ("test-owner", "djconnect-ios-ABCDEFGHIJKL", "unexpected-value"):
                    self.assertNotIn(private_value, "\n".join(logs.output))

    def test_private_ask_dj_push_has_original_locator_and_no_history_or_content(self):
        import time

        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()
        device = "djconnect-ios-ABCDEFGHIJKL"
        runtime.device_status = {"app_state": "background"}
        self.push._remember_client_activity(runtime, device, "ios")
        expiry = int(time.time()) + 60
        kwargs = dict(user_id=None, device_id=device, client_type="ios", history_revision=None,
                      needs_confirmation=False, is_current=lambda: True,
                      client_message_id="E38AA4F3-F86B-4C33-BDBA-A80578C628D7",
                      private_reply_expires_at=expiry)
        for invalid in ({"client_message_id": "invalid"}, {"history_revision": 1},
                        {"private_reply_expires_at": expiry - 120}, {"needs_confirmation": True}):
            asyncio.run(self.push.async_send_ask_dj_device_event(hass, runtime, **{**kwargs, **invalid}))
        self.assertFalse(hass.session.calls)
        asyncio.run(self.push.async_send_ask_dj_device_event(hass, runtime, **kwargs))
        self.assertEqual(len(hass.session.calls), 1)
        self.assertEqual(hass.session.calls[0]["json"], {
            "ha_install_id": self.push.ensure_ha_install_id(runtime),
            "ha_user_hash": self.push._hash_value(None),
            "event_type": "ask_dj_private_device_response", "client_types": ["ios"],
            "client_message_id": kwargs["client_message_id"].lower(), "target_device_id": device,
            "private_reply_expires_at": expiry,
        })

    def test_register_bootstraps_install_token_with_pairing_proof(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession(), config_entries=types.SimpleNamespace())
        hass.config_entries.async_update_entry = lambda entry, **kwargs: setattr(entry, "options", kwargs["options"])
        hass.session.response = FakeResponse(data={"success": True, "install_token": "djci_created_token"})
        runtime = self._runtime(token=None)

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-ios-ABCDEFGHIJKL",
                    "client_type": "ios",
                    "push_token": "token-secret-value",
                    "push_environment": "sandbox",
                    "bootstrap_proof": "djcboot_registration_proof",
                },
            )
        )

        self.assertTrue(result["success"])
        self.assertEqual(len(hass.session.calls), 2)
        bootstrap_call = hass.session.calls[0]
        register_call = hass.session.calls[1]
        self.assertEqual(bootstrap_call["url"], "https://api.djconnect.dev/v1/install/token")
        self.assertNotIn("Authorization", bootstrap_call["headers"])
        self.assertEqual(bootstrap_call["json"]["bootstrap_proof"], "djcboot_registration_proof")
        self.assertEqual(bootstrap_call["json"]["device_id"], "djconnect-ios-ABCDEFGHIJKL")
        self.assertEqual(bootstrap_call["json"]["client_type"], "ios")
        self.assertNotIn("push_token", bootstrap_call["json"])
        self.assertNotIn("apns_token", bootstrap_call["json"])
        self.assertEqual(register_call["url"], "https://api.djconnect.dev/v1/push/register")
        self.assertEqual(register_call["headers"]["Authorization"], "Bearer djci_created_token")
        self.assertNotIn("bootstrap_proof", register_call["json"])
        self.assertNotIn("central_api_bootstrap_proof", runtime.entry.options)

    def test_bootstrap_without_trusted_proof_returns_unavailable(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession(), config_entries=types.SimpleNamespace())
        runtime = self._runtime(token=None)

        bootstrap = asyncio.run(
            self.push.async_bootstrap(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_environment": "sandbox",
                    "app_bundle_id": "dev.djconnect.mac",
                    "app_version": "3.2.37",
                    "locale": "nl-NL",
                },
            )
        )

        self.assertFalse(bootstrap["success"])
        self.assertTrue(bootstrap["push_supported"])
        self.assertFalse(bootstrap["push_registered"])
        self.assertEqual(bootstrap["push_environment"], "sandbox")
        self.assertEqual(bootstrap["error"], "bootstrap_proof_unavailable")
        self.assertNotIn("bootstrap_proof", bootstrap)
        self.assertEqual(hass.session.calls, [])

    def test_bootstrap_does_not_return_stored_central_issued_macos_proof(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession(), config_entries=types.SimpleNamespace())
        hass.config_entries.async_update_entry = lambda entry, **kwargs: setattr(entry, "options", kwargs["options"])
        runtime = self._runtime(token=None)
        runtime.device_status = {
            "device_id": "djconnect-macos-ABCDEFGHIJKL",
            "client_type": "macos",
            "central_api_bootstrap_proof": "djcboot_central_issued_proof",
            "central_api_bootstrap_proof_expires_at": "2099-07-08T12:10:00Z",
        }

        bootstrap = asyncio.run(
            self.push.async_bootstrap(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_environment": "sandbox",
                    "app_bundle_id": "dev.djconnect.mac",
                    "app_version": "3.2.37",
                    "locale": "nl-NL",
                },
            )
        )

        self.assertFalse(bootstrap["success"])
        self.assertTrue(bootstrap["push_supported"])
        self.assertFalse(bootstrap["push_registered"])
        self.assertEqual(bootstrap["push_environment"], "sandbox")
        self.assertEqual(bootstrap["error"], "bootstrap_proof_unavailable")
        self.assertNotIn("bootstrap_proof", bootstrap)
        self.assertNotIn("bootstrap_proof_expires_at", bootstrap)
        self.assertEqual(runtime.device_status["device_id"], "djconnect-macos-ABCDEFGHIJKL")
        self.assertEqual(runtime.device_status["client_type"], "macos")

        hass.session.response = FakeResponse(data={"success": True, "install_token": "djci_created_token"})
        register = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_token": "token-secret-value",
                    "push_environment": "sandbox",
                    "bootstrap_proof": "djcboot_central_issued_proof",
                },
            )
        )

        self.assertTrue(register["success"])
        self.assertEqual(hass.session.calls[0]["url"], "https://api.djconnect.dev/v1/install/token")
        self.assertEqual(
            hass.session.calls[0]["json"]["bootstrap_proof"],
            "djcboot_central_issued_proof",
        )
        self.assertEqual(hass.session.calls[0]["json"]["device_id"], "djconnect-macos-ABCDEFGHIJKL")
        self.assertEqual(hass.session.calls[0]["json"]["client_type"], "macos")
        self.assertEqual(hass.session.calls[1]["url"], "https://api.djconnect.dev/v1/push/register")
        self.assertNotIn("bootstrap_proof", hass.session.calls[1]["json"])

    def test_stored_bootstrap_proof_is_not_used_for_token_exchange(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime(token=None)
        runtime.device_status = {
            "device_id": "djconnect-macos-ABCDEFGHIJKL",
            "client_type": "macos",
            "central_api_bootstrap_proof": "djcboot_old",
            "central_api_bootstrap_proof_expires_at": "2020-01-01T00:00:00Z",
        }

        result = asyncio.run(self.central_api.async_ensure_install_token(hass, runtime))

        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "missing_bootstrap_proof")
        self.assertEqual(hass.session.calls, [])

    def test_register_forwards_to_relay_without_local_storage(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-ios-ABCDEFGHIJKL",
                    "client_type": "ios",
                    "push_token": "token-secret-value",
                    "push_environment": "production",
                    "app_bundle_id": "dev.djconnect.ios",
                    "app_version": "3.1.68",
                    "locale": "nl-NL",
                    "notification_categories": ["ask_dj_response", "playback_change"],
                },
            )
        )

        self.assertTrue(result["success"])
        call = hass.session.calls[0]
        self.assertEqual(call["url"], "https://api.djconnect.dev/v1/push/register")
        self.assertEqual(call["headers"]["Authorization"], "Bearer djci_test_install_token")
        self.assertEqual(call["json"]["device_id"], "djconnect-ios-ABCDEFGHIJKL")
        self.assertEqual(call["json"]["apns_token"], "token-secret-value")
        self.assertEqual(call["json"]["apns_environment"], "production")
        self.assertEqual(call["json"]["ha_install_id"], "ha-install-1")
        self.assertNotEqual(call["json"]["ha_user_hash"], "user-1")
        self.assertFalse(hasattr(self.push, "APNsClient"))
        self.assertFalse(hasattr(self.push, "PushRegistrationManager"))

    def test_register_normalizes_macos_development_environment_for_relay(self) -> None:
        const = importlib.import_module("custom_components.djconnect.const")
        hass = types.SimpleNamespace(session=FakeSession(), config_entries=types.SimpleNamespace())
        hass.config_entries.async_update_entry = lambda entry, **kwargs: setattr(entry, "data", kwargs["data"])
        hass.session.response = FakeResponse(data={"success": True, "push_environment": "production"})
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_token": "macos-token-secret-value",
                    "push_environment": "development",
                    "app_bundle_id": "dev.djconnect.macos",
                    "app_version": "3.2.18",
                    "locale": "nl-NL",
                },
            )
        )

        self.assertTrue(result["success"])
        self.assertTrue(result["push_registered"])
        self.assertEqual(result["push_environment"], "development")
        self.assertEqual(hass.session.calls[0]["json"]["apns_environment"], "sandbox")
        status = runtime.push_status["djconnect-macos-ABCDEFGHIJKL|macos"]
        self.assertTrue(status["push_registered"])
        self.assertEqual(status["push_environment"], "development")
        persisted = runtime.entry.data[const.CONF_LAST_PUSH_STATUS]
        self.assertTrue(persisted["djconnect-macos-ABCDEFGHIJKL|macos"]["push_registered"])
        self.assertNotIn("push_token", str(persisted))
        self.assertNotIn("djci_test_install_token", str(persisted))

    def test_register_accepts_develop_environment_alias(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_token": "macos-token-secret-value",
                    "push_environment": "develop",
                },
            )
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["push_environment"], "development")
        self.assertEqual(hass.session.calls[0]["json"]["apns_environment"], "sandbox")

    def test_register_ignores_stored_proof_and_requires_incoming_proof(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession(), config_entries=types.SimpleNamespace())
        hass.config_entries.async_update_entry = lambda entry, **kwargs: setattr(entry, "options", kwargs["options"])
        hass.session.response = FakeResponse(data={"success": True, "install_token": "djci_created_token"})
        runtime = self._runtime(token=None)
        runtime.entry.options["central_api_bootstrap_proof"] = "djcboot_stored_macos_proof"
        runtime.device_status = {
            "device_id": "djconnect-ios-OLDIDENTITY1",
            "client_type": "ios",
        }

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_token": "macos-token-secret-value",
                    "push_environment": "development",
                },
            )
        )

        self.assertFalse(result["success"])
        self.assertEqual(result["last_push_error"], "missing_bootstrap_proof")
        self.assertEqual(hass.session.calls, [])
        self.assertEqual(runtime.device_status["device_id"], "djconnect-macos-ABCDEFGHIJKL")
        self.assertEqual(runtime.device_status["client_type"], "macos")

    def test_register_accepts_ios_macos_and_watchos_payloads(self) -> None:
        for client_type, device_id, bundle_id in (
            ("ios", "djconnect-ios-ABCDEFGHIJKL", "dev.djconnect.ios"),
            ("macos", "djconnect-macos-ABCDEFGHIJKL", "dev.djconnect.macos"),
            ("watchos", "djconnect-watchos-ABCDEFGHIJKL", "dev.djconnect.watchkitapp"),
        ):
            with self.subTest(client_type=client_type):
                hass = types.SimpleNamespace(session=FakeSession())
                runtime = self._runtime()

                result = asyncio.run(
                    self.push.async_register(
                        hass,
                        runtime,
                        user_id="user-1",
                        payload={
                            "device_id": device_id,
                            "client_type": client_type,
                            "push_token": f"{client_type}-token-secret-value",
                            "push_environment": "sandbox",
                            "app_bundle_id": bundle_id,
                            "app_version": "3.1.79",
                            "locale": "nl-NL",
                            "notification_categories": ["ask_dj_response", "ask_dj_confirm"],
                        },
                    )
                )

                self.assertTrue(result["success"])
                call = hass.session.calls[0]
                self.assertEqual(call["url"], "https://api.djconnect.dev/v1/push/register")
                self.assertEqual(call["json"]["device_id"], device_id)
                self.assertEqual(call["json"]["client_type"], client_type)
                self.assertEqual(call["json"]["apns_environment"], "sandbox")
                self.assertEqual(call["json"]["app_bundle_id"], bundle_id)
                self.assertEqual(call["json"]["categories"], ["ask_dj"])

    def test_phone_and_mac_push_registration_preserves_explicit_channels(self) -> None:
        for platform, app in (("ios", "dev.djconnect.ios"), ("macos", "dev.djconnect.mac")):
            for categories in (["dj_moments_v1"], ["ask_dj", "dj_moments_v1"], ["ask_dj"], []):
                with self.subTest(platform=platform, categories=categories):
                    hass = types.SimpleNamespace(session=FakeSession())
                    result = asyncio.run(self.push.async_register(
                        hass, self._runtime(), user_id="original-owner",
                        payload={
                            "device_id": f"djconnect-{platform}-ABCDEFGHIJKL",
                            "client_type": platform,
                            "push_token": "app-token-for-test",
                            "push_environment": "development",
                            "app_bundle_id": app,
                            "categories": categories,
                        },
                    ))
                    self.assertTrue(result["success"])
                    self.assertEqual(hass.session.calls[-1]["json"]["categories"], categories)

    def test_private_reply_capability_requires_explicit_ask_dj_channel(self) -> None:
        for platform, bundle in (("ios", "dev.djconnect.ios"), ("macos", "dev.djconnect.mac"),
                                 ("watchos", "dev.djconnect.ios.watchkitapp")):
            for channels in (None, [], ["ask_dj"]):
                with self.subTest(platform=platform, channels=channels):
                    payload = {
                        "device_id": f"djconnect-{platform}-ABCDEFGHIJKL",
                        "client_type": platform,
                        "push_token": "app-token-for-test",
                        "push_environment": "development",
                        "app_bundle_id": bundle,
                        "private_reply_readback": True,
                    }
                    if channels is not None:
                        payload["categories"] = channels
                    hass = types.SimpleNamespace(session=FakeSession())
                    result = asyncio.run(self.push.async_register(
                        hass, self._runtime(), user_id="original-owner", payload=payload,
                    ))
                    self.assertTrue(result["success"])
                    registered = hass.session.calls[-1]["json"]["categories"]
                    self.assertEqual("ask_dj_private_reply_v1" in registered, channels == ["ask_dj"])

    def test_invalid_explicit_app_channels_do_not_reach_the_relay(self) -> None:
        for categories in (None, "ask_dj", ["walkup"], [{"category": "ask_dj"}]):
            with self.subTest(categories=categories):
                hass = types.SimpleNamespace(session=FakeSession())
                result = asyncio.run(self.push.async_register(
                    hass, self._runtime(), user_id="original-owner",
                    payload={
                        "device_id": "djconnect-ios-ABCDEFGHIJKL",
                        "client_type": "ios",
                        "push_token": "app-token-for-test",
                        "push_environment": "development",
                        "app_bundle_id": "dev.djconnect.ios",
                        "categories": categories,
                    },
                ))
                self.assertEqual(result["error"], "invalid_push_registration")
                self.assertFalse(hass.session.calls)

    def test_watch_moment_preference_cannot_be_written_by_token_registration(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()
        watch = {
            "device_id": "djconnect-watchos-ABCDEFGHIJKL",
            "client_type": "watchos",
            "push_token": "watch-token-secret-value",
            "push_environment": "sandbox",
            "app_bundle_id": "dev.djconnect.ios.watch",
            "notification_categories": ["dj_moments_v1"],
        }
        for overrides, expected in (
            ({}, ["ask_dj"]),
            ({"categories": []}, []),
            ({"categories": ["dj_moments_v1"]}, []),
            ({"categories": ["ask_dj", "dj_moments_v1"], "private_reply_readback": True},
             ["ask_dj", "ask_dj_private_reply_v1"]),
        ):
            with self.subTest(overrides=overrides):
                result = asyncio.run(self.push.async_register(
                    hass, runtime, user_id="user-1",
                    payload={**watch, **overrides},
                ))
                self.assertTrue(result["success"])
                outbound = hass.session.calls[-1]["json"]
                self.assertEqual(outbound["ha_install_id"], "ha-install-1")
                self.assertEqual(outbound["apns_token"], watch["push_token"])
                self.assertEqual(outbound["device_id"], overrides.get("device_id", watch["device_id"]))
                self.assertEqual(outbound["categories"], expected)

    def test_watch_moment_registration_timeout_is_not_acknowledged(self) -> None:
        class TimeoutSession(FakeSession):
            def post(self, url, **kwargs):
                super().post(url, **kwargs)
                raise TimeoutError

        hass = types.SimpleNamespace(session=TimeoutSession())
        result = asyncio.run(self.push.async_register(
            hass, self._runtime(), user_id="user-1",
            payload={
                "device_id": "djconnect-watchos-ABCDEFGHIJKL",
                "client_type": "watchos",
                "push_token": "watch-token-secret-value",
                "push_environment": "sandbox",
                "app_bundle_id": "dev.djconnect.ios.watch",
                "categories": [],
            },
        ))
        self.assertEqual(hass.session.calls[-1]["json"]["categories"], [])
        self.assertFalse(result["success"])
        self.assertFalse(result["push_registered"])

    def test_register_rejects_client_type_device_id_mismatch(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-ios-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_token": "token-secret-value",
                    "push_environment": "sandbox",
                },
            )
        )

        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "invalid_push_registration")
        self.assertEqual(hass.session.calls, [])

    def test_register_rejects_invalid_token_or_environment(self) -> None:
        for payload in (
            {
                "device_id": "djconnect-ios-ABCDEFGHIJKL",
                "client_type": "ios",
                "push_token": "<token-secret-value>",
                "push_environment": "sandbox",
            },
            {
                "device_id": "djconnect-ios-ABCDEFGHIJKL",
                "client_type": "ios",
                "push_token": "token secret value",
                "push_environment": "sandbox",
            },
            {
                "device_id": "djconnect-ios-ABCDEFGHIJKL",
                "client_type": "ios",
                "push_token": "token-secret-value",
                "push_environment": "invalid",
            },
            {
                "device_id": "djconnect-ios-ABCDEFGHIJKL",
                "client_type": "ios",
                "push_token": "token-secret-value",
            },
        ):
            with self.subTest(payload=payload):
                hass = types.SimpleNamespace(session=FakeSession())
                runtime = self._runtime()

                result = asyncio.run(
                    self.push.async_register(
                        hass,
                        runtime,
                        user_id="user-1",
                        payload=payload,
                    )
                )

                self.assertFalse(result["success"])
                self.assertEqual(result["error"], "invalid_push_registration")
                self.assertEqual(hass.session.calls, [])

    def test_register_without_install_token_reports_missing_bootstrap_proof(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime(token=None)

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-ios-ABCDEFGHIJKL",
                    "client_type": "ios",
                    "push_token": "token-secret-value",
                    "push_environment": "sandbox",
                },
            )
        )

        self.assertFalse(result["success"])
        self.assertFalse(result["push_registered"])
        self.assertEqual(result["last_push_error"], "missing_bootstrap_proof")
        self.assertEqual(hass.session.calls, [])

    def test_register_missing_bootstrap_proof_keeps_macos_development_as_sandbox(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime(token=None)

        result = asyncio.run(
            self.push.async_register(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-macos-ABCDEFGHIJKL",
                    "client_type": "macos",
                    "push_token": "macos-token-secret-value",
                    "push_environment": "development",
                },
            )
        )

        self.assertFalse(result["success"])
        self.assertFalse(result["push_registered"])
        self.assertEqual(result["push_environment"], "development")
        self.assertEqual(result["last_push_error"], "missing_bootstrap_proof")
        self.assertEqual(
            runtime.push_status["djconnect-macos-ABCDEFGHIJKL|macos"],
            {
                "push_registered": False,
                "push_environment": "development",
                "last_push_error": "missing_bootstrap_proof",
            },
        )
        self.assertEqual(hass.session.calls, [])

    def test_failed_registration_logs_safe_debug_fields(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime(token=None)

        with self.assertLogs("custom_components.djconnect.push", level="INFO") as logs:
            result = asyncio.run(
                self.push.async_register(
                    hass,
                    runtime,
                    user_id="user-1",
                    payload={
                        "device_id": "djconnect-macos-ABCDEFGHIJKL",
                        "client_type": "macos",
                        "push_token": "macos-token-secret-value",
                        "push_environment": "development",
                        "authorization": "<present>",
                        "bootstrap_proof": "proof-secret-value",
                    },
                )
            )

        self.assertFalse(result["success"])
        rendered = "\n".join(logs.output)
        self.assertIn("client_type=macos", rendered)
        self.assertIn("device_id=djconnect-macos-ABCDEFGHIJKL", rendered)
        self.assertIn("push_environment=development", rendered)
        self.assertIn("authorization_present=True", rendered)
        self.assertIn("bootstrap_proof_present=True", rendered)
        self.assertIn("reason=missing_install_token", rendered)
        self.assertNotIn("macos-token-secret-value", rendered)
        self.assertNotIn("proof-secret-value", rendered)

    def test_register_reports_push_relay_unavailable_on_transport_failure(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        async def failing_post(hass_arg, runtime_arg, path, payload):
            raise RuntimeError("boom")

        original = self.push.async_central_post
        self.push.async_central_post = failing_post
        try:
            result = asyncio.run(
                self.push.async_register(
                    hass,
                    runtime,
                    user_id="user-1",
                    payload={
                        "device_id": "djconnect-ios-ABCDEFGHIJKL",
                        "client_type": "ios",
                        "push_token": "token-secret-value",
                        "push_environment": "sandbox",
                    },
                )
            )
        finally:
            self.push.async_central_post = original

        self.assertFalse(result["success"])
        self.assertFalse(result["push_registered"])
        self.assertEqual(result["last_push_error"], "push_relay_unavailable")

    def test_unregister_forwards_to_relay(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_unregister(
                hass,
                runtime,
                user_id="user-1",
                payload={
                    "device_id": "djconnect-watchos-ABCDEFGHIJKL",
                    "client_type": "watchos",
                    "push_token": "watch-token",
                    "push_environment": "production",
                },
            )
        )

        self.assertTrue(result["success"])
        self.assertEqual(hass.session.calls[0]["url"], "https://api.djconnect.dev/v1/push/unregister")
        self.assertFalse(result["push_registered"])

    def test_unregister_accepts_apple_client_request_without_registration_metadata(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()
        body = {
            "device_id": "djconnect-macos-ABCDEFGHIJKL",
            "client_type": "macos",
            "push_token": "synthetic-app-token",
        }

        for invalid in ({"token_role": "widget"}, {"client_type": "ios"}, {"push_token": ""}):
            result = asyncio.run(self.push.async_unregister(hass, runtime, user_id="owner", payload=body | invalid))
            self.assertFalse(result["success"])
        self.assertFalse(hass.session.calls)

        result = asyncio.run(self.push.async_unregister(hass, runtime, user_id="owner", payload=body))

        self.assertTrue(result["success"])
        self.assertFalse(result["push_registered"])
        self.assertEqual(hass.session.calls[0]["json"], {
            "ha_install_id": "ha-install-1",
            "device_id": body["device_id"],
            "client_type": body["client_type"],
            "apns_token": body["push_token"],
        })

    def test_event_payload_contains_no_prompt_response_or_tokens(self) -> None:
        runtime = self._runtime()

        payload = self.push.build_relay_event_payload(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            history_revision=124,
            client_message_id="client-1",
        )
        rendered = str(payload)

        self.assertEqual(payload["event_type"], "ask_dj_confirm")
        self.assertEqual(payload["history_revision"], 124)
        self.assertEqual(payload["open_target"], "ask_dj")
        self.assertEqual(payload["ha_install_id"], "ha-install-1")
        self.assertEqual(payload["client_types"], ["ios", "macos", "watchos"])
        self.assertNotIn("aps", payload)
        self.assertNotIn("raw prompt", rendered)
        self.assertNotIn("assistant response", rendered)
        self.assertNotIn("spotify_refresh_token", rendered)
        self.assertNotIn("push_token", rendered)

    def test_event_without_optional_sync_fields_is_valid(self) -> None:
        runtime = self._runtime()

        payload = self.push.build_relay_event_payload(
            runtime,
            user_id=None,
            event_type="ask_dj_response",
        )

        self.assertEqual(payload["event_type"], "ask_dj_response")
        self.assertNotIn("history_revision", payload)
        self.assertNotIn("client_message_id", payload)

    def test_event_payload_includes_only_safe_announcement_hints(self) -> None:
        runtime = self._runtime()

        payload = self.push.build_relay_event_payload(
            runtime,
            user_id="user-1",
            event_type="ask_dj_response",
            history_revision=125,
            client_message_id="client-2",
            announcement={
                "delivery": "both",
                "audio_url": "https://ha.local/api/djconnect/v1/tts/secret.mp3",
                "audio_available": True,
                "speaker_delivery": "attempted",
                "text": "private generated response",
                "prompt": "raw prompt",
                "token": "secret-token",
            },
        )

        self.assertEqual(
            payload["announcement"],
            {
                "delivery": "both",
                "audio_available": True,
                "speaker_delivery": "attempted",
            },
        )
        rendered = str(payload)
        self.assertNotIn("audio_url", rendered)
        self.assertNotIn("secret.mp3", rendered)
        self.assertNotIn("private generated response", rendered)
        self.assertNotIn("raw prompt", rendered)
        self.assertNotIn("secret-token", rendered)

    def test_event_payload_drops_invalid_announcement_delivery(self) -> None:
        runtime = self._runtime()

        payload = self.push.build_relay_event_payload(
            runtime,
            user_id="user-1",
            event_type="ask_dj_response",
            announcement={"delivery": "spotify_ducking", "audio_available": True},
        )

        self.assertNotIn("announcement", payload)

    def test_music_discovery_ready_payload_targets_discovery_refresh(self) -> None:
        runtime = self._runtime()

        payload = self.push.build_relay_event_payload(
            runtime,
            user_id=None,
            event_type="music_discovery_ready",
        )

        self.assertEqual(payload["event_type"], "music_discovery_ready")
        self.assertEqual(payload["open_target"], "music_discovery")
        self.assertEqual(payload["refresh_target"], "music_discovery")
        self.assertEqual(payload["deeplink"], "djconnect://music-discovery")
        self.assertEqual(payload["body"], "Je nieuwe aanbevelingen staan klaar!")
        self.assertNotIn("ha_user_hash", payload)

    def test_device_test_push_requires_exact_registration_and_provider_acceptance(self) -> None:
        for client, suffix in (("ios", "ABCDEFGHIJKL"), ("ios", "ZYXWVUTSRQPO"),
                               ("macos", "ABCDEFGHIJKL"), ("watchos", "ABCDEFGHIJKL")):
            with self.subTest(client=client, suffix=suffix):
                runtime = self._runtime()
                device = f"djconnect-{client}-{suffix}"
                runtime.entry.data.update(device_id=device, client_type=client)
                runtime.push_status = {f"{device}|{client}": {
                    "registration_id": "test-receipt", "push_registered": True,
                }}
                hass = types.SimpleNamespace(session=FakeSession(), data={"djconnect": {"entry-1": runtime}})
                args = dict(user_id=None, event_type="test_push",
                            source_device_id=device, client_type=client, explicit_user_request=True)

                def press(**overrides):
                    runtime.push_rate_limits = {}
                    return asyncio.run(self.push.async_send_event(hass, runtime, **(args | overrides)))

                self.assertEqual(self.push.build_relay_event_payload(
                    runtime, user_id=None, event_type="test_push"), {})
                self.assertEqual(press(explicit_user_request=False)["sent"], 0)
                self.assertEqual(press(source_device_id=f"djconnect-{client}-123456789012")["sent"], 0)
                self.assertEqual(hass.session.calls, [])
                self.assertEqual(press()["error"], "test_push_delivery_unknown")

                hass.session.response = FakeResponse(status=503)
                self.assertEqual(press()["sent"], 0)
                self.assertEqual(len(hass.session.calls), 2)  # No retry on uncertainty.
                hass.session.response = FakeResponse(data={"ok": True, "state": "recipient_unavailable"})
                self.assertEqual(press()["error"], "test_push_recipient_unavailable")
                hass.session.response = FakeResponse(data={"ok": True, "state": "accepted"})
                result = press()
                self.assertTrue(result["success"])
                self.assertTrue(result["provider_accepted"])
                self.assertEqual(result["sent"], 1)
                self.assertEqual(asyncio.run(self.push.async_send_event(hass, runtime, **args))["error"], "rate_limited")
                request = hass.session.calls[-1]
                self.assertEqual(request["url"], "https://api.djconnect.dev/v1/push/test")
                self.assertEqual(request["json"], {
                    "ha_install_id": "ha-install-1", "device_id": device, "client_type": client,
                    "registration_id": "test-receipt",
                })

    def test_mac_test_push_preserves_acceptance_during_device_status_write(self):
        self._assert_mac_test_push_during_status_write(replace_receipt=False)

    def test_mac_test_push_does_not_apply_acceptance_to_a_replaced_receipt(self):
        self._assert_mac_test_push_during_status_write(replace_receipt=True)

    def _assert_mac_test_push_during_status_write(self, *, replace_receipt):
        const = importlib.import_module("custom_components.djconnect.const")
        runtime = self._runtime()
        device = "djconnect-macos-ABCDEFGHIJKL"
        runtime.entry.data.update(device_id=device, client_type="macos")
        runtime.push_status = {device + "|macos": {"registration_id": "test-receipt", "push_registered": True}}
        session = FakeSession()
        hass = types.SimpleNamespace(session=session, data={"djconnect": {"entry-1": runtime}})

        class StatusWrite(FakeResponse):
            async def json(self):
                runtime.entry.data = {**runtime.entry.data, const.CONF_LAST_DEVICE_STATUS: {"online": True}}
                if replace_receipt:
                    runtime.push_status[device + "|macos"] = {
                        "registration_id": "replacement", "push_registered": True,
                    }
                return await super().json()

        session.response = StatusWrite(data={"ok": True, "state": "accepted"})
        result = asyncio.run(self.push.async_send_event(
            hass, runtime, user_id=None, event_type="test_push",
            source_device_id=device, client_type="macos", explicit_user_request=True,
        ))
        if replace_receipt:
            self.assertEqual(result["error"], "test_push_delivery_unknown")
        else:
            self.assertTrue(result.get("provider_accepted"))
        self.assertEqual(len(session.calls), 1)

    def test_mac_discovery_error_cannot_erase_registered_push_state(self):
        runtime = self._runtime()
        device = "djconnect-macos-ABCDEFGHIJKL"
        runtime.entry.data.update(device_id=device, client_type="macos")
        status = {"registration_id": "test-receipt", "push_registered": True, "push_environment": "sandbox"}
        runtime.push_status = {device + "|macos": status}
        session = FakeSession()
        session.response = FakeResponse(status=400, data={"error": "invalid_event_type"})
        hass = types.SimpleNamespace(session=session, data={"djconnect": {"entry-1": runtime}})

        result = asyncio.run(self.push.async_send_event(
            hass, runtime, user_id=None, event_type="music_discovery_ready",
            source_device_id=device, client_type="macos",
        ))
        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["error"], "invalid_event_type")
        self.assertIs(runtime.push_status[device + "|macos"], status)

    def test_registration_keeps_test_permission_independent_of_other_channels(self) -> None:
        runtime = self._runtime()
        payload = {"device_id": "djconnect-watchos-ABCDEFGHIJKL", "client_type": "watchos",
                   "push_environment": "sandbox", "push_token": "a" * 64, "categories": []}
        self.assertEqual(self.push._registration_payload(runtime, user_id=None, payload=payload)["categories"], [])
        payload["test_push_authorized"] = True
        self.assertEqual(self.push._registration_payload(runtime, user_id=None, payload=payload)["categories"],
                         ["test_push_v1"])

    def test_status_uses_runtime_flag_not_token_store(self) -> None:
        runtime = self._runtime()
        self.push._remember_status(
            runtime,
            "djconnect-ios-ABCDEFGHIJKL",
            "ios",
            registered=True,
            environment="sandbox",
            error=None,
        )

        status = asyncio.run(
            self.push.async_status(
                types.SimpleNamespace(),
                runtime,
                user_id="user-1",
                device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
            )
        )

        self.assertTrue(status["push_supported"])
        self.assertTrue(status["push_registered"])
        self.assertEqual(status["push_environment"], "sandbox")

    def test_non_pushable_events_are_default_disabled(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        for event_type in ("track_change", "playback_change", "queue_change", "volume_change", "mood_change", "idle_suggestion"):
            result = asyncio.run(
                self.push.async_send_event(
                    hass,
                    runtime,
                    user_id="user-1",
                    event_type=event_type,
                    source_device_id="djconnect-ios-ABCDEFGHIJKL",
                    client_type="ios",
                    explicit_user_request=True,
                )
            )
            self.assertEqual(result["sent"], 0)
            self.assertEqual(result["suppressed"], "event_not_pushable")
        self.assertEqual(hass.session.calls, [])

    def test_music_discovery_ready_posts_generic_refresh_payload(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()
        hass.session.response = FakeResponse(data={"ok": True, "matched": 1, "delivered": 1, "failed": 0})

        result = asyncio.run(
            self.push.async_send_event(
                hass,
                runtime,
                user_id=None,
                event_type="music_discovery_ready",
                source_device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
            )
        )

        self.assertEqual(result["sent"], 1)
        payload = hass.session.calls[0]["json"]
        self.assertEqual(payload["event_type"], "music_discovery_ready")
        self.assertEqual(payload["open_target"], "music_discovery")
        self.assertEqual(payload["refresh_target"], "music_discovery")
        self.assertEqual(payload["body"], "Je nieuwe aanbevelingen staan klaar!")
        self.assertNotIn("aps", payload)
        self.assertNotIn("source_device_id", payload)
        self.assertNotIn("client_type", payload)

    def test_ask_dj_response_requires_explicit_user_request(self) -> None:
        hass = types.SimpleNamespace(session=FakeSession())
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_send_event(
                hass,
                runtime,
                user_id="user-1",
                event_type="ask_dj_response",
                source_device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
            )
        )

        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["suppressed"], "not_explicit_user_request")
        self.assertEqual(hass.session.calls, [])

    def test_explicit_ask_dj_response_posts_generic_payload(self) -> None:
        const = importlib.import_module("custom_components.djconnect.const")
        hass = types.SimpleNamespace(session=FakeSession(), config_entries=types.SimpleNamespace())
        hass.config_entries.async_update_entry = lambda entry, **kwargs: setattr(entry, "data", kwargs["data"])
        runtime = self._runtime()

        result = asyncio.run(
            self.push.async_send_event(
                hass,
                runtime,
                user_id="user-1",
                event_type="ask_dj_response",
                history_revision=123,
                client_message_id="client-1",
                source_device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
                explicit_user_request=True,
            )
        )

        self.assertEqual(result["sent"], 1)
        payload = hass.session.calls[0]["json"]
        self.assertEqual(payload["event_type"], "ask_dj_response")
        self.assertEqual(payload["open_target"], "ask_dj")
        self.assertEqual(payload["history_revision"], 123)
        self.assertEqual(payload["ha_install_id"], "ha-install-1")
        self.assertEqual(hass.session.calls[0]["headers"]["Authorization"], "Bearer djci_test_install_token")
        self.assertNotIn("aps", payload)
        self.assertNotIn("source_device_id", payload)
        self.assertNotIn("client_type", payload)
        persisted = runtime.entry.data[const.CONF_LAST_PUSH_STATUS]
        self.assertTrue(persisted["djconnect-ios-ABCDEFGHIJKL|ios"]["push_registered"])

    def test_rate_limit_blocks_frequent_pushes(self) -> None:
        runtime = self._runtime()

        first = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_response",
            source_device_id="djconnect-ios-ABCDEFGHIJKL",
            client_type="ios",
            explicit_user_request=True,
            now=1000,
        )
        second = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_response",
            source_device_id="djconnect-ios-ABCDEFGHIJKL",
            client_type="ios",
            explicit_user_request=True,
            now=1020,
        )

        self.assertTrue(first["send"])
        self.assertFalse(second["send"])
        self.assertEqual(second["reason"], "rate_limited")

    def test_missing_bootstrap_proof_is_reported_before_rate_limit(self) -> None:
        runtime = self._runtime(token=None)

        first = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            source_device_id="djconnect-macos-ABCDEFGHIJKL",
            client_type="macos",
            explicit_user_request=True,
            now=1000,
        )
        second = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            source_device_id="djconnect-macos-ABCDEFGHIJKL",
            client_type="macos",
            explicit_user_request=True,
            now=1001,
        )

        self.assertFalse(first["send"])
        self.assertEqual(first["reason"], "missing_bootstrap_proof")
        self.assertFalse(second["send"])
        self.assertEqual(second["reason"], "missing_bootstrap_proof")

    def test_dry_run_decision_does_not_consume_rate_limit(self) -> None:
        runtime = self._runtime()

        dry_run = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            source_device_id="djconnect-macos-ABCDEFGHIJKL",
            client_type="macos",
            explicit_user_request=True,
            consume_rate_limit=False,
            now=1000,
        )
        send = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            source_device_id="djconnect-macos-ABCDEFGHIJKL",
            client_type="macos",
            explicit_user_request=True,
            now=1001,
        )

        self.assertTrue(dry_run["send"])
        self.assertTrue(send["send"])

    def test_send_true_preflight_does_not_rate_limit_real_send(self) -> None:
        runtime = self._runtime()

        preflight = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            source_device_id="djconnect-macos-ABCDEFGHIJKL",
            client_type="macos",
            explicit_user_request=True,
            consume_rate_limit=False,
            now=1000,
        )
        real_send = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_confirm",
            source_device_id="djconnect-macos-ABCDEFGHIJKL",
            client_type="macos",
            explicit_user_request=True,
            now=1000,
        )

        self.assertTrue(preflight["send"])
        self.assertTrue(real_send["send"])

    def test_rate_limit_blocks_more_than_five_in_ten_minutes(self) -> None:
        runtime = self._runtime()
        decisions = [
            self.push.should_send_push(
                runtime,
                user_id="user-1",
                event_type="ask_dj_confirm",
                source_device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
                now=1000 + index * 31,
            )
            for index in range(6)
        ]

        self.assertTrue(all(item["send"] for item in decisions[:5]))
        self.assertFalse(decisions[5]["send"])
        self.assertEqual(decisions[5]["reason"], "rate_limited")

    def test_foreground_recent_active_client_suppresses_push(self) -> None:
        runtime = types.SimpleNamespace(
            entry=types.SimpleNamespace(
                entry_id="entry-1",
                data={},
                options={
                    "api_base_url": "https://api.djconnect.dev",
                    "ha_install_id": "ha-install-1",
                    "djconnect_install_token": "djci_test_install_token",
                },
            ),
            device_status={
                "device_id": "djconnect-ios-ABCDEFGHIJKL",
                "client_type": "ios",
                "app_state": "active",
            },
        )

        asyncio.run(
            self.push.async_status(
                types.SimpleNamespace(),
                runtime,
                user_id="user-1",
                device_id="djconnect-ios-ABCDEFGHIJKL",
                client_type="ios",
            )
        )
        decision = self.push.should_send_push(
            runtime,
            user_id="user-1",
            event_type="ask_dj_response",
            source_device_id="djconnect-ios-ABCDEFGHIJKL",
            client_type="ios",
            explicit_user_request=True,
            now=self.push._now_monotonic(),
        )

        self.assertFalse(decision["send"])
        self.assertEqual(decision["reason"], "client_recently_active")


if __name__ == "__main__":
    unittest.main()
