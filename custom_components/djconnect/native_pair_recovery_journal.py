"""Durable compare-and-swap journal for explicit native pair recovery."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

from .native_pair_recovery_data import (
    PRECOMMIT,
    PRECOMMIT_TERMINAL,
    Phase,
    RecoveryRecord,
    Scope,
    _digest,
    _generation,
    _require,
)
from .direct_rich_wire import canonical
from .persistence.service import PersistenceService, PersistenceTransaction
from .surface_pair_journal import PairJournal

_SELECT = (
    "SELECT entry_digest, original_generation, revision, phase, record_json, challenge_digest "
    "FROM djconnect_native_pair_recovery WHERE operation_id=?"
)

_EDGES = {
    Phase.CHALLENGE: (Phase.CONFIRMED, ("confirmation_digest",)),
    Phase.CONFIRMED: (Phase.STAGED, ("staged_receipt_digest",)),
    Phase.STAGED: (Phase.COMMITTING, ()),
    Phase.COMMITTING: (Phase.UNKNOWN, ()),
}


def recovery_entry_digest(entry_id: str) -> str:
    return hashlib.sha256(
        b"DJC-NATIVE-PAIR-RECOVERY-ENTRY-V1\n" + canonical([entry_id])
    ).hexdigest()


@dataclass(frozen=True, repr=False)
class JournalState:
    revision: int
    record: RecoveryRecord


@dataclass(frozen=True, repr=False)
class JournalResult:
    state: JournalState
    advanced: bool  # Duplicate read never gets a second transition ACK.


def _has_receipts(record: RecoveryRecord) -> bool:
    if record.phase in PRECOMMIT_TERMINAL:
        return (
            record.confirmation_digest is None
            and record.staged_receipt_digest is None
            or _digest(record.confirmation_digest)
            and (
                record.staged_receipt_digest is None
                or _digest(record.staged_receipt_digest)
            )
        )
    has_confirmation = record.phase is not Phase.CHALLENGE
    has_staged = record.phase not in (Phase.CHALLENGE, Phase.CONFIRMED)
    return (
        _digest(record.confirmation_digest)
        if has_confirmation
        else record.confirmation_digest is None
    ) and (
        _digest(record.staged_receipt_digest)
        if has_staged
        else record.staged_receipt_digest is None
    )


def _encode(record: RecoveryRecord) -> str:
    _require(
        type(record) is RecoveryRecord
        and _generation(record.operation_id)
        and type(record.original) is Scope
        and _digest(record.challenge_digest)
        and type(record.issued_ms) is int
        and type(record.deadline_ms) is int
        and 0 <= record.issued_ms < record.deadline_ms
        and _has_receipts(record)
        and (
            type(record.replacement) is Scope
            if record.phase is Phase.COMMITTED
            else record.replacement is None
        )
    )
    data = asdict(record)
    data["phase"] = record.phase.value
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _decode(operation_id: str, row: tuple) -> JournalState:
    _, generation, revision, phase, encoded, challenge_digest = row
    values = json.loads(encoded)
    values["original"] = Scope(**values["original"])
    if values["replacement"] is not None:
        values["replacement"] = Scope(**values["replacement"])
    values["phase"] = Phase(values["phase"])
    record = RecoveryRecord(**values)
    _require(
        record.operation_id == operation_id
        and record.original.generation == generation
        and record.phase.value == phase
        and record.challenge_digest == challenge_digest
        and _encode(record) == encoded
    )
    return JournalState(revision, record)


def _valid_edge(expected: RecoveryRecord, candidate: RecoveryRecord) -> bool:
    if expected.phase in PRECOMMIT and candidate.phase in PRECOMMIT_TERMINAL:
        fields = ()
    elif (
        expected.phase in (Phase.COMMITTING, Phase.UNKNOWN)
        and candidate.phase is Phase.COMMITTED
    ):
        fields = ("replacement",)
    else:
        edge = _EDGES.get(expected.phase)
        if edge is None or candidate.phase != edge[0]:
            return False
        fields = edge[1]
    return candidate == replace(
        expected,
        phase=candidate.phase,
        **{field: getattr(candidate, field) for field in fields},
    )


class RecoveryJournal:
    """Compare exact metadata under the existing storage and final fences.

    The owner independently validates the entry, authority and exact phase
    proof in the current predicate. A new ACK is local storage evidence. A
    reopened COMMITTING row allows readback only even if the caller never saw
    the ACK. UNKNOWN likewise holds the unique open slot.
    """

    def __init__(self, persistence: PersistenceService) -> None:
        self._persistence = persistence
        self._readiness = persistence.readiness

    async def _write(self, operation, current: Callable[[], bool]) -> JournalResult:
        def allowed() -> bool:
            return self._persistence.readiness is self._readiness and current() is True

        result = await self._persistence.async_in_transaction(
            operation,
            authorize=allowed,
            finalize_authorize=allowed,
            require_full_sync=True,
        )
        _require(allowed())
        return result

    async def reserve(
        self, entry_digest: str, record: RecoveryRecord, *, current: Callable[[], bool]
    ) -> JournalResult:
        _require(_digest(entry_digest) and record.phase is Phase.CHALLENGE)
        encoded = _encode(record)

        def insert(tx: PersistenceTransaction) -> JournalResult:
            row = tx.fetchone(_SELECT, (record.operation_id,))
            if row is not None:
                state = _decode(record.operation_id, row)
                original = replace(
                    state.record,
                    phase=Phase.CHALLENGE,
                    confirmation_digest=None,
                    staged_receipt_digest=None,
                    replacement=None,
                )
                _require(row[0] == entry_digest and original == record)
                return JournalResult(state, advanced=False)
            conflict = tx.fetchone(
                "SELECT 1 FROM djconnect_native_pair_recovery "
                "WHERE challenge_digest=? OR (entry_digest=? AND "
                "(phase NOT IN ('committed','aborted','expired') "
                "OR (phase='committed' AND original_generation=?)))",
                (record.challenge_digest, entry_digest, record.original.generation),
            )
            _require(conflict is None)
            tx.execute(
                "INSERT INTO djconnect_native_pair_recovery VALUES (?,?,?,?,0,?,?)",
                (
                    record.operation_id,
                    entry_digest,
                    record.original.generation,
                    record.challenge_digest,
                    record.phase.value,
                    encoded,
                ),
            )
            return JournalResult(JournalState(0, record), advanced=True)

        return await self._write(insert, current)

    async def advance(
        self,
        entry_digest: str,
        expected: JournalState,
        candidate: RecoveryRecord,
        *,
        current: Callable[[], bool],
    ) -> JournalResult:
        _require(_digest(entry_digest) and candidate.phase is not Phase.COMMITTED
            and _valid_edge(expected.record, candidate))
        encoded = _encode(candidate)
        revision = expected.revision + 1

        def swap(tx: PersistenceTransaction) -> JournalResult:
            row = tx.fetchone(_SELECT, (candidate.operation_id,))
            _require(row is not None and row[0] == entry_digest)
            state = _decode(candidate.operation_id, row)
            if state.revision == revision and state.record == candidate:
                return JournalResult(state, advanced=False)
            _require(state == expected)
            tx.execute(
                "UPDATE djconnect_native_pair_recovery SET revision=?,phase=?,record_json=? "
                "WHERE operation_id=? AND revision=?",
                (
                    revision,
                    candidate.phase.value,
                    encoded,
                    candidate.operation_id,
                    expected.revision,
                ),
            )
            return JournalResult(JournalState(revision, candidate), advanced=True)

        return await self._write(swap, current)

    async def commit_replacement(
        self,
        entry_id: str,
        expected: JournalState,
        replacement: Scope,
        *,
        current: Callable[[], bool],
    ) -> JournalResult:
        """Publish the new PairJournal ACK and exact recovery receipt together.

        The owning controller verifies settled HA configuration and the
        original authorized commit before invoking this storage operation.
        """
        original = expected.record.original
        candidate = replace(expected.record, phase=Phase.COMMITTED, replacement=replacement)
        _require(_valid_edge(expected.record, candidate)
            and original.binding_digest != replacement.binding_digest
            and original.generation != replacement.generation)
        encoded = _encode(candidate)
        revision = expected.revision + 1
        entry_digest = recovery_entry_digest(entry_id)

        def commit(tx: PersistenceTransaction) -> JournalResult:
            row = tx.fetchone(_SELECT, (candidate.operation_id,))
            _require(row is not None and row[0] == entry_digest)
            state = _decode(candidate.operation_id, row)
            original_pair = tx.fetchone(
                "SELECT entry_id,auth_generation,state FROM djconnect_surface_pairs WHERE binding=?",
                (original.binding_digest,),
            )
            _require(original_pair == (entry_id, original.generation, "retired"))
            if state.revision == revision and state.record == candidate:
                new_pair = tx.fetchone(
                    "SELECT entry_id,auth_generation,state FROM djconnect_surface_pairs WHERE binding=?",
                    (replacement.binding_digest,),
                )
                _require(new_pair == (entry_id, replacement.generation, "recorded"))
                return JournalResult(state, advanced=False)
            _require(state == expected)
            _require(tx.fetchone(
                "SELECT 1 FROM djconnect_surface_pairs WHERE binding=? OR (entry_id=? AND state='recorded')",
                (replacement.binding_digest, entry_id),
            ) is None)
            ack = PairJournal.record_in_transaction(
                tx, replacement.binding_digest, entry_id, replacement.generation
            )
            _require(ack.auth_generation == replacement.generation)
            tx.execute(
                "UPDATE djconnect_native_pair_recovery SET revision=?,phase=?,record_json=? "
                "WHERE operation_id=? AND revision=?",
                (revision, Phase.COMMITTED.value, encoded, candidate.operation_id, expected.revision),
            )
            return JournalResult(JournalState(revision, candidate), advanced=True)

        return await self._write(commit, current)

    async def read_open(self, entry_digest: str, *, current: Callable[[], bool]) -> JournalState | None:
        """Find the sole unfinished recovery under independent current owner selection."""
        _require(_digest(entry_digest))

        def select(tx):
            row = tx.fetchone(
                "SELECT operation_id, entry_digest, original_generation, revision, phase, "
                "record_json, challenge_digest FROM djconnect_native_pair_recovery "
                "WHERE entry_digest=? AND phase NOT IN ('committed','aborted','expired')",
                (entry_digest,),
            )
            return _decode(row[0], row[1:]) if row is not None else None

        def allowed():
            return self._persistence.readiness is self._readiness and current() is True

        result = await self._persistence.async_in_transaction(select, authorize=allowed)
        _require(allowed())
        return result

    async def read(
        self, entry_digest: str, operation_id: str, *, current: Callable[[], bool]
    ) -> JournalState | None:
        """Read only this operation's metadata after independent role validation."""
        _require(_digest(entry_digest) and _generation(operation_id))

        def allowed() -> bool:
            return self._persistence.readiness is self._readiness and current() is True

        def select(tx: PersistenceTransaction) -> JournalState | None:
            row = tx.fetchone(_SELECT, (operation_id,))
            if row is None:
                return None
            _require(row[0] == entry_digest)
            return _decode(operation_id, row)

        result = await self._persistence.async_in_transaction(select, authorize=allowed)
        _require(allowed())
        return result
