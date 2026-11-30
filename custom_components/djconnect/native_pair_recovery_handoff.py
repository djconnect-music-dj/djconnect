"""Owner/app recovery handoff for exactly one retired iOS native pairing."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib
import hmac
import re
import secrets
import time
import uuid
from weakref import WeakValueDictionary

from .const import CONF_DEVICE_TOKEN, DOMAIN
from .direct_rich_wire import canonical, one_header
from .native_pair_enrollment import _read_entry
from .native_pair_recovery_data import PRECOMMIT, Phase, RecoveryRecord, RecoveryUnavailable, Scope, _digest, _generation
from .native_pair_recovery_journal import RecoveryJournal, recovery_entry_digest
from .native_pair_recovery_status import committed_widget_recovery
from .persistence import PERSISTENCE_SERVICE_KEY
from .surface_pair_journal import _capture_registration, async_restore_pair_registration
from .surface_push_contract import SurfacePushError, require
from .surface_registration import PairedObservation, observe_recovery_pair, retire_runtime

_LIFETIME_MS = 5 * 60 * 1000
_STAGE_LOCK = "native_widget_pair_recovery_staging_locks"
_INTENT_FENCES = "native_widget_pair_recovery_intent_fences"
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _challenge_digest(challenge, ordinary_binding: str) -> str:
    require(type(challenge) is str and _CHALLENGE.fullmatch(challenge) is not None,
            "invalid_request")
    return hashlib.sha256(
        b"DJC-WIDGET-PAIR-RECOVERY-CHALLENGE-V1\n"
        + canonical([ordinary_binding, challenge])
    ).hexdigest()


def _original_response(operation_id, original):
    return {"contract_version": 1, "operation_id": operation_id,
            "original_generation": original.generation, "binding_digest": original.binding_digest}


@dataclass(frozen=True, repr=False)
class RetiredPair:
    """Ordinary pair may remain current while its native PairJournal row is retired."""

    hass: object
    observed: PairedObservation
    binding: str
    journal: RecoveryJournal
    persistence: object
    readiness: object
    invalidation_count: int

    def current(self) -> bool:
        return (self.hass.data.get(DOMAIN, {}).get(PERSISTENCE_SERVICE_KEY) is self.persistence
                and self.persistence.readiness is self.readiness and self.readiness.ready
                and self.observed.fence.invalidation_count == self.invalidation_count
                and self.observed.current(self.hass, allow_retired=True))

    async def scope(self, *, current: Callable[[], bool]):
        entry = self.observed.entry
        saved = await self.hass.async_add_executor_job(
            _read_entry, self.hass.config.path(".storage", "core.config_entries"),
            entry.entry_id, self.observed.coordinates,
        )
        require(saved and current(), "native_pair_recovery_unavailable", 503)

        def read(tx):
            identity = tx.fetchone("SELECT instance_id FROM djconnect_surface_pair_store WHERE singleton=1")
            matching = tx.fetchone(
                "SELECT binding,auth_generation FROM djconnect_surface_pairs "
                "WHERE binding=? AND entry_id=? AND state='retired'",
                (self.binding, entry.entry_id),
            )
            if matching is None:
                # Ordinary auth can outlive a terminal native generation.
                # Historical capacity or another entry never selects a grant.
                retired = tx.fetchall(
                    "SELECT binding,auth_generation FROM djconnect_surface_pairs "
                    "WHERE entry_id=? AND state='retired' LIMIT 2", (entry.entry_id,),
                )
                if len(retired) == 1:
                    matching = retired[0]
            live = tx.fetchone("SELECT 1 FROM djconnect_surface_pairs WHERE entry_id=? AND state='recorded'",
                               (entry.entry_id,))
            require(identity is not None and _generation(identity[0]) and matching is not None
                    and live is None, "native_pair_recovery_unavailable", 403)
            return Scope(*matching)

        scope = await self.persistence.async_in_transaction(read, authorize=current)
        require(current(), "native_pair_recovery_unavailable", 503)
        return scope


def _capture(hass, runtime, observed=None):
    captured = _capture_registration(hass, runtime)
    require(captured is not None and captured.coordinates[1] == "ios", "native_pair_recovery_unavailable", 403)
    if observed is None:
        observed = PairedObservation(
            runtime, captured.entry, captured.data, captured.options,
            captured.coordinates, captured.fence, captured.fence_revision,
        )
    persistence = captured.journal.persistence
    pair = RetiredPair(hass, observed, captured.binding, RecoveryJournal(persistence),
                       persistence, persistence.readiness, captured.fence.invalidation_count)
    require(pair.current(), "native_pair_recovery_unavailable", 403)
    return pair


def owner_pair(hass, entry_id):
    """Capture the owner-selected runtime without inventing a device credential."""
    require(type(entry_id) is str and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", entry_id) is not None,
            "invalid_request")
    runtime = hass.data.get(DOMAIN, {}).get(entry_id)
    require(runtime is not None, "native_pair_recovery_unavailable", 403)
    return _capture(hass, runtime)


def _intent_fences(pair):
    return pair.hass.data[DOMAIN].setdefault(_INTENT_FENCES, {})


def _own_original_intent(pair, operation_id):
    observed = pair.observed
    scope = _intent_fences(pair).get(observed.entry.entry_id)
    return (scope is not None and scope[0] == operation_id and scope[1] == pair.binding
            and scope[2] is observed.fence and scope[3] == pair.invalidation_count and pair.current())


async def prepare_recovery(pair: RetiredPair, owner_current: Callable[[], bool]):
    """Reserve a one-use ticket only while the genuine HA owner and pair hold."""

    def current():
        return pair.current() and owner_current()

    entry_id = pair.observed.entry.entry_id
    entry_digest = recovery_entry_digest(entry_id)
    async with _entry_lock(pair.hass, entry_id):
        original = await pair.scope(current=current)
        now = _wall_ms()
        stale = await pair.journal.read_open(entry_digest, current=current)
        if stale is not None:
            require(stale.record.original == original and stale.record.phase in PRECOMMIT
                    and now >= stale.record.deadline_ms, "native_pair_recovery_unavailable", 409)
            # Revoke any positively confirmed stage before freeing the same
            # entry's unique open slot. No recovery that began commit ends here.
            stage_store = _stage_store(pair)
            stage = await stage_store.async_load()
            if stage is not None:
                require(current() and _valid_stage(stage, _stage_fields(stale.record)),
                        "native_pair_recovery_unavailable", 503)
                await stage_store.async_remove()
                require(await _stage_store(pair).async_load() is None and current(),
                        "native_pair_recovery_unavailable", 503)
            require(_wall_ms() >= stale.record.deadline_ms and current(),
                    "native_pair_recovery_unavailable", 503)
            await pair.journal.advance(entry_digest, stale, replace(stale.record, phase=Phase.EXPIRED),
                                       current=current)
        challenge = secrets.token_urlsafe(32)
        now = _wall_ms()
        ticket = RecoveryRecord(str(uuid.uuid4()), original, _challenge_digest(challenge, pair.binding),
                                now, now + _LIFETIME_MS)

        def can_issue():
            return current() and ticket.issued_ms <= _wall_ms() < ticket.deadline_ms

        result = await pair.journal.reserve(entry_digest, ticket, current=can_issue)
        require(result.advanced and can_issue(), "native_pair_recovery_unavailable", 503)
        fence = pair.observed
        _intent_fences(pair)[entry_id] = (ticket.operation_id, pair.binding, fence.fence, pair.invalidation_count)
        return {**_original_response(ticket.operation_id, original), "challenge": challenge}


async def confirm_recovery(hass, headers, *, operation_id, original_generation, binding_digest, challenge):
    """Authenticate the original app and hold a confirmed ticket for protected staging."""
    require(_generation(operation_id), "invalid_request")
    original = Scope(binding_digest, original_generation)
    observed = observe_recovery_pair(hass, headers)
    pair = _capture(hass, observed.runtime, observed)
    challenge_digest = _challenge_digest(challenge, pair.binding)
    require(await pair.scope(current=pair.current) == original, "native_pair_recovery_unavailable", 403)
    entry_digest = recovery_entry_digest(pair.observed.entry.entry_id)
    state = await pair.journal.read(entry_digest, operation_id, current=pair.current)
    require(state is not None and state.record.original == original, "native_pair_recovery_unavailable", 403)
    record = state.record

    def can_confirm():
        return (_own_original_intent(pair, operation_id)
                and record.issued_ms <= _wall_ms() < record.deadline_ms)

    require(can_confirm() and record.phase in (Phase.CHALLENGE, Phase.CONFIRMED)
            and hmac.compare_digest(record.challenge_digest, challenge_digest),
            "native_pair_recovery_unavailable", 403)
    digest = hashlib.sha256(
        b"DJC-WIDGET-PAIR-RECOVERY-CONFIRM-V1\n"
        + canonical([operation_id, original_generation, binding_digest, challenge_digest])
    ).hexdigest()
    if record.phase is Phase.CONFIRMED:
        require(record.confirmation_digest == digest, "native_pair_recovery_unavailable", 403)
    else:
        confirmed = replace(record, phase=Phase.CONFIRMED, confirmation_digest=digest)
        state = (await pair.journal.advance(entry_digest, state, confirmed, current=can_confirm)).state
    require(can_confirm(), "native_pair_recovery_unavailable", 503)
    return pair, state


def _entry_lock(hass, entry_id):
    locks = hass.data[DOMAIN].setdefault(_STAGE_LOCK, WeakValueDictionary())
    return locks.setdefault(entry_id, asyncio.Lock())


def _stage_store(pair):
    from homeassistant.helpers.storage import Store

    return Store(pair.hass, 1, "djconnect_native_pair_recovery." + pair.observed.entry.entry_id,
                 private=True, atomic_writes=True)


def _stage_fields(record):
    return {**_original_response(record.operation_id, record.original),
            "deadline_ms": record.deadline_ms,
            "confirmation_digest": record.confirmation_digest}


def _valid_stage(stage, expected, *, ordinary_binding=None):
    return (type(stage) is dict
            and set(stage) == {*expected, "replacement_generation", "credential", "ordinary_binding"}
            and all(stage[name] == value for name, value in expected.items())
            and _digest(stage["ordinary_binding"])
            and (ordinary_binding is None or stage["ordinary_binding"] == ordinary_binding)
            and _generation(stage["replacement_generation"])
            and stage["replacement_generation"] != expected["original_generation"]
            and type(stage["credential"]) is str
            and _CHALLENGE.fullmatch(stage["credential"]) is not None)


async def stage_credential(pair: RetiredPair, state):
    """Store one generated replacement, then read it back before sending."""

    observed = pair.observed
    record = state.record
    expected = _stage_fields(record)
    entry_id = observed.entry.entry_id
    lock = _entry_lock(pair.hass, entry_id)

    def current():
        return (_own_original_intent(pair, record.operation_id)
                and record.issued_ms <= _wall_ms() < record.deadline_ms)

    async with lock:
        require(current() and record.phase is Phase.CONFIRMED, "native_pair_recovery_unavailable", 503)
        latest = await pair.journal.read(recovery_entry_digest(entry_id), record.operation_id, current=current)
        require(latest == state, "native_pair_recovery_unavailable", 503)
        store = _stage_store(pair)
        stage = await store.async_load()
        require(current(), "native_pair_recovery_unavailable", 503)
        if stage is None:
            stage = {**expected, "replacement_generation": str(uuid.uuid4()),
                     "credential": secrets.token_urlsafe(32), "ordinary_binding": pair.binding}
            require(not hmac.compare_digest(stage["credential"], observed.coordinates[2]),
                    "native_pair_recovery_unavailable", 503)
            await store.async_save(stage)
            require(current(), "native_pair_recovery_unavailable", 503)
            stage = await _stage_store(pair).async_load()
        require(current() and _valid_stage(stage, expected, ordinary_binding=pair.binding),
                "native_pair_recovery_unavailable", 503)
        return {**_original_response(record.operation_id, record.original), "state": "staged",
                "replacement_generation": stage["replacement_generation"], "credential": stage["credential"]}


def _device_entry(hass, device_id):
    require(re.fullmatch(r"djconnect-ios-[A-Za-z0-9]{12}", device_id) is not None,
            "unauthorized", 401)
    matches = [entry for entry in hass.config_entries.async_entries(DOMAIN)
               if {**entry.data, **entry.options}.get("device_id") == device_id]
    require(len(matches) == 1, "unauthorized", 401)
    return matches[0]


def _switch_credential(hass, pair, credential):
    """Retire in-process native work before the HA config entry changes."""
    observed = pair.observed
    require(pair.current(), "native_pair_recovery_unavailable", 503)
    entry = observed.entry
    data, options = dict(entry.data), dict(entry.options)
    data[CONF_DEVICE_TOKEN] = credential
    if CONF_DEVICE_TOKEN in options:
        options[CONF_DEVICE_TOKEN] = credential
    retire_runtime(observed.runtime)
    require(hass.config_entries.async_update_entry(entry, data=data, options=options),
            "native_pair_recovery_unavailable", 503)


async def _readback_replacement(hass, entry, token, persistence):
    # HA stores config updates asynchronously, using its public config API.
    # Observe its own durable file and its reloaded entry, never overwrite it.
    try:
        async with asyncio.timeout(20):
            while not hass.is_stopping:
                runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
                if runtime is not None and getattr(runtime, "device_token", None) == token:
                    try:
                        pair = _capture(hass, runtime)
                    except SurfacePushError:
                        pass
                    else:
                        if pair.observed.entry is entry and pair.persistence is persistence:
                            saved = await hass.async_add_executor_job(
                                _read_entry, hass.config.path(".storage", "core.config_entries"),
                                entry.entry_id, pair.observed.coordinates,
                            )
                            if saved and pair.current():
                                return pair
                await asyncio.sleep(0.2)
    except TimeoutError:
        pass
    raise RecoveryUnavailable("native_pair_recovery_unavailable")


async def _remove_committed_stage(pair, record, token):
    store = _stage_store(pair)
    stage = await store.async_load()
    if stage is not None and _valid_stage(stage, _stage_fields(record)):
        require(pair.current() and hmac.compare_digest(stage["credential"], token),
                "native_pair_recovery_unavailable", 503)
        await store.async_remove()


async def commit_recovery(hass, headers, *, operation_id, original_generation, binding_digest,
                          replacement_generation, credential_sha256):
    """Authenticate the app's staged receipt and settle exactly one replacement."""
    require(_generation(operation_id) and _generation(replacement_generation) and _digest(credential_sha256),
            "invalid_request")
    original = Scope(binding_digest, original_generation)
    device_id = one_header(headers, "X-DJConnect-Device-ID")
    authorization = one_header(headers, "Authorization")
    require(one_header(headers, "X-DJConnect-Client-Type") == "ios" and authorization.startswith("Bearer ")
            and _CHALLENGE.fullmatch(authorization[7:]) is not None, "unauthorized", 401)
    token = authorization[7:]
    actual_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    require(hmac.compare_digest(actual_digest, credential_sha256), "unauthorized", 401)
    entry = _device_entry(hass, device_id)
    entry_digest = recovery_entry_digest(entry.entry_id)
    coordinates = dict(operation_id=operation_id, original_generation=original_generation,
                       binding_digest=binding_digest)
    receipt_digest = hashlib.sha256(
        b"DJC-WIDGET-PAIR-RECOVERY-STAGED-RECEIPT-V1\n"
        + canonical([operation_id, original_generation, binding_digest, replacement_generation, credential_sha256])
    ).hexdigest()

    async with _entry_lock(hass, entry.entry_id):
        pair = owner_pair(hass, entry.entry_id)
        journal = pair.journal
        state = await journal.read(entry_digest, operation_id, current=pair.current)
        require(state is not None and state.record.original == original,
                "native_pair_recovery_unavailable", 403)
        record = state.record
        if record.phase is Phase.COMMITTED:
            receipt = await committed_widget_recovery(hass, headers, **coordinates)
            require(receipt["replacement_generation"] == replacement_generation,
                    "native_pair_recovery_unavailable", 403)
            await _remove_committed_stage(pair, record, token)
            require(pair.current(), "native_pair_recovery_unavailable", 503)
            return receipt

        stage = await _stage_store(pair).async_load()
        require(pair.current() and _valid_stage(stage, _stage_fields(record))
                and hmac.compare_digest(stage["credential"], token)
                and stage["replacement_generation"] == replacement_generation,
                "unauthorized", 401)
        if record.phase in (Phase.CONFIRMED, Phase.STAGED):
            def current():
                return (_own_original_intent(pair, operation_id)
                        and record.issued_ms <= _wall_ms() < record.deadline_ms)

            require(stage["ordinary_binding"] == pair.binding and await pair.scope(current=current) == original,
                    "native_pair_recovery_unavailable", 403)
            if record.phase is Phase.CONFIRMED:
                staged = replace(record, phase=Phase.STAGED, staged_receipt_digest=receipt_digest)
                state = (await journal.advance(entry_digest, state, staged, current=current)).state
            require(state.record.staged_receipt_digest == receipt_digest and current(),
                    "native_pair_recovery_unavailable", 403)
            committing = replace(state.record, phase=Phase.COMMITTING)
            transition = await journal.advance(entry_digest, state, committing, current=current)
            require(transition.advanced and current(), "native_pair_recovery_unavailable", 503)
            state = transition.state
            _switch_credential(hass, pair, token)
        else:
            require(record.phase in (Phase.COMMITTING, Phase.UNKNOWN)
                    and record.staged_receipt_digest == receipt_digest,
                    "native_pair_recovery_unavailable", 503)
            # A retry can finish acknowledged disk state, never repeat mutation.
            require(pair.observed.coordinates[2] == token, "native_pair_recovery_unavailable", 503)

        active = await _readback_replacement(hass, entry, token, pair.persistence)
        replacement = Scope(active.binding, replacement_generation)
        await journal.commit_replacement(entry.entry_id, state, replacement, current=active.current)
        _intent_fences(active).pop(entry.entry_id, None)
        await async_restore_pair_registration(hass, active.observed.runtime)
        await _remove_committed_stage(active, state.record, token)
        return await committed_widget_recovery(hass, headers, **coordinates)
