"""Private project composition through stock Core HTTP routes and real pair storage."""
import json
from unittest.mock import patch

# isort: off
from tests import watch_stock_relay_runtime_cases as stock
from custom_components.djconnect.const import CONF_DJCONNECT_INSTALL_TOKEN
from custom_components.djconnect.native_installation_runtime import create_installation_service
from custom_components.djconnect.native_pair_enrollment import KEY
from custom_components.djconnect.watch_moment_machine_assembly import (
    ProtectedWatchCustody,
    bind_project_watch_moments,
)
from custom_components.djconnect.watch_moment_machine_https import HTTPSBoundWatchRPC, MACHINE_PATH
from custom_components.djconnect.watch_moment_runtime import PROTECTED_WATCH_RELAY
# isort: on

_ENDPOINT = "https://watch-project-bridge.example" + MACHINE_PATH
_INSTALL_TOKEN = "djci_" + "Z" * 43


class _Project(ProtectedWatchCustody):
    def __init__(self, rpc):
        self.rpc = rpc
        self.signatures = 0

    def capture(self, scope):
        return self.rpc.machine if scope == self.rpc.test.scope else None

    def current(self, scope, machine):
        return scope == self.rpc.test.scope and self.rpc.current(machine)

    async def sign(self, scope, machine, transcript, guard):
        assert self.current(scope, machine)
        self.signatures += 1
        return await self.rpc.sign_machine(self.rpc.machine, transcript, guard)

    def owner(self, snapshot):
        return self.rpc.owner(snapshot)

    async def deny(self, scope, off_intent):
        return False


class WatchProjectAssemblyTests(stock.fixture.WatchMomentProtectedAssemblyTests):
    install_stock = stock.StockRelayRuntimeTests.install_stock

    def configure(self):
        self.install_stock()
        service = create_installation_service(self.hass)
        self.domain[KEY] = service
        self.watch_entry.options[CONF_DJCONNECT_INSTALL_TOKEN] = _INSTALL_TOKEN
        data = json.loads(self.path.read_text())
        for row in data["data"]["entries"]:
            if row["entry_id"] == self.watch_entry.entry_id:
                row["options"] = dict(self.watch_entry.options)
        self.path.write_text(json.dumps(data))
        self.project = _Project(self.rpc)
        self.pin_bytes = stock._spki(self.rpc.owner_key)

    def bind(self, **overrides):
        inputs = {"project": self.project, "endpoint": _ENDPOINT, "owner_snapshot_spki": self.pin_bytes}
        return bind_project_watch_moments(self.hass, **(inputs | overrides))

    async def _exchange(self, action, proof, wire, guard):
        assert _INSTALL_TOKEN not in proof and _INSTALL_TOKEN not in wire
        method = (self.rpc.watch_owner_snapshot if action == "owner_snapshot" else self.rpc.watch_enrollment)
        return (await method(proof, wire, guard) if action == "owner_snapshot"
                else await method(proof, action, wire, guard))

    async def test_unprovisioned_assembly_no_transport(self):
        self.configure()
        for denied in ({"project": None}, {"endpoint": None}, {"endpoint": _ENDPOINT + "?ha=x"},
                       {"owner_snapshot_spki": b"x"}):
            self.assertIsNone(self.bind(**denied))
            self.assertNotIn(PROTECTED_WATCH_RELAY, self.domain)
        self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0], 403)
        self.assertEqual(self.project.signatures, 0)

    async def test_stock_route_uses_durable_existing_custody_and_bound_signer(self):
        self.configure()
        bridge = self.bind()
        self.assertIsNotNone(bridge)
        self.assertIsNone(self.bind())
        async def exchange(binding, *args):
            return await self._exchange(*args)
        with patch.object(HTTPSBoundWatchRPC, "_exchange", exchange):
            self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0], 200)
            self.assertEqual(self.rpc.proofs, ["owner_snapshot", "native_challenge"])
            self.assertEqual(self.project.signatures, 2)

            # Loss of the persisted token while loaded config remains unchanged
            # must fail before any key use or further HTTP action.
            data = json.loads(self.path.read_text())
            for row in data["data"]["entries"]:
                row["options"].pop(CONF_DJCONNECT_INSTALL_TOKEN, None)
            self.path.write_text(json.dumps(data))
            self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0], 503)
            self.assertEqual(self.project.signatures, 2)

    async def test_ordinary_credential_cannot_replace_missing_machine(self):
        self.configure()
        self.rpc.live = False
        self.assertIsNotNone(self.bind())
        self.assertEqual((await self.key_http("challenge", self.challenge_fields()))[0], 403)
        self.assertEqual(self.project.signatures, 0)
