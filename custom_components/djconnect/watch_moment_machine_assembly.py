"""Private project-to-Core composition. No endpoint, signer or owner defaults."""
from abc import ABC, abstractmethod
from dataclasses import dataclass

from .const import DOMAIN
from .native_installation_runtime import (
    InstallationCredentialCustody,
    _loaded,
    _OriginalCredential,
)
from .native_pair_enrollment import KEY
from .surface_push_contract import SurfacePushError
from .watch_moment_machine_https import HTTPSBoundWatchRPC
from .watch_moment_owner import WatchMomentAuthority, _now_ms, _scope
from .watch_moment_relay_runtime import Machine, bind_stock_watch_relay
from .watch_moment_runtime import PROTECTED_WATCH_RELAY, WATCH_MOMENT_OWNER


class ProtectedWatchCustody(ABC):
    """Project bootstrap supplies an already enrolled, revocable Watch authority.

    None means absent. This port cannot use the ordinary installation bearer,
    Widget keys, Apple App Attest or a freshly generated local replacement.
    """

    @abstractmethod
    def capture(self, scope) -> Machine | None:
        """Resolve the current project-enrolled P-256 credential for the exact scope."""

    @abstractmethod
    def current(self, scope, machine) -> bool:
        """Observe the private credential/generation revocation fence synchronously."""

    @abstractmethod
    async def sign(self, scope, machine, transcript, guard) -> bytes:
        """Sign only with that already enrolled key, rechecking after waits."""

    @abstractmethod
    def owner(self, snapshot) -> WatchMomentAuthority | None:
        """Resolve durable committed preference, signing and at-most-once claim ports."""

    @abstractmethod
    async def deny(self, scope, off_intent) -> bool:
        """Persist OFF to its independent deny journal; no positive authority needed."""


@dataclass(repr=False)
class _Capture:
    pair: object
    captured: tuple
    install: tuple
    machine: Machine


def _same(got, expected):
    return (got is not None and got[:2] == expected[:2] and got[2] is expected[2]
            and got[3] == expected[3] and got[4] is expected[4])


class _BoundProjectWatchRPC(HTTPSBoundWatchRPC):
    def __init__(self, hass, installations, project, endpoint):
        super().__init__(project_bridge_endpoint=endpoint)
        self.hass = hass
        self.installations = installations
        self.project = project
        self.relay = None
        self.captures = {}

    def _installed(self):
        domain = self.hass.data.get(DOMAIN, {})
        return (not self.hass.is_stopping and self.relay is not None
                and domain.get(PROTECTED_WATCH_RELAY) is self.relay
                and domain.get(KEY) is self.installations.service)

    def _current(self, record):
        try:
            if not self._installed() or record.machine.expires_at_ms <= _now_ms():
                return False
            self.installations.selected()
            return (_same(_scope(record.pair), record.captured)
                    and _loaded(record.pair.entry) == record.install
                    and self.project.current(record.captured[0], record.machine) is True)
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    def capture(self, pair, scope):
        if not self._installed() or pair.hass is not self.hass:
            return None
        for key, record in tuple(self.captures.items()):
            if not self._current(record):
                self.captures.pop(key, None)
        try:
            self.installations.selected()
            captured = _scope(pair)
            if captured is None or captured[0] != scope:
                return None
            install = _loaded(pair.entry)
            if install[2] != scope.installation:
                return None
            previous = self.captures.get(scope)
            if previous is not None and _same(captured, previous.captured) and install == previous.install:
                return previous.machine
            machine = self.project.capture(scope)
            if (type(machine) is not Machine or machine.installation != scope.installation
                    or type(machine.expires_at_ms) is not int or len(self.captures) >= 64):
                return None
            # The same immutable machine credential may cover distinct devices;
            # give each exact captured pair its own object identity.
            machine = Machine(machine.installation, machine.credential_id, machine.generation,
                              machine.receiver_audience, machine.expires_at_ms)
            record = _Capture(pair, captured, install, machine)
            if self._current(record):
                self.captures[scope] = record
                return machine
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        return None

    def _record(self, machine):
        return next((row for row in self.captures.values() if row.machine is machine), None)

    def current(self, machine):
        record = self._record(machine)
        return record is not None and self._current(record)

    async def sign_machine(self, machine, transcript, guard):
        record = self._record(machine)

        def current():
            guard()
            if record is None or self._record(machine) is not record or not self._current(record):
                raise PermissionError("watch_relay_machine_unavailable")

        current()
        # This is the existing selected durable config-entry/pair-journal check.
        # It never sends the ordinary bearer or treats it as Watch authorization.
        original = _OriginalCredential(record.pair, record.install, "")
        try:
            await self.installations.current(original)
            current()
            signature = await self.project.sign(record.captured[0], machine, transcript, current)
            current()
            await self.installations.current(original)
        except SurfacePushError:
            raise PermissionError("watch_relay_machine_unavailable") from None
        current()
        return signature

    def owner(self, snapshot):
        record = self.captures.get(snapshot.deployment.scope)
        if record is None or not self._current(record):
            return None
        try:
            owner = self.project.owner(snapshot)
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        return owner if isinstance(owner, WatchMomentAuthority) and self._current(record) else None

    async def persist_off(self, scope, intent):
        def selected():
            return (not self.hass.is_stopping and self.relay is not None
                    and self.hass.data.get(DOMAIN, {}).get(PROTECTED_WATCH_RELAY) is self.relay)

        if not selected() or intent.enabled is not False:
            return False
        try:
            return await self.project.deny(scope, intent) is True and selected()
        except (OSError, RuntimeError, TypeError, ValueError):
            return False


def bind_project_watch_moments(hass, *, project=None, endpoint=None, owner_snapshot_spki=None):
    """Call only from reviewed protected product bootstrap, after stock route mount.

    Nothing reads an HA setting or auto-creates authorities. Absent project
    endpoint/key/custody leaves stock routes mounted and unavailable.
    """
    if (hass.is_stopping or not isinstance(project, ProtectedWatchCustody)
            or type(endpoint) is not str or type(owner_snapshot_spki) is not bytes
            or not 1 <= len(owner_snapshot_spki) <= 256):
        return None
    domain = hass.data.get(DOMAIN, {})
    if WATCH_MOMENT_OWNER not in domain or PROTECTED_WATCH_RELAY in domain:
        return None
    installations = getattr(domain.get(KEY), "_installation", None)
    if not isinstance(installations, InstallationCredentialCustody):
        return None
    try:
        installations.selected()
        binding = _BoundProjectWatchRPC(hass, installations, project, endpoint)
        binding.relay = bind_stock_watch_relay(hass, binding, owner_snapshot_spki)
        return binding.relay
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
