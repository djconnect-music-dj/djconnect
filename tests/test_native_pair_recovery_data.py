"""Synthetic owner proofs for the uncomposed recovery metadata transitions."""

import unittest

from custom_components.djconnect.native_pair_recovery_data import (
    Phase,
    RecoveryTransitions,
    RecoveryUnavailable,
    Scope,
)

OPERATION = "00000000-0000-4000-8000-000000000001"
ORIGINAL = Scope("a" * 64, "00000000-0000-4000-8000-000000000002")
REPLACEMENT = Scope("b" * 64, "00000000-0000-4000-8000-000000000003")
OTHER = Scope("c" * 64, "00000000-0000-4000-8000-000000000004")
CHALLENGE = "d" * 64
CONFIRMATION = "e" * 64
RECEIPT = "f" * 64


class SyntheticOwner:
    now = 10
    current = ORIGINAL

    def attest_transition(self, candidate, proof):
        expected = {
            Phase.CHALLENGE: "owner",
            Phase.CONFIRMED: ("app", candidate.confirmation_digest),
            Phase.STAGED: ("staged", candidate.staged_receipt_digest),
            Phase.COMMITTING: "current-fence",
        }[candidate.phase]
        if candidate.original != self.current or proof != expected:
            raise PermissionError("synthetic_original_closed")
        return self.now

    def attest_precommit_end(self, original, target, proof):
        if original.original != self.current or proof != (
            target,
            original.staged_receipt_digest,
        ):
            raise PermissionError("synthetic_precommit_end_unconfirmed")
        return self.now

    def attest_committed(self, original, replacement, proof):
        if (original.operation_id, replacement, proof) != (
            OPERATION,
            REPLACEMENT,
            "same-entry-durable",
        ):
            raise PermissionError("synthetic_commit_unconfirmed")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.owner = SyntheticOwner()
        self.recovery = RecoveryTransitions(self.owner)

    def issue(self, proof="owner"):
        return self.recovery.issue(
            OPERATION,
            ORIGINAL,
            CHALLENGE,
            issued_ms=10,
            deadline_ms=20,
            owner_proof=proof,
        )

    def confirm(self, record, *, challenge=CHALLENGE, digest=CONFIRMATION, proof=None):
        return self.recovery.confirm(
            record,
            challenge_digest=challenge,
            confirmation_digest=digest,
            app_proof=("app", CONFIRMATION) if proof is None else proof,
        )

    def stage(self, record, *, digest=RECEIPT, proof=None):
        return self.recovery.stage(
            record,
            receipt_digest=digest,
            receipt_proof=("staged", RECEIPT) if proof is None else proof,
        )

    def begin(self, record):
        return self.recovery.begin_commit(record, fence_proof="current-fence")

    def read(self, record, *, replacement=REPLACEMENT, proof="same-entry-durable"):
        return self.recovery.read_committed(
            record, replacement=replacement, readback_proof=proof
        )

    def test_owner_and_original_app_are_separate(self):
        with self.assertRaises(PermissionError):
            self.issue(proof="app")
        challenge = self.issue()
        with self.assertRaises(PermissionError):
            self.confirm(challenge, proof="owner")
        with self.assertRaises(RecoveryUnavailable):
            self.confirm(challenge, challenge="0" * 64)
        with self.assertRaises(PermissionError):
            self.confirm(challenge, digest="0" * 64)
        self.assertIs(self.confirm(challenge).phase, Phase.CONFIRMED)

    def test_matching_replays_retain_original_confirmation_and_receipt(self):
        confirmed = self.confirm(self.issue())
        self.assertIs(self.confirm(confirmed), confirmed)
        with self.assertRaises(RecoveryUnavailable):
            self.confirm(confirmed, digest="0" * 64)
        with self.assertRaises(PermissionError):
            self.stage(confirmed, digest="0" * 64)
        staged = self.stage(confirmed)
        self.assertIs(self.stage(staged), staged)
        with self.assertRaises(RecoveryUnavailable):
            self.stage(staged, digest="0" * 64)

    def test_deadline_and_original_fence_are_required(self):
        challenge = self.issue()
        self.owner.now = 9
        with self.assertRaises(RecoveryUnavailable):
            self.confirm(challenge)
        self.owner.now = 20
        with self.assertRaises(RecoveryUnavailable):
            self.confirm(challenge)
        self.owner.now = 19
        staged = self.stage(self.confirm(challenge))
        self.owner.current = OTHER
        with self.assertRaises(PermissionError):
            self.begin(staged)

    def test_unknown_cannot_restart_and_late_exact_readback_is_allowed(self):
        confirmed = self.confirm(self.issue())
        with self.assertRaises(RecoveryUnavailable):
            self.begin(confirmed)
        committing = self.begin(self.stage(confirmed))
        unknown = self.recovery.mark_unknown(committing)
        self.owner.now = 25
        self.owner.current = REPLACEMENT
        with self.assertRaises(RecoveryUnavailable):
            self.begin(unknown)
        with self.assertRaises(PermissionError):
            self.read(unknown, proof="ordinary-status")
        with self.assertRaises(RecoveryUnavailable):
            self.read(unknown, replacement=ORIGINAL)
        committed = self.read(unknown)
        self.assertIs(committed.phase, Phase.COMMITTED)
        self.assertEqual(self.read(committed), committed)
        with self.assertRaises(RecoveryUnavailable):
            self.read(committed, replacement=OTHER)
        with self.assertRaises(PermissionError):
            self.read(committed, proof="old-credential")

    def test_precommit_end_requires_original_clock_and_staged_retirement_proof(self):
        challenge = self.issue()
        with self.assertRaises(RecoveryUnavailable):
            self.recovery.end_precommit(
                challenge, target=Phase.EXPIRED, terminal_proof=(Phase.EXPIRED, None)
            )
        self.owner.now = 20
        expired = self.recovery.end_precommit(
            challenge, target=Phase.EXPIRED, terminal_proof=(Phase.EXPIRED, None)
        )
        with self.assertRaises(RecoveryUnavailable):
            self.confirm(expired)

        self.owner.now = 19
        staged = self.stage(self.confirm(challenge))
        with self.assertRaises(PermissionError):
            self.recovery.end_precommit(
                staged, target=Phase.ABORTED, terminal_proof=(Phase.ABORTED, None)
            )
        aborted = self.recovery.end_precommit(
            staged, target=Phase.ABORTED, terminal_proof=(Phase.ABORTED, RECEIPT)
        )
        self.assertEqual(aborted.staged_receipt_digest, RECEIPT)
        self.owner.current = OTHER
        with self.assertRaises(PermissionError):
            self.recovery.end_precommit(
                staged, target=Phase.ABORTED, terminal_proof=(Phase.ABORTED, RECEIPT)
            )

    def test_commit_capable_state_cannot_release_slot_through_expiry_or_abort(self):
        committing = self.begin(self.stage(self.confirm(self.issue())))
        self.owner.now = 25
        for state in (committing, self.recovery.mark_unknown(committing)):
            for target in (Phase.ABORTED, Phase.EXPIRED):
                with self.assertRaises(RecoveryUnavailable):
                    self.recovery.end_precommit(
                        state, target=target, terminal_proof=(target, RECEIPT)
                    )
