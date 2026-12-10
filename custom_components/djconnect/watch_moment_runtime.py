"""Stock native Watch routes, with an independently authenticated owner per pair."""
from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass

from .const import DOMAIN
from .native_pair_enrollment import _durable_pair
from .watch_moment_first_key import WatchMomentFirstKeyBridge, WatchMomentFirstKeyView, WatchMomentNativeAuthority
from .watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentAuthority, WatchMomentOwner, WatchMomentScope, _now_ms, _scope
from .watch_moment_pre_key_scope import WatchMomentPreKeyScopeView, WatchMomentPreKeySource
from .watch_moment_preference_http import WatchMomentPreferenceView
from .watch_moment_protected_assembly import WatchMomentDeploymentAdmission, _ScopedNative, _ScopedOwner, _ScopedPreKey
from .watch_preference_client import EnrolledWatchReceiver

PROTECTED_WATCH_RELAY = "protected_watch_relay"
_UNAVAILABLE = "watch_moment_protected_owner_unavailable"


@dataclass(frozen=True, repr=False)
class PublicationRecipient:
    installation: str
    device: str
    owner_sha256: str


@dataclass(frozen=True, repr=False)
class VerifiedOwner:
    """An authenticated protected Relay observation and its exact, durable ports."""

    admission: WatchMomentDeploymentAdmission
    owner: WatchMomentAuthority
    enrollment: WatchMomentNativeAuthority
    pre_key: WatchMomentPreKeySource


class ProtectedWatchRelay(ABC):
    """Trusted in-process product composition, never parsed from HA config.

    Lookup must resolve the independently verified, current Relay owner; its
    durable preference/claim ports must survive HA restart. Return no selection
    on loss or ambiguity and do not resurrect a revoked generation.
    """

    @abstractmethod
    def resolve(self, hass, identity) -> VerifiedOwner | None:
        """Read a verified scope, receiver, preference coordinate or event recipient."""

    async def refresh(self, hass, pair, scope, guard):
        """Refresh one already authenticated scope; never a push or consent write."""

    async def stage_unavailable_off(self, hass, scope, intent):
        """Persist a deny-only intent independently of current positive Relay evidence."""
        return False


def _matches(admission, selector):
    scope = admission.scope
    if type(selector) is WatchMomentScope:
        return selector == scope or (not selector.registration and not selector.apns_environment
                                      and selector.preference_coordinate() == scope.preference_coordinate())
    if type(selector) is EnrolledWatchReceiver:
        return selector == admission.receiver
    if type(selector) is tuple:
        return selector == scope.preference_coordinate()
    if type(selector) is PublicationRecipient:
        return selector == PublicationRecipient(scope.installation, scope.device, admission.owner_sha256)
    return False


class _RequestGate:
    def __init__(self, runtime, selector, current):
        self.runtime, self.selector, self.captured = runtime, selector, current
        self.selected = current[1].admission

    def current(self):
        return self.runtime.resolve(self.selector) == self.captured

    def check(self, condition=True):
        if condition is not True or not self.current():
            raise PermissionError(_UNAVAILABLE)

    def preference_scope(self, scope):
        return type(scope) is WatchMomentScope and scope.preference_coordinate() == self.selected.scope.preference_coordinate()

    def event(self, event):
        scope = self.selected.scope
        return type(event) is dict and PublicationRecipient(
            event.get("ha_install_id"), event.get("device_id"), event.get("ha_user_hash"),
        ) == PublicationRecipient(scope.installation, scope.device, self.selected.owner_sha256)

    async def guarded(self, fn, *args, condition=True):
        self.check(condition)
        result = await fn(*args)
        self.check()
        return result


class _DynamicOwner(WatchMomentAuthority):
    def __init__(self, runtime):
        self.runtime = runtime

    def _select(self, selector):
        return self.runtime.port(selector, "owner")

    def current_evidence(self, scope):
        port = self._select(scope)
        return port.current_evidence(scope) if port else None

    def preference_enrollment(self, scope):
        port = self._select(scope)
        return port.preference_enrollment(scope) if port else None

    def preference_is_current(self, enrollment, intent):
        port = self._select(enrollment.scope)
        return port.preference_is_current(enrollment, intent) if port else False

    async def _call(self, selector, method, *args):
        port = self._select(selector)
        if port is None:
            raise PermissionError(_UNAVAILABLE)
        return await getattr(port, method)(*args)

    async def claim_once(self, preference_coordinate, event_id, expires_at_ms):
        return await self._call(preference_coordinate, "claim_once", preference_coordinate, event_id, expires_at_ms)

    @staticmethod
    def _recipient(event):
        if type(event) is dict:
            return PublicationRecipient(event.get("ha_install_id"), event.get("device_id"), event.get("ha_user_hash"))
        return None

    async def challenge(self, event):
        return await self._call(self._recipient(event), "challenge", event)

    async def dispatch(self, command):
        event = command.get("event") if type(command) is dict else None
        return await self._call(self._recipient(event), "dispatch", command)

    async def sign_publication(self, receiver, transcript):
        return await self._call(receiver, "sign_publication", receiver, transcript)

    async def stage_preference(self, scope, enrollment, intent):
        if enrollment is None and intent.enabled is False:
            anchor = self.runtime.anchor()
            return (anchor is not None
                    and await anchor.stage_unavailable_off(self.runtime.hass, scope, intent) is True
                    and self.runtime.anchor() is anchor)
        return await self._call(scope, "stage_preference", scope, enrollment, intent)

    async def sign_preference(self, receiver, frame):
        return await self._call(receiver, "sign_preference", receiver, frame)

    async def post_preference(self, receiver, body, signature):
        return await self._call(receiver, "post_preference", receiver, body, signature)


