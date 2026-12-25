"""Pure ordinary-pair capture for the separate Direct rich family.

An existing PairJournal ACK is a necessary identity input, never display
permission. No reader records pairing, learns auth or adopts restored secrets.
The weak negative registry only lets the genuine runtime retirement hook fence
captures synchronously, including an auth A-to-B-to-A transition.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import re
import weakref

from .direct_rich_wire import DEVICE, RichError, canonical, original_uuid, require
from .persistence import PERSISTENCE_SERVICE_KEY, PersistenceService
from .surface_pair_journal import LocalPairRecord, PairRegistration, local_pair_binding
from .surface_registration import PairingRetirement, _coordinates, _header

_EPOCH = object()
_WATCH_DEVICE = re.compile(r"djconnect-watchos-[A-Za-z0-9]{12}\Z")
if "_captures" not in globals():
    _captures = weakref.WeakSet()


def retire_runtime(runtime):
    """Negative only; called before the actual runtime token/device mutation."""
    for capture in tuple(_captures):
        if capture.runtime is runtime:
            capture.retire()


@dataclass(eq=False, repr=False)
class DirectRichPair:
    hass: object
    domain: object
    runtime: object
    entry: object
    data: object
    options: object
    coordinates: tuple
    registration: object
    acknowledgement: object
    persistence: object
    provider: object
    readiness: object
    path: str
    epoch: object = field(default_factory=lambda: _EPOCH)
    retired: bool = False
    on_retire: object = None
    activity_recovery_consent: object = field(default=None, init=False, repr=False)
    activity_cache_continuity: bool = field(default=False, init=False)
    alert_recovery_epoch: str | None = field(default=None, init=False, repr=False)

    @property
    def device_id(self):
        return self.coordinates[0] if self.coordinates is not None else None

    @property
    def client_type(self):
        return self.coordinates[1] if self.coordinates is not None else None

    def retire(self):
        if self.retired:
            return
        self.retired = True
        callback, self.on_retire = self.on_retire, None
        _captures.discard(self)
        # A consumer may keep this closed handle indefinitely. It must not keep
        # the old ordinary bearer, entry dictionaries or owning object graph.
        for name in ("hass", "domain", "runtime", "entry", "data", "options",
                "coordinates", "registration", "acknowledgement", "persistence",
                "provider", "readiness", "path", "epoch", "activity_recovery_consent", "alert_recovery_epoch"):
            setattr(self, name, None)
        if callback is not None:
            callback()  # Negative owning request closure only, after scrubbing.

    def current(self, *, allow_widget_cache_successor=False):
        if self.retired:
            return False
        try:
            registration, persistence = self.registration, self.persistence
            same_registration = (self.entry.data is self.data
                and self.runtime.surface_pair_registration is registration and registration.current())
            # Only Activity readiness/target handles share the widget reader's
            # recorded cache-lineage proof. Ordinary requests stay strict.
            cache_successor = (not same_registration
                and (allow_widget_cache_successor or self.activity_cache_continuity)
                and registration.current_widget_pair())
            valid = (self.epoch is _EPOCH and not self.hass.is_stopping
                and self.hass.data.get("djconnect") is self.domain
                and self.domain.get(self.entry.entry_id) is self.runtime
                and self.entry.options is self.options
                and (same_registration or cache_successor)
                and _coordinates(self.runtime, self.entry) == self.coordinates
                and registration.phase == "recorded"
                and registration.acknowledgement is self.acknowledgement
                and self.domain.get(PERSISTENCE_SERVICE_KEY) is persistence
                and registration.journal.persistence is persistence
                and persistence._provider is self.provider
                and persistence.readiness is self.readiness and self.readiness.ready
                and persistence._database_path == self.path)
        except (AttributeError, KeyError, TypeError):
            valid = False
        if not valid:
            self.retire()  # A later equality/replacement cannot rearm this original.
        return bool(valid)


def capture_pair(hass, headers, *, device_id, client_type):
    return _capture_pair(hass, headers, device_id=device_id, client_type=client_type, allow_watch=False)


def capture_activity_pair(hass, headers, *, device_id, client_type):
    """Authenticate an iOS identity only. Recovered pairs still require Activity consent."""
    return _capture_pair(hass, headers, device_id=device_id, client_type=client_type,
                         allow_watch=False, allow_recovered=client_type == "ios")


def capture_alert_pair(hass, headers, *, device_id, client_type):
    """Authenticate an app. A recovered identity still needs its own signed alert proofs."""
    require(client_type in ("ios", "macos"), "rich_not_allowed", 403)
    return _capture_pair(hass, headers, device_id=device_id, client_type=client_type,
                         allow_watch=False, allow_recovered=True)


def pair_scope(pair):
    acknowledgement = pair.acknowledgement
    return (pair.registration.binding, pair.entry.entry_id,
        acknowledgement.auth_generation, acknowledgement.instance_id)


def _ordinary_binding(pair):
    return local_pair_binding(pair.entry.entry_id, pair.registration.coordinates)


def transport_epoch(pair):
    """Retain the original v2 journal coordinate. It conveys no channel choice."""
    binding, _, generation, instance = pair_scope(pair)
    return hashlib.sha256(b"DJC-LIVE-ACTIVITY-CONSENT-EPOCH-V2\n" + canonical([
        _ordinary_binding(pair), binding, instance, generation, "recorded",
    ])).hexdigest()


def assert_recorded_binding(tx, pair):
    """Verify the durable identity and successor mapping without granting a channel."""
    from .surface_push_contract import require as check

    acknowledgement = pair.acknowledgement
    binding = pair.registration.binding
    original = tx.fetchone(
        """SELECT 1 FROM djconnect_surface_pairs p
           JOIN djconnect_surface_pair_store s ON s.singleton=1
           WHERE p.binding=? AND p.entry_id=? AND p.auth_generation=?
           AND p.state='recorded' AND s.instance_id=?""",
        (binding, pair.entry.entry_id, acknowledgement.auth_generation, acknowledgement.instance_id),
    )
    check(original is not None, "native_pair_changed", 403)
    if pair.registration.widget_only:
        mapped = tx.fetchone(
            """SELECT 1 FROM djconnect_native_widget_epochs
               WHERE ordinary_binding=? AND native_binding=? AND entry_id=?""",
            (_ordinary_binding(pair), binding, pair.entry.entry_id),
        )
        check(mapped is not None, "native_pair_changed", 403)


async def verify_recovered_alert_pair(pair, *, service_current):
    """The original journal, entry, and presently mapped successor must all agree."""
    from .native_pair_enrollment import _durable_pair
    from .surface_push_contract import require as check

    def current():
        return (service_current() and pair.current() and pair.client_type in ("ios", "macos")
                and pair.registration.widget_only and pair.activity_recovery_consent is None
                and pair.alert_recovery_epoch == transport_epoch(pair))

    check(current(), "native_pair_changed", 403)
    await _durable_pair(pair)
    check(current(), "native_pair_changed", 403)
    await pair.persistence.async_in_transaction(
        lambda tx: assert_recorded_binding(tx, pair), authorize=current, finalize_authorize=current,
    )
    check(current(), "native_pair_changed", 403)


async def bind_recovered_activity(pair, *, service_current):
    """Pin explicit Activity ON before using a recovered identity for a positive action."""
    from .native_live_activity_consent import live_activity_consent_generation
    from .native_pair_enrollment import _durable_pair
    from .surface_push_contract import require as check

    check(pair.current() and pair.client_type == "ios" and pair.registration.widget_only,
          "native_pair_changed", 403)
    await _durable_pair(pair)
    expected = pair.activity_recovery_consent
    choice = await live_activity_consent_generation(pair, service_current=service_current, expected=expected)
    check(pair.current(), "native_pair_changed", 403)
    if expected is None:
        # A committed OFF may have run between transaction completion and the
        # first receipt reaching this task. Pin first, then close that window.
        pair.activity_recovery_consent = choice
        await live_activity_consent_generation(pair, service_current=service_current, expected=choice)
        check(pair.current(), "native_pair_changed", 403)


def retire_recovered_activity(pair, off_revision):
    """Close earlier positive handles synchronously without closing withdrawal evidence."""
    scope = pair_scope(pair)
    for capture in tuple(_captures):
        choice = capture.activity_recovery_consent
        if (choice is not None and capture.hass is pair.hass and choice.pair_scope == scope
                and choice.revision < off_revision):
            capture.retire()


def capture_widget_pair(hass, headers, *, device_id, client_type):
    """Watch owns WidgetKit enrollment without gaining a Direct Rich surface."""
    return _capture_pair(hass, headers, device_id=device_id, client_type=client_type, allow_watch=True)


def capture_watch_moment_pair(hass, headers, *, device_id):
    """Authenticate only the original native Watch bearer/PairJournal identity."""
    return _capture_pair(hass, headers, device_id=device_id, client_type="watchos", allow_watch=True)


def _capture_pair(hass, headers, *, device_id, client_type, allow_watch, allow_recovered=False):
    """Lookup only, before the caller's first await. No positive policy result.

    The older surface family's retired bit is not an ordinary credential
    revocation. Its genuine PairRegistration retirement/revision still applies;
    an absent, pending, replaced or retired original ACK is never synthesized.
    """
    from .client_retirement import is_retired_entry
    from .surface_registration import RegistrationReadError
    try:
        device = _header(headers, "X-DJConnect-Device-ID")
        client = _header(headers, "X-DJConnect-Client-Type")
        authorization = _header(headers, "Authorization")
    except RegistrationReadError:
        raise RichError("invalid_request", 400) from None
    pattern = _WATCH_DEVICE if allow_watch and client_type == "watchos" else DEVICE
    require(type(device_id) is str and pattern.fullmatch(device_id) is not None
        and type(client_type) is str and device == device_id
        and client == client_type and device.startswith("djconnect-" + client + "-"),
        "unauthorized", 401)
    require(authorization.startswith("Bearer ") and len(authorization) <= 4096,
        "unauthorized", 401)
    token = authorization[7:]
    require(bool(token) and token.isascii() and token == token.strip(), "unauthorized", 401)
    domain = hass.data.get("djconnect", {})
    matches = []
    for entry in hass.config_entries.async_entries("djconnect"):
        if entry.disabled_by is not None or entry.state.value != "loaded" or is_retired_entry(entry):
            continue
        runtime = domain.get(entry.entry_id)
        config = {**entry.data, **entry.options}
        if runtime is not None and runtime.entry is entry and config.get("device_id") == device:
            matches.append((runtime, entry, config))
    require(len(matches) == 1, "unauthorized", 401)
    runtime, entry, config = matches[0]
    known = getattr(runtime, "device_token", None)
    require(type(known) is str and known.isascii() and hmac.compare_digest(known, token)
        and config.get("device_token") == known, "unauthorized", 401)
    require(config.get("client_type") == client and runtime.pairing_device_id == device,
        "rich_not_allowed", 403)
    return _capture_recorded_pair(hass, domain, runtime, entry, allow_recovered=allow_watch or allow_recovered)


def capture_committed_ios_pair(hass, runtime, device_id):
    """Keep the original mobile-only caller contract."""
    return capture_committed_alert_pair(hass, runtime, device_id, "ios")


def capture_committed_alert_pair(hass, runtime, device_id, client_type, *, recovered=False):
    """Recover a committed original without manufacturing client headers."""
    entry = runtime.entry
    config = {**entry.data, **entry.options}
    domain = hass.data.get("djconnect", {})
    known = getattr(runtime, "device_token", None)
    match = DEVICE.fullmatch(device_id) if type(device_id) is str else None
    if recovered:
        from .client_retirement import is_retired_entry
        require(entry.disabled_by is None and entry.state.value == "loaded" and not is_retired_entry(entry),
                "rich_unavailable", 503)
    require(client_type in ("ios", "macos") and match is not None and match[1] == client_type
            and config.get("client_type") == client_type
            and config.get("device_id") == device_id and runtime.pairing_device_id == device_id
            and type(known) is str and bool(known) and config.get("device_token") == known
            and domain.get(entry.entry_id) is runtime, "rich_unavailable", 503)
    return _capture_recorded_pair(hass, domain, runtime, entry, allow_recovered=recovered)


def capture_committed_watch_moment_pair(hass, runtime, device_id):
    """Use only the original Watch PairJournal, not a Widget grant or iPhone pair."""
    from .client_retirement import is_retired_entry

    entry = runtime.entry
    domain = hass.data.get("djconnect", {})
    known = getattr(runtime, "device_token", None)
    config = {**entry.data, **entry.options}
    require(entry.disabled_by is None and entry.state.value == "loaded" and not is_retired_entry(entry)
            and type(device_id) is str and _WATCH_DEVICE.fullmatch(device_id) is not None
            and config.get("client_type") == "watchos"
            and config.get("device_id") == device_id and runtime.pairing_device_id == device_id
            and type(known) is str and bool(known) and config.get("device_token") == known
            and domain.get(entry.entry_id) is runtime, "rich_unavailable", 503)
    return _capture_recorded_pair(hass, domain, runtime, entry, allow_recovered=True)


def _capture_recorded_pair(hass, domain, runtime, entry, *, allow_recovered):
    registration = getattr(runtime, "surface_pair_registration", None)
    persistence = domain.get(PERSISTENCE_SERVICE_KEY)
    require(type(registration) is PairRegistration and type(persistence) is PersistenceService
        and registration.hass is hass and registration.runtime is runtime
        and registration.entry is entry and registration.phase == "recorded"
        and (allow_recovered or not registration.widget_only)
        and registration.current() and not registration.retired
        and type(registration.fence) is PairingRetirement,
        "rich_unavailable", 503)
    ack = registration.acknowledgement
    require(type(ack) is LocalPairRecord and original_uuid(ack.instance_id)
        and original_uuid(ack.auth_generation), "rich_unavailable", 503)
    capture = DirectRichPair(hass, domain, runtime, entry, entry.data, entry.options,
        _coordinates(runtime, entry), registration, ack, persistence,
        persistence._provider, persistence.readiness, persistence._database_path)
    require(capture.current(), "rich_unavailable", 503)
    _captures.add(capture)
    return capture
