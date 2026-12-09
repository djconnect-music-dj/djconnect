"""Optional protected single-Watch composition; never called by stock setup."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
import re
import time

from aiohttp.web import UrlDispatcher

from .const import DOMAIN
from .direct_rich_wire import original_uuid, safe_integer
from .surface_issuer_transport import strict_body
from .watch_moment_first_key import (
    BASE, ROLE, WatchMomentFirstKeyBridge, WatchMomentFirstKeyView, WatchMomentNativeAdmission, WatchMomentNativeAuthority,
)
from .watch_moment_owner import (
    WATCH_MOMENT_OWNER, WatchMomentAuthority, WatchMomentEvidence, WatchMomentOwner, WatchMomentScope,
    WatchPreferenceEnrollment, _now_ms, _valid_receiver,
)
from .watch_moment_pre_key_scope import (
    WatchMomentPreKeyPin, WatchMomentPreKeyScopeView, WatchMomentPreKeySource,
)
from .watch_moment_preference_http import WatchMomentPreferenceView
from .watch_preference_client import EnrolledWatchReceiver

_DENIED = "watch_moment_assembly_unavailable"
_MOUNT_ATTEMPT = "watch_moment_protected_mount_attempt"
_ROUTE_METHODS = {
    BASE + "preference": frozenset({"GET", "POST"}),
    **{BASE + action: frozenset({"POST"}) for action in ("scope", "challenge", "register", "status")},
}


def _matches(pattern, value):
    return type(value) is str and re.fullmatch(pattern, value) is not None


@dataclass(frozen=True, repr=False)
class WatchMomentDeploymentAdmission:
    """Immutable installation-specific Watch admission, not a local config grant."""

    distribution: str
    role: str
    generation: str
    scope: WatchMomentScope
    receiver: EnrolledWatchReceiver
    owner_sha256: str
    token_sha256: str
    release_sha256: str
    watch_build: str
    pre_key_pin: WatchMomentPreKeyPin
    expires_at_ms: int

    def valid_at(self, now):
        scope, pin = self.scope, self.pre_key_pin
        return (
            self.role == ROLE and original_uuid(self.generation)
            and type(scope) is WatchMomentScope and type(pin) is WatchMomentPreKeyPin
            and _matches(r"djconnect-watchos-[A-Za-z0-9]{12}", scope.device)
            and _matches(r"[A-Za-z0-9._:-]{1,128}", scope.installation)
            and original_uuid(scope.pair_generation) and _matches(r"[a-f0-9]{32}", scope.profile_binding)
            and _matches(r"[A-Za-z0-9_-]{1,128}", scope.registration)
            and (scope.apns_environment, self.distribution) in (("sandbox", "development"), ("production", "testflight"))
            and all(_matches(r"[a-f0-9]{64}", part) for part in (
                scope.pair_binding, self.owner_sha256, self.token_sha256, self.release_sha256,
            ))
            and _matches(r"[1-9][0-9]{0,19}", self.watch_build)
            and _valid_receiver(self.receiver, scope.installation) and pin.installation == scope.installation
            and self.receiver.key_fingerprint != pin.public_key_sha256
            and safe_integer(self.expires_at_ms, now+1) and safe_integer(pin.expires_at_ms, self.expires_at_ms)
        )


class WatchMomentDeploymentAuthority(ABC):
    @abstractmethod
    def current_admissions(self, hass) -> tuple[WatchMomentDeploymentAdmission, ...]:
        """Already-verified independent observations for this exact HA.

        No I/O here. Return no selection unless exact release, machine
        identity, stable receiver and current paired Watch are independently
        qualified. Never derive authorization from an app/HA config, static
        origin, ordinary install bearer or 'most recent' device.
        """


def _single(authority, hass):
    try:
        active = authority.current_admissions(hass)
        if type(active) is tuple and len(active) == 1 and type(active[0]) is WatchMomentDeploymentAdmission:
            if active[0].valid_at(_now_ms()):
                return active[0]
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    return None


class _Gate:
    def __init__(self, hass, authority, selected):
        self.hass = hass
        self.authority = authority
        self.selected = selected
        self.deadline = time.monotonic() + (selected.expires_at_ms - _now_ms()) / 1000
        self.closed = False
        self.bound = False
        self.owner = None

    def selection_is_current(self):
        return (not self.closed and not self.hass.is_stopping and time.monotonic() < self.deadline
                and _single(self.authority, self.hass) == self.selected)

    def current(self):
        if not self.bound:
            return False  # Merely preparing views changes nothing in the HA domain.
        if (not self.selection_is_current()
                or self.hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is not self.owner):
            self.closed = True  # Never reopen an observation after rotation or loss of authority.
            return False
        return True

    def check(self, condition=True):
        if not self.current() or condition is not True:
            raise PermissionError(_DENIED)

    def preference_scope(self, scope):
        return (type(scope) is WatchMomentScope
                and scope.preference_coordinate() == self.selected.scope.preference_coordinate())

    def event(self, event):
        scope = self.selected.scope
        return (type(event) is dict and event.get("ha_install_id") == scope.installation
                and event.get("ha_user_hash") == self.selected.owner_sha256 and event.get("device_id") == scope.device)

    async def guarded(self, fn, *args, condition=True):
        self.check(condition)
        result = await fn(*args)
        self.check()
        return result


class _ScopedOwner(WatchMomentAuthority):
    def __init__(self, gate, port):
        self.gate, self.port = gate, port

    def current_evidence(self, scope):
        selected = self.gate.selected
        if not self.gate.current() or scope != selected.scope:
            return None
        observed = self.port.current_evidence(scope)
        if (type(observed) is WatchMomentEvidence and observed.valid_for(scope, _now_ms())
                and (observed.receiver, observed.owner_hash, observed.registration_token_sha256, observed.native_release_sha256)
                == (selected.receiver, selected.owner_sha256, selected.token_sha256, selected.release_sha256)
                and self.gate.current()):
            return observed
        return None

    def preference_enrollment(self, scope):
        if not self.gate.current() or not self.gate.preference_scope(scope):
            return None
        observed = self.port.preference_enrollment(scope)
        if (type(observed) is WatchPreferenceEnrollment and observed.valid_for(scope, _now_ms())
                and observed.receiver == self.gate.selected.receiver and self.gate.current()):
            return observed
        return None

    def _enrollment(self, enrollment):
        return (type(enrollment) is WatchPreferenceEnrollment and self.gate.preference_scope(enrollment.scope)
                and enrollment.receiver == self.gate.selected.receiver)

    async def claim_once(self, preference_coordinate, event_id, expires_at_ms):
        return await self.gate.guarded(self.port.claim_once, preference_coordinate, event_id, expires_at_ms,
                                       condition=preference_coordinate == self.gate.selected.scope.preference_coordinate())

    async def challenge(self, event):
        return await self.gate.guarded(self.port.challenge, event, condition=self.gate.event(event))

    async def dispatch(self, command):
        return await self.gate.guarded(self.port.dispatch, command,
                                       condition=type(command) is dict and self.gate.event(command.get("event")))

    async def sign_publication(self, receiver, transcript):
        return await self.gate.guarded(self.port.sign_publication, receiver, transcript,
                                       condition=receiver == self.gate.selected.receiver)

    async def stage_preference(self, scope, enrollment, intent):
        return await self.gate.guarded(self.port.stage_preference, scope, enrollment, intent,
                                       condition=self.gate.preference_scope(scope) and self._enrollment(enrollment))

    def preference_is_current(self, enrollment, intent):
        return (self.gate.current() and self._enrollment(enrollment)
                and self.port.preference_is_current(enrollment, intent) is True and self.gate.current())

    async def sign_preference(self, receiver, frame):
        return await self.gate.guarded(self.port.sign_preference, receiver, frame,
                                       condition=receiver == self.gate.selected.receiver)

    async def post_preference(self, receiver, body, signature):
        self.gate.check(receiver == self.gate.selected.receiver)
        claims = strict_body(body)
        self.gate.check(type(claims) is dict and claims.get("action") in ("preference-read", "preference-write")
                        and all(type(claims.get(name)) is type(getattr(receiver, name))
                                and claims[name] == getattr(receiver, name)
                                for name in ("audience", "installation", "receiver", "incarnation", "epoch", "key_fingerprint")))
        return await self.gate.guarded(self.port.post_preference, receiver, body, signature)


class _ScopedNative(WatchMomentNativeAuthority):
    def __init__(self, gate, port):
        self.gate, self.port = gate, port

    def current_admission(self, scope):
        selected = self.gate.selected
        if not self.gate.current() or scope != selected.scope:
            return None
        current = self.port.current_admission(scope)
        if (type(current) is WatchMomentNativeAdmission and current.valid_for(scope, _now_ms())
                and (current.receiver, current.owner_hash, current.registration_token_sha256,
                     current.protected_release_sha256, current.watch_build, current.app_attest_environment)
                == (selected.receiver, selected.owner_sha256, selected.token_sha256,
                    selected.release_sha256, selected.watch_build,
                    "development" if scope.apns_environment == "sandbox" else "production") and self.gate.current()):
            return current
        return None

    def fence(self, admission, guard):
        def check():
            guard()
            self.gate.check(type(admission) is WatchMomentNativeAdmission
                            and self.current_admission(admission.scope) == admission)
        return check

    async def _invoke(self, fn, admission, guard, *args):
        check = self.fence(admission, guard)
        check()
        reply = await fn(admission, *args, check)
        check()
        return reply

    async def challenge(self, admission, guard):
        return await self._invoke(self.port.challenge, admission, guard)

    async def register(self, admission, proof, guard):
        return await self._invoke(self.port.register, admission, guard, proof)

    async def status(self, admission, query, guard):
        return await self._invoke(self.port.status, admission, guard, query)


class _ScopedPreKey(WatchMomentPreKeySource):
    def __init__(self, gate, native, port):
        self.gate, self.native, self.port = gate, native, port

    def issuer_is_current(self, pin, admission):
        return (self.gate.current() and pin == self.gate.selected.pre_key_pin
                and type(admission) is WatchMomentNativeAdmission and self.native.current_admission(admission.scope) == admission
                and self.port.issuer_is_current(pin, admission) is True and self.gate.current())

    async def read_scope_seal(self, admission, nonce, guard):
        def check():
            guard()
            self.gate.check(self.issuer_is_current(self.gate.selected.pre_key_pin, admission))

        check()
        reply = await self.port.read_scope_seal(admission, nonce, check)
        check()
        return reply


@dataclass(frozen=True, repr=False)
class WatchMomentProtectedAssembly:
    owner: WatchMomentOwner
    views: tuple
    _gate: _Gate

    def bind_owner_after_mount(self):
        """Explicit protected loader step after all inert views mounted.

        This does not register routes. The approved caller verifies the exact
        installed scope and registers the prepared views before binding the
        owner; any partial mount remains inert and must not be retried blindly.
        """
        if self._gate.bound:
            return self._gate.current()
        if not self._gate.selection_is_current():
            self.close()
            return False
        domain = self.owner.hass.data.setdefault(DOMAIN, {})
        if domain.setdefault(WATCH_MOMENT_OWNER, self.owner) is not self.owner:
            self.close()
            return False
        self._gate.bound = True
        if not self._gate.current():
            self.close()
            return False
        return True

    def close(self):
        self._gate.closed = True
        domain = self.owner.hass.data.get(DOMAIN, {})
        if domain.get(WATCH_MOMENT_OWNER) is self.owner:
            domain.pop(WATCH_MOMENT_OWNER)


def prepare_watch_moment_protected_assembly(hass, *, deployment=None, owner_port=None, native_port=None, pre_key_port=None):
    """Prepare inert view instances; do not install an owner or register routes.

    Called only by an already authorized installation edge with independently
    qualified adapters. No stock setup call, config path, credentials or
    alternate transport. Missing or ambiguous selection leaves no owner.
    """
    if (hass.is_stopping or WATCH_MOMENT_OWNER in hass.data.get(DOMAIN, {})
            or not isinstance(deployment, WatchMomentDeploymentAuthority)
            or not isinstance(owner_port, WatchMomentAuthority)
            or not isinstance(native_port, WatchMomentNativeAuthority)
            or not isinstance(pre_key_port, WatchMomentPreKeySource)):
        return None
    selected = _single(deployment, hass)
    if selected is None or (public_key := selected.pre_key_pin.public_key()) is None:
        return None
    gate = _Gate(hass, deployment, selected)
    owner = gate.owner = WatchMomentOwner(hass, _ScopedOwner(gate, owner_port))
    native = _ScopedNative(gate, native_port)
    source = _ScopedPreKey(gate, native, pre_key_port)
    bridge = WatchMomentFirstKeyBridge(hass, owner, native)
    views = (
        WatchMomentPreferenceView(hass, owner),
        WatchMomentPreKeyScopeView(bridge, source, selected.pre_key_pin, public_key),
        *(WatchMomentFirstKeyView(bridge, action) for action in ("challenge", "register", "status")),
    )
    return WatchMomentProtectedAssembly(owner, views, gate) if gate.selection_is_current() else None


def mount_watch_moment_protected_routes(hass, *, deployment=None, owner_port=None, native_port=None, pre_key_port=None):
    """Mount only from the protected installation composition edge, not stock setup.

    This is synchronous on the HA event loop: no request or registration task
    interleaves before the exact router readback and final owner bind. No config
    flag, local bearer, host guess or default dependency can open this path.
    """
    assembly = prepare_watch_moment_protected_assembly(hass, deployment=deployment, owner_port=owner_port,
                                                    native_port=native_port, pre_key_port=pre_key_port)
    if assembly is None:
        return None
    mounted = False
    try:
        http = getattr(hass, "http", None)
        router = getattr(getattr(http, "app", None), "router", None)
        domain = hass.data.get(DOMAIN, {})
        if (not isinstance(router, UrlDispatcher) or router.frozen or _MOUNT_ATTEMPT in domain
                or {view.url for view in assembly.views} != _ROUTE_METHODS.keys()
                or len(assembly.views) != len(_ROUTE_METHODS)
                or any(resource.canonical in _ROUTE_METHODS for resource in router.resources())
                or not assembly._gate.selection_is_current()):
            return None
        # Aiohttp supplies no public route removal. If HA raises part way,
        # retain a process-local tombstone; partial URLs cannot get an owner.
        hass.data.setdefault(DOMAIN, {})[_MOUNT_ATTEMPT] = True
        routes_before = set(router.routes())
        for view in assembly.views:
            if not assembly._gate.selection_is_current():
                return None
            http.register_view(view)
        observed = {path: set() for path in _ROUTE_METHODS}
        for route in set(router.routes()) - routes_before:
            path = route.resource.canonical if route.resource is not None else None
            if path not in observed or route.method in observed[path]:
                return None
            observed[path].add(route.method)
        # Standard HA CORS policy may install OPTIONS. It is not a Watch
        # application route and cannot replace any required method.
        if any(methods - {"OPTIONS"} != _ROUTE_METHODS[path] for path, methods in observed.items()):
            return None
        mounted = assembly.bind_owner_after_mount()
        return assembly if mounted else None
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    finally:
        if not mounted:
            assembly.close()
