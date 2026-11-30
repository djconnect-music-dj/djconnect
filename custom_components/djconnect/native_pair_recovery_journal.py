"""Uncomposed recovery journal. The proposed schema has no production migration."""

from __future__ import annotations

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
from .persistence.service import PersistenceService, PersistenceTransaction

# Required draft storage contract. Installed only in the disposable seam test.
RECOVERY_JOURNAL_DDL = (
    (
        "CREATE TABLE djconnect_native_pair_recovery ("
        "operation_id TEXT PRIMARY KEY NOT NULL,"
        "entry_digest TEXT NOT NULL CHECK(length(entry_digest)=64),"
        "original_generation TEXT NOT NULL,"
        "challenge_digest TEXT NOT NULL UNIQUE CHECK(length(challenge_digest)=64),"
        "revision INTEGER NOT NULL CHECK(revision BETWEEN 0 AND 5),"
        "phase TEXT NOT NULL CHECK(phase IN "
        "('challenge','confirmed','staged','committing','unknown','committed','aborted','expired')),"
        "record_json TEXT NOT NULL CHECK(length(record_json) BETWEEN 1 AND 2048))"
    ),
    (
        "CREATE UNIQUE INDEX djconnect_native_pair_one_open_recovery "
        "ON djconnect_native_pair_recovery(entry_digest) "
        "WHERE phase NOT IN ('committed','aborted','expired')"
    ),
    (
        "CREATE UNIQUE INDEX djconnect_native_pair_replaced_recovery_generation "
        "ON djconnect_native_pair_recovery(entry_digest,original_generation) "
        "WHERE phase='committed'"
    ),
)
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
        _require(_digest(entry_digest) and _valid_edge(expected.record, candidate))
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
