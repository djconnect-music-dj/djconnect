"""Automatic ordinary-pair journal; private storage ACK, never push admission.

Only successful ordinary pairing writes new records. Startup can read an
existing acknowledgement for the exact loaded configuration. No lease,
registrar, signer or native grant is constructed here.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import json
import re
import uuid
import weakref

from .const import (
    CONF_API_BASE_URL,
    CONF_DJCONNECT_INSTALL_TOKEN,
    CONF_HA_INSTALL_ID,
    CONF_LAST_DEVICE_STATUS,
    CONF_LAST_PUSH_STATUS,
    DEFAULT_API_BASE_URL,
)
from .persistence import PersistenceError, persistence_service
from .surface_push_contract import SurfacePushError
from .surface_push_wire import canonical

_PAIR_CACHE_FIELDS = frozenset({CONF_LAST_DEVICE_STATUS, CONF_LAST_PUSH_STATUS})
_NO_PUSH_CACHE = object()


def _without_pair_cache(data):
    return {key: value for key, value in data.items() if key not in _PAIR_CACHE_FIELDS}


def _push_status_authority(statuses):
    if type(statuses) is not dict or not all(type(item) is dict and
            (item.get("last_push_error") is None or type(item["last_push_error"]) is str)
            for item in statuses.values()):
        return None
    try:
        return canonical({pair: {key: value for key, value in item.items() if key != "last_push_error"}
                          for pair, item in statuses.items()})
    except SurfacePushError:
        return None


def credential_cache_projection(data):
    """Retain all authority data, ignoring only device cache and per-pair diagnostic text."""
    push = (_push_status_authority(data[CONF_LAST_PUSH_STATUS])
            if CONF_LAST_PUSH_STATUS in data else _NO_PUSH_CACHE)
    return None if push is None else (_without_pair_cache(data), push)


_MAX_ROWS = 4096  # Local retained-record resource cap, not an enrollment budget.


def _uuid(value):
    try:
        parsed = uuid.UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except (ValueError, TypeError, AttributeError):
        return False


@dataclass(frozen=True, repr=False)
class LocalPairRecord:
    """Core-private acknowledgement; deliberately no affirmative authority API."""

    instance_id: str
    auth_generation: str


class PairJournal:
    def __init__(self, persistence):
        self.persistence = persistence

    async def read_recorded(self, binding, entry_id):
        def read(tx):
            identity = tx.fetchone("SELECT instance_id FROM djconnect_surface_pair_store WHERE singleton=1")
            row = tx.fetchone("SELECT auth_generation,state FROM djconnect_surface_pairs "
                              "WHERE binding=? AND entry_id=?", (binding, entry_id))
            if identity and _uuid(identity[0]) and row and _uuid(row[0]) and row[1] == "recorded":
                return LocalPairRecord(identity[0], row[0])
            return None

        return await self.persistence.async_in_transaction(read)

    @staticmethod
    def record_in_transaction(tx, binding, entry_id, generation):
        identity = tx.fetchone("SELECT instance_id FROM djconnect_surface_pair_store WHERE singleton=1")
        count = tx.fetchone("SELECT count(*) FROM djconnect_surface_pairs")[0]
        if identity is None:
            if count:
                raise PersistenceError("Surface pair store identity missing")
            identity = (str(uuid.uuid4()),)
            tx.execute("INSERT INTO djconnect_surface_pair_store VALUES (1,?)", identity)
        if not _uuid(identity[0]):
            raise PersistenceError("Surface pair store identity invalid")
        row = tx.fetchone("SELECT entry_id,auth_generation,state FROM djconnect_surface_pairs WHERE binding=?", (binding,))
        if row is not None:
            if row[0] != entry_id or not _uuid(row[1]) or row[2] != "recorded":
                raise PersistenceError("Surface pair record retired or invalid")
            return LocalPairRecord(identity[0], row[1])
        if count >= _MAX_ROWS:
            raise PersistenceError("Surface pair journal capacity reached")
        # A replaced actual auth binding never leaves its predecessor current.
        tx.execute("UPDATE djconnect_surface_pairs SET state='retired' WHERE entry_id=?", (entry_id,))
        tx.execute("INSERT INTO djconnect_surface_pairs VALUES (?,?,?,'recorded')", (binding, entry_id, generation))
        return LocalPairRecord(identity[0], generation)

    async def record(self, binding, entry_id, generation, current):
        return await self.persistence.async_in_transaction(
            lambda tx: self.record_in_transaction(tx, binding, entry_id, generation),
            authorize=current, finalize_authorize=current, require_full_sync=True)

    async def retire(self, binding, entry_id, generation):
        def write(tx):
            # An early retirement may reach SQLite before the original record.
            # Preserve that tombstone; a late write must never resurrect it.
            identity = tx.fetchone("SELECT instance_id FROM djconnect_surface_pair_store WHERE singleton=1")
            if identity is None:
                if tx.fetchone("SELECT count(*) FROM djconnect_surface_pairs")[0]:
                    raise PersistenceError("Surface pair store identity missing")
                tx.execute("INSERT INTO djconnect_surface_pair_store VALUES (1,?)", (str(uuid.uuid4()),))
            elif not _uuid(identity[0]):
                raise PersistenceError("Surface pair store identity invalid")
            row = tx.fetchone("SELECT binding FROM djconnect_surface_pairs WHERE binding=?", (binding,))
            if row is None:
                count = tx.fetchone("SELECT count(*) FROM djconnect_surface_pairs")[0]
                if count >= _MAX_ROWS:
                    raise PersistenceError("Surface pair journal capacity reached")
                tx.execute("INSERT INTO djconnect_surface_pairs VALUES (?,?,?,'retired')", (binding, entry_id, generation))
            else:
                tx.execute("UPDATE djconnect_surface_pairs SET state='retired' WHERE binding=?", (binding,))
        await self.persistence.async_in_transaction(write, require_full_sync=True)


@dataclass(repr=False)
class PairRegistration:
    """One captured genuine pairing attempt, fenced before any storage await."""

    hass: object
    runtime: object
    entry: object
    coordinates: tuple
    binding: str
    journal: PairJournal
    fence: object
    fence_revision: int
    fence_invalidation_count: int
    generation: str = field(default_factory=lambda: str(uuid.uuid4()))
    retired: bool = False
    phase: str = "pending"
    widget_only: bool = False
    acknowledgement: LocalPairRecord | None = None
    tasks: set = field(default_factory=set, repr=False)
    credential_cache_lineage: object = field(default_factory=object, repr=False)
    data: object = field(init=False, repr=False)
    options: object = field(init=False, repr=False)
    storage_provider: object = field(init=False, repr=False)
    storage_readiness: object = field(init=False, repr=False)
    storage_path: str = field(init=False, repr=False)

    def __post_init__(self):
        self.data = self.entry.data
        self.options = self.entry.options
        persistence = self.journal.persistence
        self.storage_provider = persistence._provider
        self.storage_readiness = persistence.readiness
        self.storage_path = persistence._database_path

    def current(self, *, during_setup=False, _allow_pair_cache_replacement=False):
        from .client_retirement import is_retired_entry
        from .retired_provider import TRANSFER_FENCE
        from .surface_registration import _coordinates
        domain = self.hass.data.get("djconnect", {})
        return (not self.retired and not self.hass.is_stopping
                and self.journal.persistence._provider is self.storage_provider
                and self.journal.persistence.readiness is self.storage_readiness
                and self.storage_readiness.ready
                and self.journal.persistence._database_path == self.storage_path
                and domain.get(self.entry.entry_id) is self.runtime
                and self.runtime.entry is self.entry
                and (self.entry.data is self.data or (
                    _allow_pair_cache_replacement
                    and _without_pair_cache(self.entry.data) == _without_pair_cache(self.data)))
                and self.entry.options is self.options
                and getattr(self.runtime, "surface_pair_registration", None) is self
                and any(e is self.entry for e in self.hass.config_entries.async_entries("djconnect"))
                and self.entry.disabled_by is None
                and (self.entry.state.value == "loaded"
                     or (during_setup and self.entry.state.value == "setup_in_progress"))
                and not is_retired_entry(self.entry)
                and self.entry.entry_id not in domain.get(TRANSFER_FENCE, set())
                and _coordinates(self.runtime, self.entry) == self.coordinates
                and self.runtime.surface_registration_retirement is self.fence
                and self.fence.revision == self.fence_revision
                and self.fence.invalidation_count == self.fence_invalidation_count)

    def current_widget_pair(self):
        """Keep a live widget on the original acknowledgement across known cache writes."""
        successor = getattr(self.runtime, "surface_pair_registration", None)
        if successor is self:
            return self.current() and self.phase == "recorded"
        original_data = credential_cache_projection(self.data)
        return bool(not self.retired and self.phase == "recorded"
            and type(self.acknowledgement) is LocalPairRecord
            and type(successor) is PairRegistration and successor.phase == "recorded"
            and successor.current()
            and successor.credential_cache_lineage is self.credential_cache_lineage
            and successor.hass is self.hass and successor.runtime is self.runtime
            and successor.entry is self.entry and successor.options is self.options
            and original_data is not None and credential_cache_projection(successor.data) == original_data
            and successor.coordinates == self.coordinates and successor.binding == self.binding
            and successor.journal is self.journal
            and successor.storage_provider is self.storage_provider
            and successor.storage_readiness is self.storage_readiness
            and successor.storage_path == self.storage_path
            and successor.fence is self.fence and successor.fence_revision == self.fence_revision
            and successor.fence_invalidation_count == self.fence_invalidation_count
            and successor.generation == self.generation
            and successor.acknowledgement is self.acknowledgement)

    def schedule(self, operation):
        try:
            task = self.hass.async_create_task(operation)
        except RuntimeError:
            operation.close()
            self.phase = "unavailable"
            return
        self.tasks.add(task)
        task.add_done_callback(self._settled)

    def _settled(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.acknowledgement = None
            self.phase = "unavailable"

    def retire(self, *, already_committed=False):
        if self.retired and self.phase != "suspended":
            return
        # No await or scheduling precedes the local delivery fence.
        self.retired = True
        self.phase = "retired"
        self.acknowledgement = None
        if not already_committed:
            self.schedule(self._retire())

    def suspend_for_credential_reload(self):
        """Close this runtime while preserving the exact ordinary pairing on disk."""
        from .client_retirement import is_retired_entry
        from .surface_registration import _coordinates

        entry = self.entry
        if (self.retired or self.phase != "recorded"
                or type(self.acknowledgement) is not LocalPairRecord
                or self.runtime.entry is not entry or entry.disabled_by is not None
                or is_retired_entry(entry)
                or _coordinates(self.runtime, entry) != self.coordinates
                or self.runtime.surface_registration_retirement is not self.fence
                or self.fence.revision != self.fence_revision
                or self.fence.invalidation_count != self.fence_invalidation_count):
            return False
        if self.data is not entry.data:
            # A status poll can replace the data object after the token was
            # persisted but before Home Assistant runs the reload listener.
            if _without_pair_cache(self.data) != _without_pair_cache(entry.data):
                return False
        previous, current = self.options, entry.options
        credential_fields = {
            CONF_API_BASE_URL, CONF_DJCONNECT_INSTALL_TOKEN, CONF_HA_INSTALL_ID,
            "central_api_bootstrap_proof", "bootstrap_proof",
            "central_api_bootstrap_proof_expires_at", "bootstrap_proof_expires_at",
        }
        missing = object()
        changed = {key for key in previous.keys() | current.keys()
                   if previous.get(key, missing) != current.get(key, missing)}
        previous_origin = previous.get(CONF_API_BASE_URL, self.data.get(CONF_API_BASE_URL))
        current_origin = current.get(CONF_API_BASE_URL, self.data.get(CONF_API_BASE_URL))
        token = current.get(CONF_DJCONNECT_INSTALL_TOKEN)
        if (CONF_DJCONNECT_INSTALL_TOKEN not in changed or changed - credential_fields
                or (previous_origin or DEFAULT_API_BASE_URL) != (current_origin or DEFAULT_API_BASE_URL)
                or type(token) is not str or re.fullmatch(r"djci_[A-Za-z0-9_-]{43}", token) is None):
            return False
        self.retired = True
        self.phase = "suspended"
        self.acknowledgement = None
        return True

    async def _retire(self):
        try:
            await self.journal.retire(self.binding, self.entry.entry_id, self.generation)
        except (PersistenceError, PermissionError):
            # Local negative state remains closed. No retry/repair or new epoch.
            self.phase = "retirement_unconfirmed"

    async def reconcile(self):
        try:
            owner_task = asyncio.current_task()
            ack = await self.journal.record(self.binding, self.entry.entry_id,
                self.generation, lambda: not owner_task.cancelling() and self.current())
            if asyncio.current_task().cancelling() or not self.current():
                self.retire()
                return
            # Storage settlement is only a local record, never public authority.
            self.acknowledgement = ack
            self.phase = "recorded"
        except asyncio.CancelledError:
            self.retire()
            raise
        except (PersistenceError, PermissionError):
            self.phase = "unavailable" if not self.retired else self.phase


def local_pair_binding(entry_id, coordinates):
    """Private ordinary journal coordinate; never a normative signed digest."""
    return hashlib.sha256(b"DJC-LOCAL-PAIR-JOURNAL-V1\n" + json.dumps(
        [entry_id, *coordinates[:4]], ensure_ascii=True,
        separators=(",", ":")).encode()).hexdigest()


def _capture_registration(hass, runtime):
    from .surface_registration import PairingRetirement, _coordinates
    entry = getattr(runtime, "entry", None)
    if entry is None or type(getattr(runtime, "surface_registration_retirement", None)) is not PairingRetirement:
        return
    coordinates = _coordinates(runtime, entry)
    device, client, token, installation, actual_token, actual_device = coordinates
    prefix = {"ios": "ios", "macos": "macos", "watchos": "watchos"}.get(client)
    if (prefix is None or type(device) is not str
            or re.fullmatch(r"djconnect-" + prefix + r"-[A-Za-z0-9]{12}", device) is None
            or type(token) is not str or not token or not token.isascii()
            or len(token) > 4096 or token != actual_token or device != actual_device
            or token != token.strip()
            or type(installation) is not str
            or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", installation) is None
            or type(runtime.surface_registration_retirement) is not PairingRetirement):
        return
    try:
        journal = PairJournal(persistence_service(hass))
    except RuntimeError:
        return  # Ordinary pairing remains independent of push availability.
    binding = local_pair_binding(entry.entry_id, coordinates)
    fence = runtime.surface_registration_retirement
    # Ordinary pairing can be recorded after assignment fenced the earlier
    # passive family. Only changes after this capture retire this record.
    return PairRegistration(hass, runtime, entry, coordinates, binding, journal, fence,
                            fence.revision, fence.invalidation_count)


def persist_pair_cache(runtime, update_entry, *, field, value):
    """Carry the settled pair acknowledgement across one known cache write."""
    if field not in _PAIR_CACHE_FIELDS:
        raise ValueError("Pair cache field is not allowed")
    entry = runtime.entry
    original = getattr(runtime, "surface_pair_registration", None)
    expected = dict(getattr(entry, "data", {}) or {})
    keeps_lineage = field == CONF_LAST_DEVICE_STATUS
    if field == CONF_LAST_PUSH_STATUS:
        previous_push = _push_status_authority(expected.get(CONF_LAST_PUSH_STATUS))
        keeps_lineage = previous_push is not None and previous_push == _push_status_authority(value)
    expected[field] = value
    preserve = (type(original) is PairRegistration and original.phase == "recorded"
                and type(original.acknowledgement) is LocalPairRecord
                and original.current())
    update_entry(entry, data=expected.copy())
    if (preserve and runtime.surface_pair_registration is original
            and entry.data is not original.data and entry.options is original.options
            and dict(entry.data) == expected):
        # Existing operations keep the old reference and remain fenced.
        # Keep the durable binding and generation, with no new journal write.
        lineage = original.credential_cache_lineage if keeps_lineage else object()
        successor = replace(original, tasks=set(), credential_cache_lineage=lineage)
        runtime.surface_pair_registration = successor
        if not successor.current():
            runtime.surface_pair_registration = original


async def async_restore_pair_registration(hass, runtime):
    """Restore an original recorded pair without inserting or renewing it."""
    from .native_widget_reenrollment import read_widget_epoch
    from .surface_push_contract import SurfacePushError

    for attempt in range(2):
        if getattr(runtime, "surface_pair_registration", None) is not None:
            return
        record = _capture_registration(hass, runtime)
        if record is None:
            return
        try:
            ack = await record.journal.read_recorded(record.binding, record.entry.entry_id)
            if ack is None:
                restored = await read_widget_epoch(record)
                if restored is not None:
                    widget_record, ack = restored
                    # Keep the original setup-time ownership snapshot.
                    record.binding = widget_record.binding
                    record.widget_only = True
        except (PersistenceError, PermissionError, SurfacePushError):
            return
        if ack is None or getattr(runtime, "surface_pair_registration", None) is not None:
            return
        runtime.surface_pair_registration = record
        if record.current(during_setup=True):
            record.acknowledgement = ack
            record.generation = ack.auth_generation
            record.phase = "recorded"
            return
        # A concurrent status cache write can swap only entry.data before
        # there is a settled registration for persist_pair_cache to carry.
        # Retry the durable read once with a fresh strict snapshot.
        retry = (attempt == 0 and record.entry.data is not record.data
                 and record.current(during_setup=True, _allow_pair_cache_replacement=True))
        runtime.surface_pair_registration = None
        if not retry:
            return


def schedule_pair_registration(hass, runtime):
    """Settle a newly validated ordinary pair against its captured runtime."""
    record = _capture_registration(hass, runtime)
    if record is None:
        return
    previous = getattr(runtime, "surface_pair_registration", None)
    if type(previous) is PairRegistration:
        if previous.binding == record.binding or (previous.widget_only and previous.coordinates == record.coordinates):
            return  # Duplicate/retry/late response cannot renew or resurrect.
        previous.retire()
    runtime.surface_pair_registration = record
    if not record.current():
        record.retire()
        return
    record.schedule(record.reconcile())


# These are private in-process witnesses, never serialized FlowResult fields.
_FLOW_OWNER = "_surface_pair_flow_owner"
_PENDING_ORIGIN = "_surface_pair_original_validation"
_PENDING_CONTEXTS = "config_flow_app_pairing_pending"
_HANDOFF_STATUS = "config_flow_app_pairing_handoff_status"


def _pair_tuple(data):
    return (data.get("device_id"), data.get("client_type"), data.get("device_token"),
            data.get(CONF_HA_INSTALL_ID))


def _flow_owner(context):
    reference = context.get(_FLOW_OWNER)
    return reference() if isinstance(reference, weakref.ReferenceType) else None


@dataclass(repr=False)
class PendingPairOrigin:
    """Original successful pending POST, transferred by its actual native flow."""

    context: dict
    received: dict
    owner: object
    flow_id: str
    pair_code: str
    coordinates: tuple
    prior_entries: tuple
    phase: str = "pending"
    pairing: object = None

    def retire(self):
        if self.phase != "consumed":
            self.phase = "retired"

    def pending_current(self, flow):
        pending = flow.hass.data.get("djconnect", {}).get(_PENDING_CONTEXTS, {})
        return (self.phase == "pending" and self.owner() is flow
                and flow.flow_id == self.flow_id
                and pending.get(self.pair_code) is self.context
                and _flow_owner(self.context) is flow
                and self.context.get("flow_id") == self.flow_id
                and self.context.get(_PENDING_ORIGIN) is self
                and self.context.get("pairing_received") is self.received
                and _pair_tuple(self.received) == self.coordinates)

    def handoff(self, flow):
        if not self.pending_current(flow) or _pair_tuple(flow._pairing) != self.coordinates:
            self.retire()
            return False
        self.pairing = flow._pairing
        self.phase = "handoff"
        waiters = flow.hass.data["djconnect"].setdefault(_HANDOFF_STATUS, weakref.WeakValueDictionary())
        waiters[self.flow_id] = self
        return True

    def handoff_current(self, flow):
        return (self.phase == "handoff" and self.owner() is flow
                and flow.flow_id == self.flow_id and flow._surface_pending_origin is self
                and flow._pairing is self.pairing and _pair_tuple(self.pairing) == self.coordinates)

    def consume_created(self, flow, entry):
        # Consume before any subsequent scheduling/await, including on failure.
        valid = (self.phase == "handoff" and self.owner() is flow
                 and flow.flow_id == self.flow_id and flow._pairing is self.pairing
                 and _pair_tuple(flow._pairing) == self.coordinates)
        self.phase = "consumed"
        task = asyncio.current_task()
        if (not valid or entry is None or (task is not None and task.cancelling())
                or flow.hass.is_stopping or entry.disabled_by is not None
                or entry.state.value != "loaded"
                or any(entry is old for old in self.prior_entries)):
            return None
        if _pair_tuple({**entry.data, **entry.options}) != self.coordinates:
            return None
        runtime = flow.hass.data.get("djconnect", {}).get(entry.entry_id)
        if runtime is None or runtime.entry is not entry:
            return None
        # The existing scheduler independently requires the exact loaded entry,
        # runtime/auth/data/fence, then checks them across FULL SQL settlement.
        return runtime


def is_pending_app_pair_status(hass, *, device_id, client_type, authorization):
    """Recognize only the exact accepted receipt while its setup flow is pending."""
    if client_type not in ("ios", "macos", "watchos") or not isinstance(device_id, str):
        return False
    if (not isinstance(authorization, str) or not authorization.startswith("Bearer ")
            or not authorization.isascii() or not 7 < len(authorization) <= 4103
            or getattr(hass, "is_stopping", False)):
        return False
    domain = hass.data.get("djconnect", {})
    contexts = domain.get(_PENDING_CONTEXTS, {})
    originals = (context.get(_PENDING_ORIGIN) for context in contexts.values() if type(context) is dict)
    handoffs = tuple(domain.get(_HANDOFF_STATUS, {}).values())
    for origin in (*originals, *handoffs):
        if type(origin) is not PendingPairOrigin or origin.coordinates[:2] != (device_id, client_type):
            continue
        flow = origin.owner()
        token = origin.coordinates[2]
        if (flow is not None and flow.hass is hass and isinstance(token, str) and token.isascii()
                and hmac.compare_digest(authorization[7:], token)
                and (origin.pending_current(flow) or origin.handoff_current(flow))):
            return True
    return False


def pending_context_for_flow(flow, pending, pair_code):
    """Do not carry a previous flow's token/receipt across pair-code reuse."""
    context = pending.get(pair_code)
    owner = _flow_owner(context) if type(context) is dict else None
    if (type(context) is not dict or context.get("flow_id") != flow.flow_id
            or (owner is not None and owner is not flow)):
        if type(context) is dict:
            old = context.get(_PENDING_ORIGIN)
            if type(old) is PendingPairOrigin:
                old.retire()
        context = {}
        pending[pair_code] = context
    transferred = getattr(flow, "_surface_pending_origin", None)
    if (type(transferred) is PendingPairOrigin and transferred.phase == "handoff"
            and context is not transferred.context):
        transferred.retire()
        flow._surface_pending_origin = None
    # Untagged legacy RAM input may still finish ordinary pairing, but never
    # acquires an origin by being read. Only a new validated POST creates one.
    context[_FLOW_OWNER] = weakref.ref(flow)
    return context


