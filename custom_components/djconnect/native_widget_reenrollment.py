"""Explicit Widget enrollment on the ordinary pair after terminal retirement."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import uuid

from .const import DOMAIN
from .direct_rich_wire import canonical
from .native_widget_consent import WidgetConsent
from .persistence import PERSISTENCE_SERVICE_KEY
from .surface_pair_journal import LocalPairRecord, PairRegistration, _capture_registration, _uuid
from .surface_push_contract import require
from .surface_registration import RegistrationReadError, observe_widget_enrollment_pair

REVOKED = "native_widget_registration_revoked"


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


def _has_terminal_original(tx, ordinary, epoch):
    entry_id = ordinary.entry.entry_id
    exact = tx.fetchone(
        "SELECT auth_generation FROM djconnect_surface_pairs WHERE entry_id=? AND binding=? AND state='retired'",
        (entry_id, ordinary.binding),
    )
    if exact is not None:
        return _uuid(exact[0])
    # A previous native incarnation can differ from the still-authenticated
    # ordinary pair. Only a single exact entry tombstone is unambiguous when
    # there is no newer purpose-bound epoch for this ordinary identity.
    if epoch is not None:
        return epoch[2] == "retired"
    rows = tx.fetchall(
        "SELECT auth_generation FROM djconnect_surface_pairs WHERE entry_id=? AND state='retired' LIMIT 2",
        (entry_id,),
    )
    return len(rows) == 1 and _uuid(rows[0][0])


async def enroll_or_restore_widget(hass, headers, *, enabled, operation_id, expected_revision, service_current):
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
        epoch = _last_widget_epoch(tx, ordinary)
        if epoch is not None and epoch[2] == "recorded":
            require(not (type(previous) is PairRegistration and previous.binding == epoch[0] and previous.retired),
                    "native_widget_registration_unavailable", 503)
            return _widget_record(ordinary, epoch, _store_identity(tx))[0], None
        require(tx.fetchone(
            "SELECT 1 FROM djconnect_surface_pairs WHERE entry_id=? AND state='recorded'", (entry.entry_id,),
        ) is None, "native_widget_registration_unavailable", 503)
        require(_has_terminal_original(tx, ordinary, epoch), "native_widget_registration_unavailable", 503)
        if not fresh:
            require(False, REVOKED, 409)
        require(tx.fetchone(
            "SELECT 1 FROM djconnect_native_widget_consent c "
            "JOIN djconnect_surface_pairs p ON p.binding=c.local_binding WHERE p.entry_id=? AND c.operation_id=?",
            (entry.entry_id, operation_id),
        ) is None, "native_widget_consent_conflict", 409)
        binding = hashlib.sha256(b"DJC-WIDGET-ENROLLMENT-EPOCH-V1\n"
                                 + canonical([ordinary.binding, candidate])).hexdigest()
        instance_id = _store_identity(tx)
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
        return _widget_record(ordinary, row, instance_id)[0], WidgetConsent(True, 1)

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
