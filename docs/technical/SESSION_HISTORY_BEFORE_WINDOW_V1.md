# Older Flow window v1

A client can use backwards Flow pagination only when the existing transport
capabilities report `capabilities.session_history_before = true` and
`contract_versions.session_history_before = 1`. An older or unrecognized
server continues the pre-existing, bounded read behavior.

On the current authenticated owner/profile and exact retained active session, use the existing detail route
`GET /api/djconnect/v1/session/history/{session_id}` with
`history_contract_version=2`, `window=before`, `anchor_entry_id` set
to a known retained entry, the exact previous response's `revision`,
and `limit` (1–50). A subsequent request uses the exact same anchor,
limit and revision with `cursor` set to the returned `previous_cursor`.
Never use the cursor with an overlapping or nonadvancing server response.

The server returns the requested owner-authorized entries in chronological
order strictly before the anchor or continuation cutoff. It echoes
`window=before`, `anchor_entry_id`, `revision`, and `window_limit`.
It reports `scanned_order_min` and `scanned_order_max` even when no
visible entries qualified. If `has_earlier` is true, continue using
`previous_cursor`; do not discard the display anchor on an empty page.
A null cursor, `has_earlier=false` and `scan_complete=true` indicate
completion. This direction does not use `next_cursor`.

Revision, original anchor, scope, limit, and direction are bound to a
process-local opaque cursor. After an append, redaction, deletion, grant
or retention change invalidates the cursor, explicitly revalidate a current
owner-visible anchor using its new retained revision. Do not restart by
guessing a cutoff or fetching the entire session. Archived sessions do not admit this new mode. The existing anchor,
tail, forward, and search behavior is unchanged. Reads do not persist
history, grant permissions, or refresh retention.

## Returning toward live within the same active Flow

Negotiate `capabilities.session_history_after == true` together with
`contract_versions.session_history_after == 1`. The same v2 request with
`window=after` instead of `before` returns strictly newer rows in ascending
order, starting after the original authorized visible anchor. Keep the same
anchor, revision and limit for continuations. The independently signed
directional cursor is exclusively `next_cursor`, `previous_cursor` is null,
and `has_later` indicates continuation even on an empty visible page.
`scanned_order_max` then advances strictly; `scan_complete` ends the scan
and there is no continuation. The same active, owner, retention, privacy,
revision, maximum scan and delivery fences apply.

Do not fallback to a walk from the start on absent capability. Existing tail,
anchor, ordinary timeline cursor and archive contracts are unchanged.
