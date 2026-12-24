"""Current Live Activity consent for one original paired iOS installation."""

from dataclasses import dataclass, field
import hashlib

from .direct_rich_wire import HASH, canonical, original_uuid
from .native_widget_consent import validate_native_consent_operation
from .surface_pair_journal import local_pair_binding
from .surface_push_contract import require


@dataclass(frozen=True)
class LiveActivityConsentGeneration:
    operation_id: str
    revision: int
    pair_scope: tuple = field(repr=False)


def _pair_scope(pair):
    acknowledgement = pair.acknowledgement
    return (pair.registration.binding, pair.entry.entry_id,
        acknowledgement.auth_generation, acknowledgement.instance_id)


def _ordinary_binding(pair):
    return local_pair_binding(pair.entry.entry_id, pair.registration.coordinates)


def activity_epoch(pair):
    """Opaque Activity coordinate. Only assert_activity_binding proves it current."""
    binding, _, generation, instance = _pair_scope(pair)
    return hashlib.sha256(b"DJC-LIVE-ACTIVITY-CONSENT-EPOCH-V2\n" + canonical([
        _ordinary_binding(pair), binding, instance, generation, "recorded",
    ])).hexdigest()


def assert_activity_binding(tx, pair):
    """Prove the current local generation. A Widget choice grants no Activity rights."""
    acknowledgement = pair.acknowledgement
    binding = pair.registration.binding
    original = tx.fetchone(
        """SELECT 1 FROM djconnect_surface_pairs p
           JOIN djconnect_surface_pair_store s ON s.singleton=1
           WHERE p.binding=? AND p.entry_id=? AND p.auth_generation=?
           AND p.state='recorded' AND s.instance_id=?""",
        (binding, pair.entry.entry_id, acknowledgement.auth_generation, acknowledgement.instance_id),
    )
    require(original is not None, "native_pair_changed", 403)
    if pair.registration.widget_only:
        mapped = tx.fetchone(
            """SELECT 1 FROM djconnect_native_widget_epochs
               WHERE ordinary_binding=? AND native_binding=? AND entry_id=?""",
            (_ordinary_binding(pair), binding, pair.entry.entry_id),
        )
        require(mapped is not None, "native_pair_changed", 403)


def _current_choice(tx, pair):
    assert_activity_binding(tx, pair)
    row = tx.fetchone(
        """SELECT enabled, revision, operation_id
           FROM djconnect_native_live_activity_consent
           WHERE local_binding=? ORDER BY revision DESC LIMIT 1""", (pair.registration.binding,),
    )
    require(row is None or original_uuid(row[2]), "native_pair_changed", 403)
    return tuple(row) if row is not None else (0, 0, None)


async def _transaction(pair, apply, *, service_current, write=False):
    def authorized():
        return service_current() and pair.current()

    require(authorized(), "native_pair_changed", 403)
    choice = await pair.persistence.async_in_transaction(
        apply, authorize=authorized, finalize_authorize=authorized, require_full_sync=write,
    )
    require(authorized(), "native_pair_changed", 403)
    return choice


async def live_activity_consent_generation(pair, *, service_current, expected=None):
    """Read the exact enabled generation under the ordinary durable pair fence."""
    def read(tx):
        enabled, revision, generation = _current_choice(tx, pair)
        require(enabled == 1 and generation is not None,
                "native_live_activity_consent_required", 403)
        current = LiveActivityConsentGeneration(generation, revision, _pair_scope(pair))
        require(expected is None or expected == current,
                "native_live_activity_consent_required", 403)
        return current

    return await _transaction(pair, read, service_current=service_current)


async def require_live_activity_withdrawal(pair, enabled, operation_id, *, service_current):
    """Only the durable next OFF can withdraw this precise earlier ON."""
    def read(tx):
        require(enabled.pair_scope == _pair_scope(pair), "native_live_activity_consent_required", 403)
        require(_withdrawal_rows(tx, pair, enabled.revision) == ((enabled.revision, 1, enabled.operation_id),
            (enabled.revision + 1, 0, operation_id)), "native_live_activity_consent_required", 403)

    await _transaction(pair, read, service_current=service_current)


def _withdrawal_rows(tx, pair, prior_revision):
    _current_choice(tx, pair)  # Authenticated durable original PairJournal scope.
    return tuple(map(tuple, tx.fetchall(
        """SELECT revision, enabled, operation_id FROM djconnect_native_live_activity_consent
           WHERE local_binding=? AND revision IN (?,?) ORDER BY revision""",
        (pair.registration.binding, prior_revision, prior_revision + 1),
    )))


async def live_activity_withdrawn_generation(pair, *, operation_id, revision, service_current):
    """Read the exact earlier ON belonging to this committed OFF, even after restart."""
    require(type(revision) is int and revision > 1, "native_live_activity_consent_required", 403)

    def read(tx):
        rows = _withdrawal_rows(tx, pair, revision - 1)
        require(len(rows) == 2 and rows[0][:2] == (revision - 1, 1)
            and rows[1] == (revision, 0, operation_id), "native_live_activity_consent_required", 403)
        return LiveActivityConsentGeneration(rows[0][2], revision - 1, _pair_scope(pair))

    return await _transaction(pair, read, service_current=service_current)


async def live_activity_consent(pair, *, service_current, enabled=None, operation_id=None, expected_revision=None,
                                contract_version=1, expected_epoch=None):
    """Read or compare-and-set intent without granting authority to send push."""
    write = operation_id is not None
    require(type(contract_version) is int and contract_version in (1, 2), "invalid_request")
    require(not pair.registration.widget_only or contract_version == 2, "rich_unavailable", 503)
    epoch = activity_epoch(pair) if contract_version == 2 else None
    if write and contract_version == 2:
        require(type(expected_epoch) is str and HASH.fullmatch(expected_epoch), "invalid_request")
    else:
        require(expected_epoch is None, "invalid_request")
    if write:
        validate_native_consent_operation(enabled, expected_revision, operation_id)

    def apply(tx):
        current = _current_choice(tx, pair)
        if not write:
            return current
        require(expected_epoch == epoch, "native_live_activity_consent_epoch_changed", 409)
        next_choice = (int(enabled), expected_revision + 1, operation_id)
        if current == next_choice:
            return current

        binding = pair.registration.binding
        if contract_version == 2:
            used = tx.fetchone(
                """SELECT 1 FROM djconnect_native_live_activity_consent c
                   JOIN djconnect_surface_pairs p ON p.binding=c.local_binding
                   WHERE p.entry_id=? AND c.operation_id=? LIMIT 1""", (pair.entry.entry_id, operation_id))
        else:
            used = tx.fetchone(
                "SELECT 1 FROM djconnect_native_live_activity_consent WHERE local_binding=? AND operation_id=?",
                (binding, operation_id))
        require(used is None and current[1] == expected_revision, "native_live_activity_consent_conflict", 409)
        tx.execute(
            """INSERT INTO djconnect_native_live_activity_consent(local_binding, operation_id, enabled, revision)
               VALUES(?,?,?,?)""",
            (binding, operation_id, int(enabled), expected_revision + 1),
        )
        return next_choice

    choice = await _transaction(pair, apply, service_current=service_current, write=write)
    response = {"contract_version": contract_version, "enabled": bool(choice[0]), "revision": choice[1]}
    if contract_version == 2:
        response["consent_epoch"] = epoch
        if pair.registration.widget_only:
            response["activity_transport_epoch"] = epoch
    if write or (contract_version == 2 and choice[1] > 0):
        response["operation_id"] = choice[2]
    return response