class _DynamicNative(WatchMomentNativeAuthority, WatchMomentPreKeySource):
    def __init__(self, runtime):
        self.runtime = runtime

    def current_admission(self, scope):
        port = self.runtime.port(scope, "enrollment")
        return port.current_admission(scope) if port else None

    def current_pin(self, scope):
        current = self.runtime.resolve(scope)
        return current[1].admission.pre_key_pin if current else None

    def issuer_is_current(self, pin, admission):
        port = self.runtime.port(admission.scope, "pre_key")
        return port.issuer_is_current(pin, admission) if port else False

    async def _call(self, kind, method, admission, *args):
        port = self.runtime.port(admission.scope, kind)
        if port is None:
            raise PermissionError(_UNAVAILABLE)
        return await getattr(port, method)(admission, *args)

    async def read_scope_seal(self, admission, nonce, guard):
        return await self._call("pre_key", "read_scope_seal", admission, nonce, guard)

    async def challenge(self, admission, guard):
        return await self._call("enrollment", "challenge", admission, guard)

    async def register(self, admission, proof, guard):
        return await self._call("enrollment", "register", admission, proof, guard)

    async def status(self, admission, query, guard):
        return await self._call("enrollment", "status", admission, query, guard)


class StockWatchMomentRuntime:
    """One route registration per Home Assistant; no installation-wide winner."""

    def __init__(self, hass):
        self.hass = hass
        self.bound = False
        self.owner = WatchMomentOwner(hass, _DynamicOwner(self), prepare=self.refresh_pair)
        native = _DynamicNative(self)
        bridge = WatchMomentFirstKeyBridge(hass, self.owner, native, prepare=self.refresh_pair)
        self.views = (
            WatchMomentPreferenceView(hass, self.owner, prepare=self.refresh_pair),
            WatchMomentPreKeyScopeView(bridge, native, None, None, select_pin=native.current_pin),
            *(WatchMomentFirstKeyView(bridge, method) for method in ("challenge", "register", "status")),
        )

    def bind_after_mount(self):
        domain = self.hass.data.setdefault(DOMAIN, {})
        self.bound = not self.hass.is_stopping and domain.setdefault(WATCH_MOMENT_OWNER, self.owner) is self.owner
        return self.bound

    def anchor(self):
        domain = self.hass.data.get(DOMAIN, {})
        anchor = domain.get(PROTECTED_WATCH_RELAY)
        if (self.bound and not self.hass.is_stopping and domain.get(WATCH_MOMENT_OWNER) is self.owner
                and isinstance(anchor, ProtectedWatchRelay)):
            return anchor
        return None

    async def refresh_pair(self, pair):
        anchor, captured = self.anchor(), _scope(pair)
        if anchor is None or captured is None:
            return

        def guard():
            current = _scope(pair)
            if (self.anchor() is not anchor or current is None or current[:2] != captured[:2]
                    or current[2] is not captured[2] or current[3] != captured[3] or current[4] is not captured[4]):
                raise PermissionError(_UNAVAILABLE)

        async with asyncio.timeout(8):
            await _durable_pair(pair)
            guard()
            await anchor.refresh(self.hass, pair, captured[0], guard)
            guard()

    def resolve(self, selector):
        anchor = self.anchor()
        if selector is None or anchor is None:
            return None
        try:
            verified = anchor.resolve(self.hass, selector)
            if (type(verified) is VerifiedOwner and type(verified.admission) is WatchMomentDeploymentAdmission
                    and verified.admission.valid_at(_now_ms()) and _matches(verified.admission, selector)
                    and isinstance(verified.owner, WatchMomentAuthority)
                    and isinstance(verified.enrollment, WatchMomentNativeAuthority)
                    and isinstance(verified.pre_key, WatchMomentPreKeySource)
                    and self.anchor() is anchor):
                return anchor, verified
        except (OSError, ValueError, TypeError, RuntimeError):
            return None
        return None

    def port(self, selector, kind):
        current = self.resolve(selector)
        if current is None:
            return None
        gate = _RequestGate(self, selector, current)
        verified = current[1]
        if kind == "owner":
            return _ScopedOwner(gate, verified.owner)
        native = _ScopedNative(gate, verified.enrollment)
        return native if kind == "enrollment" else _ScopedPreKey(gate, native, verified.pre_key)