def note_pending_pair(hass, context, received):
    """Call only after actual pending PairView code/type/device validation."""
    flow = _flow_owner(context)
    if flow is None or flow.hass is not hass or flow.flow_id != context.get("flow_id"):
        return received
    previous = context.get(_PENDING_ORIGIN)
    if type(previous) is PendingPairOrigin:
        if (previous.pending_current(flow)
                and previous.coordinates == _pair_tuple(received)):
            # Keep the same original object on a duplicate; optional ordinary
            # metadata may change without renewing the original validation.
            previous.received.update(received)
            return previous.received
        previous.retire()
        return received  # No replacement marker after conflict/unknown outcome.
    entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if not callable(entries):
        return received
    context["pairing_received"] = received
    context[_PENDING_ORIGIN] = PendingPairOrigin(context, received, weakref.ref(flow),
        flow.flow_id, context["pair_code"], _pair_tuple(received), tuple(entries("djconnect")))
    return received


def capture_pending_origin(flow, pair_code):
    """Capture the original object before async_set_unique_id, never its copy."""
    context = flow.hass.data.get("djconnect", {}).get(_PENDING_CONTEXTS, {}).get(pair_code)
    origin = context.get(_PENDING_ORIGIN) if type(context) is dict else None
    previous = getattr(flow, "_surface_pending_origin", None)
    if type(previous) is PendingPairOrigin and previous is not origin:
        previous.retire()
    if type(origin) is not PendingPairOrigin or not origin.pending_current(flow):
        return None
    return origin


def clear_pending_context(flow, pair_code):
    pending = flow.hass.data.get("djconnect", {}).get(_PENDING_CONTEXTS, {})
    context = pending.get(pair_code)
    owner = _flow_owner(context) if type(context) is dict else None
    if (type(context) is not dict or context.get("flow_id") != flow.flow_id
            or (owner is not None and owner is not flow)):
        return
    origin = context.get(_PENDING_ORIGIN)
    if type(origin) is PendingPairOrigin and origin.phase != "handoff":
        origin.retire()
    pending.pop(pair_code, None)


def abandon_pending_flow(flow):
    """Native flow removal retires untransferred work synchronously."""
    origin = getattr(flow, "_surface_pending_origin", None)
    if type(origin) is PendingPairOrigin:
        origin.retire()
    flow._surface_pending_origin = None
    pending = flow.hass.data.get("djconnect", {}).get(_PENDING_CONTEXTS, {})
    for code, context in tuple(pending.items()):
        if type(context) is dict and _flow_owner(context) is flow:
            original = context.get(_PENDING_ORIGIN)
            if type(original) is PendingPairOrigin:
                original.retire()
            pending.pop(code, None)
