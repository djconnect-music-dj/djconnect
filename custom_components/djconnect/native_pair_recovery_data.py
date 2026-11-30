"""Uncomposed metadata transitions for explicit Apple pairing recovery.

An owner must attest every transition against the actual pairing, clock and
storage. This module provides no admission, credential delivery or storage.
The caller must durably reserve a transition before performing any effect.
"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Protocol
from uuid import UUID


class RecoveryUnavailable(ValueError):
    """Reject without disclosing original binding or challenge data."""


class Phase(Enum):
    CHALLENGE = "challenge"
    CONFIRMED = "confirmed"
    STAGED = "staged"
    COMMITTING = "committing"
    UNKNOWN = "unknown"
    COMMITTED = "committed"
    ABORTED = "aborted"
    EXPIRED = "expired"


PRECOMMIT = (Phase.CHALLENGE, Phase.CONFIRMED, Phase.STAGED)
PRECOMMIT_TERMINAL = (Phase.ABORTED, Phase.EXPIRED)


def _require(condition: bool) -> None:
    if not condition:
        raise RecoveryUnavailable("native_pair_recovery_unavailable")


def _digest(value: str) -> bool:
    return type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _generation(value: str) -> bool:
    if type(value) is not str:
        return False
    try:
        generation = UUID(value)
    except ValueError:
        return False
    return generation.version == 4 and str(generation) == value


@dataclass(frozen=True, repr=False)
class Scope:
    binding_digest: str
    generation: str

    def __post_init__(self) -> None:
        _require(_digest(self.binding_digest) and _generation(self.generation))


@dataclass(frozen=True, repr=False)
class RecoveryRecord:
    operation_id: str
    original: Scope
    challenge_digest: str
    issued_ms: int
    deadline_ms: int
    phase: Phase = Phase.CHALLENGE
    confirmation_digest: str | None = None
    staged_receipt_digest: str | None = None
    replacement: Scope | None = None


class RecoveryOwner(Protocol):
    """Ports for exact existing ownership, not authorization by this module."""

    def attest_transition(self, candidate: RecoveryRecord, proof: object) -> int:
        """Verify exact candidate metadata and return original-clock UTC ms.

        For positive transitions before commit, also attest the exact original
        entry, credential and retired native scope still match. STAGED proves
        durable app receipt. COMMITTING attests the current original fence.
        No proof is retained by this module.
        """
        ...

    def attest_precommit_end(
        self, original: RecoveryRecord, target: Phase, proof: object
    ) -> int:
        """Prove unchanged original pairing, no commit and no usable staged credential.

        Verify exact durable settlement (including a revoked/fenced staged
        credential, when present), authoritative cancellation or original
        clock expiry, and return original-clock UTC ms.
        """
        ...

    def attest_committed(
        self, original: RecoveryRecord, replacement: Scope, proof: object
    ) -> None:
        """Verify original fence, same entry, exact durable pair and commit time.

        A readback after the deadline must prove an original timely commit.
        Readback may happen after restart, without minting a generation.
        """
        ...


class RecoveryTransitions:
    def __init__(self, owner: RecoveryOwner) -> None:
        self._owner = owner

    def _within_window(self, record: RecoveryRecord, proof: object) -> RecoveryRecord:
        now = self._owner.attest_transition(record, proof)
        _require(type(now) is int and record.issued_ms <= now < record.deadline_ms)
        return record

    def issue(
        self,
        operation_id: str,
        original: Scope,
        challenge_digest: str,
        *,
        issued_ms: int,
        deadline_ms: int,
        owner_proof: object,
    ) -> RecoveryRecord:
        _require(
            _generation(operation_id)
            and type(original) is Scope
            and _digest(challenge_digest)
        )
        _require(
            type(issued_ms) is int
            and type(deadline_ms) is int
            and 0 <= issued_ms < deadline_ms
        )
        record = RecoveryRecord(
            operation_id, original, challenge_digest, issued_ms, deadline_ms
        )
        return self._within_window(record, owner_proof)

    def confirm(
        self,
        record: RecoveryRecord,
        *,
        challenge_digest: str,
        confirmation_digest: str,
        app_proof: object,
    ) -> RecoveryRecord:
        _require(
            _digest(challenge_digest)
            and _digest(confirmation_digest)
            and hmac.compare_digest(record.challenge_digest, challenge_digest)
        )
        _require(record.phase in (Phase.CHALLENGE, Phase.CONFIRMED))
        if record.phase is Phase.CONFIRMED:
            _require(confirmation_digest == record.confirmation_digest)
            return self._within_window(record, app_proof)
        candidate = replace(
            record, phase=Phase.CONFIRMED, confirmation_digest=confirmation_digest
        )
        return self._within_window(candidate, app_proof)

    def stage(
        self,
        record: RecoveryRecord,
        *,
        receipt_digest: str,
        receipt_proof: object,
    ) -> RecoveryRecord:
        _require(
            _digest(receipt_digest) and record.phase in (Phase.CONFIRMED, Phase.STAGED)
        )
        if record.phase is Phase.STAGED:
            _require(receipt_digest == record.staged_receipt_digest)
            return self._within_window(record, receipt_proof)
        candidate = replace(
            record, phase=Phase.STAGED, staged_receipt_digest=receipt_digest
        )
        return self._within_window(candidate, receipt_proof)

    def begin_commit(
        self, record: RecoveryRecord, *, fence_proof: object
    ) -> RecoveryRecord:
        _require(record.phase is Phase.STAGED)
        return self._within_window(replace(record, phase=Phase.COMMITTING), fence_proof)

    def end_precommit(
        self, record: RecoveryRecord, *, target: Phase, terminal_proof: object
    ) -> RecoveryRecord:
        _require(record.phase in PRECOMMIT and target in PRECOMMIT_TERMINAL)
        now = self._owner.attest_precommit_end(record, target, terminal_proof)
        _require(type(now) is int and now >= record.issued_ms)
        if target is Phase.EXPIRED:
            _require(now >= record.deadline_ms)
        return replace(record, phase=target)

    @staticmethod
    def mark_unknown(record: RecoveryRecord) -> RecoveryRecord:
        """No retry capability is returned after an uncertain storage outcome."""
        _require(record.phase in (Phase.COMMITTING, Phase.UNKNOWN))
        return replace(record, phase=Phase.UNKNOWN)

    def read_committed(
        self,
        record: RecoveryRecord,
        *,
        replacement: Scope,
        readback_proof: object,
    ) -> RecoveryRecord:
        _require(
            record.phase in (Phase.COMMITTING, Phase.UNKNOWN, Phase.COMMITTED)
            and type(replacement) is Scope
            and replacement.generation != record.original.generation
            and replacement.binding_digest != record.original.binding_digest
        )
        if record.phase is Phase.COMMITTED:
            _require(replacement == record.replacement)
        _require(
            self._owner.attest_committed(record, replacement, readback_proof) is None
        )
        return replace(record, phase=Phase.COMMITTED, replacement=replacement)
