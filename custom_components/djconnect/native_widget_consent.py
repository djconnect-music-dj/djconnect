"""Durable WidgetKit choice for one original ordinary pairing."""

from dataclasses import dataclass, replace
import uuid

from .native_widget_consent_epoch import EPOCH_CHANGED, EPOCH_REQUIRED, adopt, adoption, recorded_epoch
from .surface_pair_journal import local_pair_binding
from .surface_push_contract import require

_MAX_REVISION = 9_007_199_254_740_991


@dataclass(frozen=True)
class WidgetConsent:
    enabled: bool
    revision: int
    epoch: str | None = None

    def wire(self):
        if self.epoch is not None:
            return {"contract_version": 2, "enabled": self.enabled, "revision": self.revision,
                    "consent_epoch": self.epoch}
        return {"contract_version": 1, "enabled": self.enabled, "revision": self.revision}


def _ordinary_binding(pair):
    return local_pair_binding(pair.entry.entry_id, pair.registration.coordinates)


def read_widget_consent_in_transaction(tx, pair):
    binding = pair.registration.binding
    identity = tx.fetchone("SELECT instance_id FROM djconnect_surface_pair_store WHERE singleton=1")
    row = tx.fetchone(
        "SELECT entry_id,auth_generation,state FROM djconnect_surface_pairs WHERE binding=?", (binding,))
    acknowledgement = pair.acknowledgement
    require(identity and identity[0] == acknowledgement.instance_id
            and row and tuple(row) == (pair.entry.entry_id, acknowledgement.auth_generation, "recorded"),
            "native_pair_changed", 403)
    current = tx.fetchone(
        "SELECT enabled,revision FROM djconnect_native_widget_consent "
        "WHERE local_binding=? ORDER BY revision DESC LIMIT 1", (binding,))
    return WidgetConsent(bool(current[0]), current[1]) if current else WidgetConsent(False, 0)


async def read_widget_consent(pair, *, contract_version=1):
    require(pair.current(), "native_pair_changed", 403)
    consent = await pair.persistence.async_in_transaction(lambda tx: read_widget_consent_in_transaction(tx, pair))
    require(pair.current(), "native_pair_changed", 403)
    if contract_version == 2:
        return replace(consent, epoch=recorded_epoch(pair, _ordinary_binding(pair)))
    return consent


def transition_replay(tx, *, managed, binding, current_epoch, current, expected_epoch, enabled,
                      operation_id, expected_revision):
    if (managed is None or managed.native_binding != binding or managed.operation_id != operation_id
            or not managed.predecessor_epoch or managed.predecessor_epoch != expected_epoch
            or enabled is not True or expected_revision != 0 or current != WidgetConsent(True, 1)):
        return None
    row = tx.fetchone("SELECT enabled,revision FROM djconnect_native_widget_consent "
                      "WHERE local_binding=? AND operation_id=?", (binding, operation_id))
    return replace(current, epoch=current_epoch) if row is not None and tuple(row) == (1, 1) else None


def _validate_epoch(tx, pair, ordinary, managed, current, *, enabled, operation_id, expected_revision, expected_epoch):
    if expected_epoch is None:
        require(managed is None, EPOCH_REQUIRED, 409)
        return None, None
    binding = pair.registration.binding
    require(managed is None or managed.native_binding == binding, "native_widget_registration_unavailable", 503)
    current_epoch = recorded_epoch(pair, ordinary)
    if expected_epoch == current_epoch:
        return current_epoch, None
    replay = transition_replay(tx, managed=managed, binding=binding, current_epoch=current_epoch,
        current=current, expected_epoch=expected_epoch, enabled=enabled, operation_id=operation_id,
        expected_revision=expected_revision)
    require(replay is not None, EPOCH_CHANGED, 409)
    return current_epoch, replay


def _validate_write(tx, pair, *, enabled, operation_id, expected_revision, expected_epoch):
    binding = pair.registration.binding
    current = read_widget_consent_in_transaction(tx, pair)
    ordinary = _ordinary_binding(pair)
    managed = adoption(tx, ordinary)
    epoch, replay = _validate_epoch(tx, pair, ordinary, managed, current, enabled=enabled,
        operation_id=operation_id, expected_revision=expected_revision, expected_epoch=expected_epoch)
    if replay is not None:
        return ordinary, managed, epoch, replay
    previous = tx.fetchone("SELECT enabled,revision FROM djconnect_native_widget_consent "
                          "WHERE local_binding=? AND operation_id=?", (binding, operation_id))
    revision = expected_revision + 1
    if previous is not None:
        require(tuple(previous) == (int(enabled), revision)
                and (epoch is None or (managed is not None and current == WidgetConsent(enabled, revision))),
                "native_widget_consent_conflict", 409)
        return ordinary, managed, epoch, WidgetConsent(enabled, revision, epoch)
    require(current.revision == expected_revision, "native_widget_consent_conflict", 409)
    return ordinary, managed, epoch, None


def validate_native_consent_operation(enabled, expected_revision, operation_id):
    require(type(enabled) is bool and type(expected_revision) is int
            and 0 <= expected_revision < _MAX_REVISION and type(operation_id) is str
            and len(operation_id) == 36, "invalid_request")
    try:
        identifier = uuid.UUID(operation_id)
    except ValueError:
        require(False, "invalid_request")
    require(str(identifier) == operation_id and identifier.version == 4, "invalid_request")


async def preflight_widget_consent(pair, *, enabled, operation_id, expected_revision, expected_epoch=None):
    """Reject wrong epochs before disturbing any in-memory delivery authority."""
    validate_native_consent_operation(enabled, expected_revision, operation_id)
    require(pair.current(), "native_pair_changed", 403)
    intent = dict(enabled=enabled, operation_id=operation_id, expected_revision=expected_revision,
                  expected_epoch=expected_epoch)
    _, _, _, replay = await pair.persistence.async_in_transaction(lambda tx: _validate_write(tx, pair, **intent))
    require(pair.current(), "native_pair_changed", 403)
    return replay


async def write_widget_consent(pair, *, enabled, operation_id, expected_revision, expected_epoch=None):
    """Compare the exact epoch/revision, then commit and read back one choice."""
    validate_native_consent_operation(enabled, expected_revision, operation_id)
    require(pair.current(), "native_pair_changed", 403)
    binding = pair.registration.binding

    def write(tx):
        ordinary, managed, epoch, replay = _validate_write(tx, pair, enabled=enabled,
            operation_id=operation_id, expected_revision=expected_revision, expected_epoch=expected_epoch)
        if replay is not None:
            return replay
        revision = expected_revision + 1
        # An off intent at an already-off revision must fence any queued on intent.
        tx.execute(
            "INSERT INTO djconnect_native_widget_consent(local_binding,operation_id,enabled,revision) "
            "VALUES(?,?,?,?)", (binding, operation_id, int(enabled), revision))
        if epoch is not None and managed is None:
            adopt(tx, ordinary, binding, operation_id)
        return WidgetConsent(enabled, revision, epoch)

    result = await pair.persistence.async_in_transaction(
        write, authorize=pair.current, finalize_authorize=pair.current, require_full_sync=True)
    require(pair.current(), "native_pair_changed", 403)
    return result
