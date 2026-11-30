"""Disposable actual Core SQLite service for the unmounted draft storage seam."""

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
    RECOVERY_JOURNAL_DDL,
    RecoveryJournal,
)
from custom_components.djconnect.persistence.service import (
    PersistenceError,
    PersistenceService,
)
from custom_components.djconnect.persistence.sqlite import SQLitePersistenceProvider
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

ENTRY = "1" * 64
SECOND_OPERATION = "00000000-0000-4000-8000-000000000009"


def current():
    return True


class RecoveryJournalTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "djconnect.sqlite3"
        self.service = await self.open_service()
        self.transitions = RecoveryTransitions(SyntheticOwner())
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

    async def install_test_schema(self):
        def install(tx):
            for statement in RECOVERY_JOURNAL_DDL:
                tx.execute(statement)

        await self.service.async_in_transaction(install, require_full_sync=True)
        return RecoveryJournal(self.service)

    async def test_existing_schema_is_closed_and_concurrent_claim_has_one_ack(self):
        journal = RecoveryJournal(self.service)
        readiness = self.service.readiness
        with self.assertRaises(PersistenceError):
            await journal.reserve(ENTRY, self.challenge, current=current)
        self.assertEqual(self.service.readiness, readiness)

        journal = await self.install_test_schema()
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
                replace(self.challenge, operation_id=SECOND_OPERATION, original=OTHER),
                current=current,
            )

    async def test_distinct_operations_for_one_entry_cannot_both_reserve(self):
        journal = await self.install_test_schema()
        other = RecoveryJournal(await self.open_service())
        results = await asyncio.gather(
            journal.reserve(ENTRY, self.challenge, current=current),
            other.reserve(
                ENTRY,
                replace(self.challenge, operation_id=SECOND_OPERATION, original=OTHER),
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
        journal = await self.install_test_schema()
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
        reopened_again = RecoveryJournal(await self.open_service())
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
                replace(self.challenge, operation_id=SECOND_OPERATION, original=OTHER),
                current=current,
            )
        completion = self.transitions.read_committed(
            unknown, replacement=REPLACEMENT, readback_proof="same-entry-durable"
        )
        result = await reopened_again.advance(
            ENTRY, unknown_ack.state, completion, current=current
        )
        self.assertIs(result.state.record.phase, Phase.COMMITTED)
        self.assertFalse(
            (
                await reopened_again.reserve(ENTRY, self.challenge, current=current)
            ).advanced
        )

    async def test_final_authority_loss_rolls_back_reserved_row(self):
        journal = await self.install_test_schema()
        allowed = iter((True, False))
        with self.assertRaises(PermissionError):
            await journal.reserve(ENTRY, self.challenge, current=lambda: next(allowed))
        self.assertIsNone(await journal.read(ENTRY, OPERATION, current=current))
