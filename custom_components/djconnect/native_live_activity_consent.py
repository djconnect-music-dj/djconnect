"""Current Live Activity consent for one original paired iOS installation."""

from .native_widget_consent import validate_native_consent_operation
from .surface_push_contract import require


def _current_choice(tx, pair):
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
    row = tx.fetchone(
        """SELECT enabled, revision, operation_id
           FROM djconnect_native_live_activity_consent
           WHERE local_binding=? ORDER BY revision DESC LIMIT 1""", (binding,),
    )
    return tuple(row) if row is not None else (0, 0, None)


async def live_activity_consent(pair, *, service_current, enabled=None, operation_id=None, expected_revision=None):
    """Read or compare-and-set intent without granting authority to send push."""
    write = operation_id is not None
    if write:
        validate_native_consent_operation(enabled, expected_revision, operation_id)

    def authorized():
        return service_current() and pair.current()

    def apply(tx):
        current = _current_choice(tx, pair)
        if not write:
            return current
        next_choice = (int(enabled), expected_revision + 1, operation_id)
        if current == next_choice:
            return current

        binding = pair.registration.binding
        used = tx.fetchone(
            "SELECT 1 FROM djconnect_native_live_activity_consent WHERE local_binding=? AND operation_id=?",
            (binding, operation_id),
        )
        require(used is None and current[1] == expected_revision, "native_live_activity_consent_conflict", 409)
        tx.execute(
            """INSERT INTO djconnect_native_live_activity_consent(local_binding, operation_id, enabled, revision)
               VALUES(?,?,?,?)""",
            (binding, operation_id, int(enabled), expected_revision + 1),
        )
        return next_choice

    require(authorized(), "native_pair_changed", 403)
    choice = await pair.persistence.async_in_transaction(
        apply, authorize=authorized, finalize_authorize=authorized, require_full_sync=write,
    )
    require(authorized(), "native_pair_changed", 403)
    response = {"contract_version": 1, "enabled": bool(choice[0]), "revision": choice[1]}
    if write:
        response["operation_id"] = operation_id
    return response
