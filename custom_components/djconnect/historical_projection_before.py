"""Additive bounded anchored Flow windows using the existing owner query/storage fences."""

from __future__ import annotations

from .historical_projection_query import HistoricalProjectionAccessDenied, HistoricalProjectionQueryService
from .persistence.sessions import ACTIVE
from .session_history_projection import (
    HistoryQueryError,
    checked_limit,
    entry_retained,
    public_session,
    revision_scope,
)


async def async_timeline_before(
    query: HistoricalProjectionQueryService, owner: str, session_id: str, *, anchor_entry_id: str,
    revision: str, limit: int = 20, cursor: str = "",
) -> tuple[dict, dict]:
    return await async_timeline_anchored(query, owner, session_id, anchor_entry_id=anchor_entry_id,
                                         revision=revision, limit=limit, cursor=cursor, window="before")


async def async_timeline_anchored(
    query: HistoricalProjectionQueryService, owner: str, session_id: str, *, anchor_entry_id: str,
    revision: str, window: str, limit: int = 20, cursor: str = "",
) -> tuple[dict, dict]:
    """An owner-bound directional keyset window; never materialize the whole history.

    Return the authorized anchor privately for the final transport deadline
    fence. Neither its body nor its order is copied to the public window.
    """
    checked_limit(limit)
    if window not in {"before", "after"}:
        raise HistoryQueryError("invalid_history_window")
    backwards = window == "before"
    if not isinstance(anchor_entry_id, str) or not 1 <= len(anchor_entry_id) <= 256:
        raise HistoryQueryError("invalid_history_window")
    if (not isinstance(revision, str) or not 1 <= len(revision) <= 1024
            or not isinstance(cursor, str) or len(cursor) > 4096):
        raise HistoryQueryError("invalid_history_cursor")
    session = await query._session(owner, session_id)
    if session["lifecycle_status"] != ACTIVE:
        raise HistoricalProjectionAccessDenied("session_unavailable")
    if revision != session["revision"]:
        raise HistoryQueryError("invalid_history_cursor")
    raw_anchor = await query._repository.async_entry_record(owner, session_id, anchor_entry_id)
    anchor = await query._project_entry(owner, raw_anchor) if raw_anchor else None
    if (anchor is None or not entry_retained(anchor) or type(anchor["order"]) is not int
            or anchor["order"] < 1):
        raise HistoricalProjectionAccessDenied("entry_unavailable")
    cutoff = anchor["order"]
    scope = {
        **revision_scope(owner, session, f"timeline_{window}"),
        "anchor_entry_id": anchor_entry_id,
        "anchor_order": cutoff,
        "limit": limit,
    }
    if cursor:
        cutoff = query._history_cursor.decode(cursor, scope)
        if (type(cutoff) is not int or cutoff <= 0
                or (cutoff >= anchor["order"] if backwards else cutoff <= anchor["order"])):
            raise HistoryQueryError("invalid_history_cursor")

    # Existing owner+session composite index; take one bounded look-ahead.
    rows = await query._repository.async_entry_records(
        owner, session_id, limit=251,
        **({"before": cutoff, "descending": True} if backwards else {"after": cutoff}),
    )
    replacements = await query._feed_replacements(owner, session_id, rows[:250])
    visible = []
    first_scanned = last_scanned = None
    scanned_count = 0
    for row in rows[:250]:
        last_scanned = row["order"]
        if first_scanned is None:
            first_scanned = last_scanned
        scanned_count += 1
        if row["kind"] == "playback_observed" and row["reference_id"] in replacements:
            continue
        entry = await query._project_entry(owner, row)
        if entry is not None:
            visible.append(entry)
        if len(visible) >= limit:
            break
    if backwards:
        visible.reverse()
    has_more = last_scanned is not None and len(rows) > scanned_count
    continuation = query._history_cursor.encode(scope, last_scanned) if has_more else None
    scanned_min, scanned_max = ((last_scanned, first_scanned) if backwards
                                else (first_scanned, last_scanned))
    latest = await query._session(owner, session_id)
    if latest["lifecycle_status"] != ACTIVE or latest["revision"] != revision:
        raise HistoryQueryError("invalid_history_cursor")
    query._validate_entry_deadlines([anchor, *visible, *replacements.values()])
    query._project_public_images(owner, visible)
    return {
        "success": True,
        "schema_version": 1,
        "session": public_session(session),
        "entries": visible,
        "revision": revision,
        "next_cursor": continuation if not backwards else None,
        "previous_cursor": continuation if backwards else None,
        "coverage": "bounded_saved_entry_window",
        "window": window,
        "anchor_entry_id": anchor_entry_id,
        "scanned_order_min": scanned_min,
        "scanned_order_max": scanned_max,
        "scan_complete": not has_more,
        ("has_earlier" if backwards else "has_later"): has_more,
        "window_limit": limit,
    }, anchor
