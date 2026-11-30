"""Disposable actual Core SQLite service for durable pair recovery."""

import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from custom_components.djconnect.native_pair_recovery_data import (
    Phase,
    RecoveryTransitions,
    RecoveryUnavailable,
)
from custom_components.djconnect.native_pair_recovery_journal import (
    RecoveryJournal,
    recovery_entry_digest,
)
from custom_components.djconnect.persistence.service import (
    PersistenceService,
)
from custom_components.djconnect.persistence.sqlite import SQLitePersistenceProvider
from custom_components.djconnect.surface_pair_journal import PairJournal
from tests.test_native_pair_recovery_data import (
    CHALLENGE,
    CONFIRMATION,
    OPERATION,
    ORIGINAL,
    OTHER,
    RECEIPT,
    REPLACEMENT,
    SyntheticOwner,
)

ENTRY_ID = "synthetic-entry"
ENTRY = recovery_entry_digest(ENTRY_ID)
SECOND_OPERATION = "00000000-0000-4000-8000-000000000009"


def current():
    return True


class RecoveryJournalTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "djconnect.sqlite3"
        self.service = await self.open_service()
        self.owner = SyntheticOwner()
        self.transitions = RecoveryTransitions(self.owner)
        self.challenge = self.transitions.issue(
            OPERATION,
            ORIGINAL,
            CHALLENGE,
            issued_ms=10,
            deadline_ms=20,
            owner_proof="owner",
        )

    async def open_service(self):
        service = PersistenceService(self.path, SQLitePersistenceProvider())
        await service.async_initialize()
        self.addAsyncCleanup(service.async_close)
        return service

    async def test_concurrent_claim_has_one_ack(self):
        journal = RecoveryJournal(self.service)
        other = RecoveryJournal(await self.open_service())
        results = await asyncio.gather(
            journal.reserve(ENTRY, self.challenge, current=current),
            other.reserve(ENTRY, self.challenge, current=current),
        )
        self.assertEqual(sorted(result.advanced for result in results), [False, True])
        self.assertEqual(results[0].state, results[1].state)
        with self.assertRaises(RecoveryUnavailable):
            await other.reserve(
                ENTRY,
                replace(
                    self.challenge,
                    operation_id=SECOND_OPERATION,
                    original=OTHER,
                    challenge_digest="2" * 64,
                ),
                current=current,
            )

    async def test_distinct_operations_for_one_entry_cannot_both_reserve(self):
        journal = RecoveryJournal(self.service)
        other = RecoveryJournal(await self.open_service())
        results = await asyncio.gather(
            journal.reserve(ENTRY, self.challenge, current=current),
            other.reserve(
                ENTRY,
                replace(
                    self.challenge,
                    operation_id=SECOND_OPERATION,
                    original=OTHER,
                    challenge_digest="2" * 64,
                ),
                current=current,
            ),
            return_exceptions=True,
        )
        winners = [result for result in results if not isinstance(result, Exception)]
        self.assertEqual(len(winners), 1)
        self.assertTrue(winners[0].advanced)
        self.assertEqual(
            sum(isinstance(result, RecoveryUnavailable) for result in results), 1
        )

    async def test_commit_unknown_survives_reopen_without_second_ack_or_credential(
        self,
    ):
        journal = RecoveryJournal(self.service)
        reserved = await journal.reserve(ENTRY, self.challenge, current=current)
        confirmed = self.transitions.confirm(
            self.challenge,
            challenge_digest=CHALLENGE,
            confirmation_digest=CONFIRMATION,
            app_proof=("app", CONFIRMATION),
        )
        staged = self.transitions.stage(
            confirmed, receipt_digest=RECEIPT, receipt_proof=("staged", RECEIPT)
        )
        confirmed_ack = await journal.advance(
            ENTRY, reserved.state, confirmed, current=current
        )
        with self.assertRaises(RecoveryUnavailable):
            await journal.advance(
                ENTRY,
                confirmed_ack.state,
                replace(staged, staged_receipt_digest="raw-credential"),
                current=current,
            )
        staged_ack = await journal.advance(
            ENTRY, confirmed_ack.state, staged, current=current
        )
        committing = self.transitions.begin_commit(staged, fence_proof="current-fence")
        committed_start = await journal.advance(
            ENTRY, staged_ack.state, committing, current=current
        )
        await self.service.async_close()

        reopened = RecoveryJournal(await self.open_service())
        self.assertEqual(
            await reopened.read(ENTRY, OPERATION, current=current),
            committed_start.state,
        )
        late = await reopened.advance(
            ENTRY, staged_ack.state, committing, current=current
        )
        self.assertFalse(late.advanced)
        unknown = self.transitions.mark_unknown(committing)
        unknown_ack = await reopened.advance(
            ENTRY, committed_start.state, unknown, current=current
        )
        self.assertIs(unknown_ack.state.record.phase, Phase.UNKNOWN)
        reopened_service = await self.open_service()
        reopened_again = RecoveryJournal(reopened_service)
        self.assertEqual(
            await reopened_again.read(ENTRY, OPERATION, current=current),
            unknown_ack.state,
        )
        with self.assertRaises(RecoveryUnavailable):
            await reopened_again.advance(
                ENTRY, staged_ack.state, committing, current=current
            )
        with self.assertRaises(RecoveryUnavailable):
            await reopened_again.reserve(
                ENTRY,
                replace(
                    self.challenge,
                    operation_id=SECOND_OPERATION,
                    original=OTHER,
                    challenge_digest="2" * 64,
                ),
                current=current,
            )
        completion = self.transitions.read_committed(
            unknown, replacement=REPLACEMENT, readback_proof="same-entry-durable"
        )
        with self.assertRaises(RecoveryUnavailable):
            await reopened_again.advance(ENTRY, unknown_ack.state, completion, current=current)
        pair_journal = PairJournal(reopened_service)
        await pair_journal.record(ORIGINAL.binding_digest, ENTRY_ID, ORIGINAL.generation, current)
        with self.assertRaises(RecoveryUnavailable):
            await reopened_again.commit_replacement(ENTRY_ID, unknown_ack.state, REPLACEMENT, current=current)
        await pair_journal.retire(ORIGINAL.binding_digest, ENTRY_ID, ORIGINAL.generation)
        allowed = iter((True, False))
        with self.assertRaises(PermissionError):
            await reopened_again.commit_replacement(
                ENTRY_ID, unknown_ack.state, REPLACEMENT, current=lambda: next(allowed)
            )
        self.assertIsNone(await pair_journal.read_recorded(REPLACEMENT.binding_digest, ENTRY_ID))
        self.assertEqual(await reopened_again.read(ENTRY, OPERATION, current=current), unknown_ack.state)
        result = await reopened_again.commit_replacement(ENTRY_ID, unknown_ack.state, REPLACEMENT, current=current)
        self.assertEqual(result.state.record, completion)
        replacement = await pair_journal.read_recorded(REPLACEMENT.binding_digest, ENTRY_ID)
        self.assertEqual(replacement.auth_generation, REPLACEMENT.generation)
        self.assertIsNone(await pair_journal.read_recorded(ORIGINAL.binding_digest, ENTRY_ID))
        self.assertFalse((await reopened_again.commit_replacement(
            ENTRY_ID, unknown_ack.state, REPLACEMENT, current=current
        )).advanced)
        self.assertIs(result.state.record.phase, Phase.COMMITTED)
        self.assertFalse(
            (
                await reopened_again.reserve(ENTRY, self.challenge, current=current)
            ).advanced
        )

    async def test_final_authority_loss_rolls_back_reserved_row(self):
        journal = RecoveryJournal(self.service)
        allowed = iter((True, False))
        with self.assertRaises(PermissionError):
            await journal.reserve(ENTRY, self.challenge, current=lambda: next(allowed))
        self.assertIsNone(await journal.read(ENTRY, OPERATION, current=current))

    async def test_expiry_unlocks_same_original_after_restart_but_retains_replay_history(
        self,
    ):
        journal = RecoveryJournal(self.service)
        original = await journal.reserve(ENTRY, self.challenge, current=current)
        self.owner.now = 20
        expired = self.transitions.end_precommit(
            self.challenge,
            target=Phase.EXPIRED,
            terminal_proof=(Phase.EXPIRED, None),
        )
        first_terminal = await journal.advance(
            ENTRY, original.state, expired, current=current
        )
        self.assertTrue(first_terminal.advanced)
        await self.service.async_close()

        reopened = RecoveryJournal(await self.open_service())
        old_replay = await reopened.reserve(ENTRY, self.challenge, current=current)
        self.assertEqual(old_replay.state, first_terminal.state)
        self.assertFalse(old_replay.advanced)
        self.assertFalse(
            (
                await reopened.advance(ENTRY, original.state, expired, current=current)
            ).advanced
        )
        reused_challenge = replace(self.challenge, operation_id=SECOND_OPERATION)
        with self.assertRaises(RecoveryUnavailable):
            await reopened.reserve(ENTRY, reused_challenge, current=current)
        fresh = self.transitions.issue(
            SECOND_OPERATION,
            ORIGINAL,
            "2" * 64,
            issued_ms=20,
            deadline_ms=30,
            owner_proof="owner",
        )
        self.assertTrue(
            (await reopened.reserve(ENTRY, fresh, current=current)).advanced
        )
        self.assertIs(
            (await reopened.read(ENTRY, OPERATION, current=current)).record.phase,
            Phase.EXPIRED,
        )

    async def test_commit_and_unknown_keep_slot_even_with_forged_precommit_outcome(
        self,
    ):
        journal = RecoveryJournal(self.service)
        original = await journal.reserve(ENTRY, self.challenge, current=current)
        confirmed = self.transitions.confirm(
            self.challenge,
            challenge_digest=CHALLENGE,
            confirmation_digest=CONFIRMATION,
            app_proof=("app", CONFIRMATION),
        )
        staged = self.transitions.stage(
            confirmed, receipt_digest=RECEIPT, receipt_proof=("staged", RECEIPT)
        )
        acknowledged = await journal.advance(
            ENTRY, original.state, confirmed, current=current
        )
        acknowledged = await journal.advance(
            ENTRY, acknowledged.state, staged, current=current
        )
        committing = self.transitions.begin_commit(staged, fence_proof="current-fence")
        acknowledged = await journal.advance(
            ENTRY, acknowledged.state, committing, current=current
        )
        for record in (committing, self.transitions.mark_unknown(committing)):
            if record.phase is Phase.UNKNOWN:
                acknowledged = await journal.advance(
                    ENTRY, acknowledged.state, record, current=current
                )
            with self.assertRaises(RecoveryUnavailable):
                await journal.advance(
                    ENTRY,
                    acknowledged.state,
                    replace(record, phase=Phase.EXPIRED),
                    current=current,
                )
            with self.assertRaises(RecoveryUnavailable):
                await journal.reserve(
                    ENTRY,
                    replace(
                        self.challenge,
                        operation_id=SECOND_OPERATION,
                        challenge_digest="2" * 64,
                    ),
                    current=current,
                )
