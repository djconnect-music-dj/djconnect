"""Explicit Widget enrollment on the ordinary pair after terminal retirement."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import uuid

from .const import DOMAIN
from .direct_rich_wire import canonical
from .native_widget_consent import WidgetConsent, read_widget_consent_in_transaction
from .native_widget_consent_epoch import EPOCH_CHANGED, EPOCH_REQUIRED, REVOKED, WidgetEpochRetired, adopt, adoption, epoch_ref
from .persistence import PERSISTENCE_SERVICE_KEY
from .surface_pair_journal import LocalPairRecord, PairRegistration, _capture_registration, _uuid
from .surface_push_contract import require
from .surface_registration import RegistrationReadError, observe_widget_enrollment_pair



def _last_widget_epoch(tx, ordinary):
    row = tx.fetchone(
        "SELECT p.binding,p.auth_generation,p.state FROM djconnect_native_widget_epochs e "
        "JOIN djconnect_surface_pairs p ON p.binding=e.native_binding AND p.entry_id=e.entry_id "
        "WHERE e.ordinary_binding=? AND e.entry_id=?", (ordinary.binding, ordinary.entry.entry_id),
    )
    if row is not None:
        require(_uuid(row[1]) and row[2] in {"recorded", "retired"}, "native_widget_registration_unavailable", 503)
    return row


def _store_identity(tx):
    identity = tx.fetchone("SELECT instance_id FROM djconnect_surface_pair_store WHERE singleton=1")
    require(identity is not None and _uuid(identity[0]), "native_widget_registration_unavailable", 503)
    return identity[0]


def _widget_record(ordinary, row, instance_id):
    binding, generation, _ = row
    receipt = LocalPairRecord(instance_id, generation)
    return replace(ordinary, binding=binding, generation=generation, widget_only=True,
                   acknowledgement=receipt, phase="recorded"), receipt


async def read_widget_epoch(ordinary):
    """Restore only the exact previously recorded Widget-only epoch from SQLite."""
    def read(tx):
        row = _last_widget_epoch(tx, ordinary)
        if row is None or row[2] != "recorded":
            return None
        return _widget_record(ordinary, row, _store_identity(tx))

    return await ordinary.journal.persistence.async_in_transaction(read)


async def retire_unpublished_widget_epoch(pair, consent, current):
    """Fence interrupted first trust without retiring the ordinary device."""
    registration = pair.registration
    if not registration.widget_only:
        return
    binding = registration.binding
    entry_id = pair.entry.entry_id
    ordinary = _capture_registration(pair.hass, pair.runtime)
    if ordinary is None:
        return

    def retire(tx):
        row = _last_widget_epoch(tx, ordinary)
        if (row is None or tuple(row) != (binding, registration.generation, "recorded")
                or read_widget_consent_in_transaction(tx, pair) != consent):
            return False
        # Core stages every issuer request before publication. Leave any
        # scope with an issuer operation to its existing recovery path.
        if tx.fetchone("SELECT 1 FROM djconnect_native_pair_retirements WHERE local_binding=? LIMIT 1", (binding,)):
            return False
        tx.execute("UPDATE djconnect_surface_pairs SET state='retired' WHERE binding=? AND entry_id=?",
                   (binding, entry_id))
        return True

    retired = await pair.persistence.async_in_transaction(
        retire, authorize=current, finalize_authorize=current, require_full_sync=True,
    )
    if retired:
        registration.retire(already_committed=True)


def _terminal_original(tx, ordinary, epoch):
    entry_id = ordinary.entry.entry_id
    if epoch is not None:
        return epoch if epoch[2] == "retired" else None
    exact = tx.fetchone(
        "SELECT binding,auth_generation,state FROM djconnect_surface_pairs WHERE entry_id=? AND binding=? AND state='retired'",
        (entry_id, ordinary.binding),
    )
    if exact is not None:
        return exact if _uuid(exact[1]) else None
    # A previous native incarnation can differ from the still-authenticated
    # ordinary pair. Only a sole current-entry tombstone is unambiguous.
    rows = tx.fetchall(
        "SELECT binding,auth_generation,state FROM djconnect_surface_pairs WHERE entry_id=? AND state='retired' LIMIT 2",
        (entry_id,),
    )
    return rows[0] if len(rows) == 1 and _uuid(rows[0][1]) else None


async def enroll_or_restore_widget(hass, headers, *, enabled, operation_id, expected_revision, service_current,
                                 contract_version=1, expected_epoch=None):
    """Read closed state, or commit one new Widget-only epoch for a fresh ON."""
    from .native_pair_enrollment import _read_entry

    try:
        observed = observe_widget_enrollment_pair(hass, headers)
    except RegistrationReadError as error:
        require(False, "native_widget_registration_unavailable", error.status)
    ordinary = _capture_registration(hass, observed.runtime)
    require(ordinary is not None, "native_widget_registration_unavailable", 503)
    previous = getattr(observed.runtime, "surface_pair_registration", None)
    if type(previous) is PairRegistration and not previous.retired and previous.phase != "recorded":
        require(False, "native_widget_registration_unavailable", 503)
    entry = observed.entry
    fence = observed.fence
    invalidations = fence.invalidation_count
    persistence = ordinary.journal.persistence
    readiness = persistence.readiness

    def current():
        return (service_current() and observed.current(hass, allow_retired=True)
                and fence.invalidation_count == invalidations and persistence.readiness is readiness
                and hass.data.get(DOMAIN, {}).get(PERSISTENCE_SERVICE_KEY) is persistence)

    saved = await hass.async_add_executor_job(
        _read_entry, hass.config.path(".storage", "core.config_entries"),
        entry.entry_id, observed.coordinates,
    )
    require(saved and current(), "native_widget_registration_unavailable", 503)
    fresh = enabled is True and type(expected_revision) is int and expected_revision == 0 and _uuid(operation_id)
    candidate = str(uuid.uuid4()) if fresh else None

    def resolve(tx):
        if contract_version == 1 and operation_id is not None:
            require(adoption(tx, ordinary.binding) is None, EPOCH_REQUIRED, 409)
        epoch = _last_widget_epoch(tx, ordinary)
        if epoch is not None and epoch[2] == "recorded":
            require(not (type(previous) is PairRegistration and previous.binding == epoch[0] and previous.retired),
                    "native_widget_registration_unavailable", 503)
            return _widget_record(ordinary, epoch, _store_identity(tx))[0], None
        require(tx.fetchone(
            "SELECT 1 FROM djconnect_surface_pairs WHERE entry_id=? AND state='recorded'", (entry.entry_id,),
        ) is None, "native_widget_registration_unavailable", 503)
        terminal = _terminal_original(tx, ordinary, epoch)
        require(terminal is not None, "native_widget_registration_unavailable", 503)
        instance_id = _store_identity(tx)
        terminal_epoch = None
        if contract_version == 2:
            terminal_epoch = epoch_ref(ordinary.binding, terminal[0], instance_id, terminal[1], "retired")
            if operation_id is not None:
                require(expected_epoch == terminal_epoch, EPOCH_CHANGED, 409)
            if not fresh:
                raise WidgetEpochRetired(terminal_epoch)
        if not fresh:
            require(False, REVOKED, 409)
        require(tx.fetchone(
            "SELECT 1 FROM djconnect_native_widget_consent c "
            "JOIN djconnect_surface_pairs p ON p.binding=c.local_binding WHERE p.entry_id=? AND c.operation_id=?",
            (entry.entry_id, operation_id),
        ) is None, "native_widget_consent_conflict", 409)
        binding = hashlib.sha256(b"DJC-WIDGET-ENROLLMENT-EPOCH-V1\n"
                                 + canonical([ordinary.binding, candidate])).hexdigest()
        proof = ordinary.journal.record_in_transaction(tx, binding, entry.entry_id, candidate)
        require(proof.instance_id == instance_id and proof.auth_generation == candidate,
                "native_widget_registration_unavailable", 503)
        tx.execute(
            "INSERT INTO djconnect_native_widget_epochs VALUES (?,?,?) "
            "ON CONFLICT(ordinary_binding) DO UPDATE SET native_binding=excluded.native_binding",
            (ordinary.binding, binding, entry.entry_id),
        )
        tx.execute("INSERT INTO djconnect_native_widget_consent VALUES (?,?,1,1)", (binding, operation_id))
        row = (binding, candidate, "recorded")
        next_epoch = None
        if contract_version == 2:
            adopt(tx, ordinary.binding, binding, operation_id, terminal_epoch)
            next_epoch = epoch_ref(ordinary.binding, binding, instance_id, candidate, "recorded")
        return _widget_record(ordinary, row, instance_id)[0], WidgetConsent(True, 1, next_epoch)

    record, consent = await persistence.async_in_transaction(
        resolve, authorize=current, finalize_authorize=current, require_full_sync=fresh,
    )
    require(current(), "native_widget_registration_unavailable", 503)
    original = getattr(observed.runtime, "surface_pair_registration", None)
    if type(original) is PairRegistration and original.current() and original.phase == "recorded":
        require(original.binding == record.binding, "native_pair_changed", 403)
    else:
        observed.runtime.surface_pair_registration = record
    return consent
