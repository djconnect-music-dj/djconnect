"""Cross-installation push isolation with real Core registries and one fake relay."""
import base64
from dataclasses import replace
import json
import unittest

from tests import test_surface_push_registry as fixture
from custom_components.djconnect.surface_push_contract import SurfacePushError
from custom_components.djconnect.surface_push_wire import canonical


class DualHAWidgetPushTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_client_and_relay_keep_ha_binding_and_apple_realm_independent(self):
        for realm in ("sandbox", "production"):
            with self.subTest(realm=realm):
                await self.verify_realm(realm)

    async def verify_realm(self, realm):
        first, second = fixture.SurfaceRegistryTests(), fixture.SurfaceRegistryTests()
        installations = (first, second)
        received = []
        receipts = {}
        for index, ha in enumerate(installations):
            await ha.asyncSetUp()
            self.addAsyncCleanup(ha.registry.close)
            policy = json.loads(ha.purpose.policy_json)
            policy["apns_environment"] = realm
            ha.purpose = replace(
                ha.purpose,
                bearer="djcs_" + base64.urlsafe_b64encode(bytes([index]) * 32).decode().rstrip("="),
                binding_id=str(3 + index) * 64,
                owner_binding=str(1 + index) * 64,
                scope_digest=("d", "e")[index] * 64,
                policy_json=canonical(policy),
            )
            ha.admission = replace(ha.admission, binding=ha.purpose.binding_id,
                                   owner=ha.purpose.owner_binding, purpose=ha.purpose)

        async def shared_relay(action, request, admission):
            # Real purpose checks run before recording any synthetic provider call.
            admission.purpose.authorize(action, request)
            received.append((admission.purpose.origin, admission.binding, action))
            if action == "register":
                self.assertEqual(request["apns_environment"], realm)
                receipts[admission.binding] = request["expires_at_ms"]
                return fixture.SurfaceRegistryTests.ack(action, request)
            self.assertEqual(action, "event")
            result = fixture.SurfaceRegistryTests.ack(
                "register", {**request, "expires_at_ms": receipts[admission.binding]},
            )
            return {**result, "operation_state": "provider_accepted", "provider_status": 200}

        grants = []
        for ha in installations:
            ha.registry.relay = shared_relay
            result = await ha.registry.register(ha.intent(apns_environment=realm), ha.admission)
            self.assertTrue(result["success"])
            grants.append(result["background_read"])
            self.assertEqual(ha.intent().metadata()["platform"], "ios")
        self.assertEqual(first.payload["device_id"], second.payload["device_id"])
        self.assertEqual(first.admission.device, second.admission.device)
        self.assertNotEqual(first.admission.binding, second.admission.binding)
        self.assertNotEqual(grants[0]["registration_id"], grants[1]["registration_id"])

        for index, ha in enumerate(installations):
            grant = grants[index]
            with self.assertRaises(SurfacePushError):
                ha.registry.read(grant["registration_id"], grants[1 - index]["credential"])
            row = ha.registry._entries[grant["registration_id"]]
            with self.assertRaises(SurfacePushError):
                await ha.registry.signal_widget(
                    installations[1 - index].admission, row.coordinate(),
                    operation_id=ha.intent(sequence=2).metadata()["operation_id"],
                )
            outcome = await ha.registry.signal_widget(
                ha.admission, row.coordinate(), operation_id=ha.intent(sequence=2).metadata()["operation_id"],
            )
            self.assertTrue(outcome["provider_accepted"])

        self.assertEqual({origin for origin, _, _ in received}, {"https://api.djconnect.dev"})
        self.assertEqual([action for _, _, action in received], ["register", "register", "event", "event"])
        first.purpose_valid = False
        with self.assertRaises(SurfacePushError):
            first.registry.read(grants[0]["registration_id"], grants[0]["credential"])
        self.assertTrue(second.registry.read(grants[1]["registration_id"], grants[1]["credential"])["success"])
