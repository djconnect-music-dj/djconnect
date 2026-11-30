"""Read back a durably committed same-entry iOS WidgetKit pair recovery."""

from __future__ import annotations

import hashlib

from .direct_rich_pair import capture_widget_pair
from .direct_rich_wire import canonical, one_header
from .native_pair_enrollment import _durable_pair
from .native_pair_recovery_data import Phase, Scope, _generation
from .native_pair_recovery_journal import RecoveryJournal
from .surface_push_contract import require


def recovery_entry_digest(entry_id: str) -> str:
    return hashlib.sha256(
        b"DJC-NATIVE-PAIR-RECOVERY-ENTRY-V1\n" + canonical([entry_id])
    ).hexdigest()


async def committed_widget_recovery(
    hass, headers, *, operation_id, original_generation, binding_digest
):
    """Return a receipt only to the exact, durably active replacement bearer."""
    require(_generation(operation_id), "invalid_request")
    original = Scope(binding_digest, original_generation)
    device_id = one_header(headers, "X-DJConnect-Device-ID")
    client_type = one_header(headers, "X-DJConnect-Client-Type")
    require(client_type == "ios", "native_pair_recovery_unavailable", 403)
    pair = capture_widget_pair(
        hass, headers, device_id=device_id, client_type=client_type
    )
    try:
        active = Scope(pair.registration.binding, pair.acknowledgement.auth_generation)
        require(active.generation != original.generation,
                "native_pair_recovery_unavailable", 403)
        state = await RecoveryJournal(pair.persistence).read(
            recovery_entry_digest(pair.entry.entry_id), operation_id, current=pair.current
        )
        require(
            state is not None and state.record.phase is Phase.COMMITTED
            and state.record.original == original and state.record.replacement == active,
            "native_pair_recovery_unavailable", 503,
        )
        # COMMITTED is terminal in the recovery journal. Recheck the mutable
        # pairing last, against both the saved config and original PairJournal.
        await _durable_pair(pair)
        credential_sha256 = hashlib.sha256(pair.coordinates[2].encode("ascii")).hexdigest()
        return {
            "contract_version": 1,
            "operation_id": operation_id,
            "original_generation": original.generation,
            "binding_digest": original.binding_digest,
            "state": "committed",
            "replacement_generation": active.generation,
            "credential_sha256": credential_sha256,
        }
    finally:
        pair.retire()
