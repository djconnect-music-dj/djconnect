"""Bounded owner projections and stateless query cursors, never a history authority."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
import hmac
import json
import re
import secrets
import unicodedata


_BEYOND_LATIN1 = re.compile(r"[^\x00-\xff]")
_NON_SINGLE_UTF16 = re.compile(r"[\ud800-\udfff\U00010000-\U0010ffff]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


class HistoryQueryError(ValueError):
    """Stable application error for malformed/stale history queries."""


def normalize_text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def text_highlights(text: str, query: str) -> list[dict]:
    """NFKC/casefold matching with original UTF-16 cluster boundaries for Swift."""
    return text_highlights_for_normalized_query(text, normalize_text(query))


def text_highlights_for_normalized_query(text: str, needle: str) -> list[dict]:
    """Reuse one page's NFKC-casefolded search term across its eligible entries."""
    if not needle:
        return []
    if text.isascii():
        # ASCII folds one-to-one and each character is one UTF-16 code unit.
        # Only the query still needs Unicode normalization (e.g. fullwidth).
        value, spans = text.lower(), None
    else:
        # Substrings of NFKC text are also NFKC. On a casefold miss no
        # cluster can contribute a mark. Keep the UTF-16 error for surrogates.
        nfkc = unicodedata.is_normalized("NFKC", text)
        folded = text.casefold() if nfkc else ""
        if nfkc and needle not in folded and not _SURROGATE.search(text):
            return []
        # Without casefold expansion, direct offsets are safe when each
        # cluster occupies one UTF-16 unit. Latin-1 always passes both tests.
        if nfkc and len(folded) == len(text) and (
            not _BEYOND_LATIN1.search(text)
            or (
                not _NON_SINGLE_UTF16.search(text)
                and not any(map(unicodedata.combining, text))
            )
        ):
            value, spans = folded, None
        elif nfkc and len(folded) == len(text):
            value, spans = folded, _one_to_one_utf16_spans(text)
        else:
            value, spans = _normalized_text_spans(text, nfkc=nfkc)
    at = 0
    found = []
    while len(found) < 100:
        index = value.find(needle, at)
        if index < 0:
            break
        end = index + len(needle)
        left, right = (index, end) if spans is None else (spans[index][0], spans[end - 1][1])
        mark = {"start_utf16": left, "length_utf16": right - left}
        # Matches advance in source order. Casefold expansion can repeat
        # the previous UTF-16 range, but never an earlier distinct range.
        if spans is None or not found or found[-1] != mark:
            found.append(mark)
        at = end
    return found


def _one_to_one_utf16_spans(text: str) -> list[tuple[int, int]]:
    """Map one-to-one casefolds to full UTF-16 clusters in already normalized text."""
    spans = []
    offset = 0
    cluster_index = cluster_offset = 0
    for index, char in enumerate(text):
        point = ord(char)
        if 0xD800 <= point <= 0xDFFF:
            char.encode("utf-16-le")
        if index and not unicodedata.combining(char):
            if index - cluster_index == 1:
                spans.append((cluster_offset, offset))
            else:
                spans.extend([(cluster_offset, offset)] * (index - cluster_index))
            cluster_index = index
            cluster_offset = offset
        offset += 2 if point > 0xFFFF else 1
    spans.extend([(cluster_offset, offset)] * (len(text) - cluster_index))
    return spans


def _normalized_text_spans(text: str, *, nfkc: bool) -> tuple[str, list[tuple[int, int]]]:
    """Map normalized non-ASCII text back to the original UTF-16 clusters."""
    normalized = []
    spans = []
    cluster = ""
    start = 0
    offset = 0

    def emit(folded, first, last):
        normalized.append(folded)
        span = (first, last)
        if len(folded) == 1:
            spans.append(span)
        else:
            spans.extend([span] * len(folded))

    for char in text:
        point = ord(char)
        if 0xD800 <= point <= 0xDFFF:
            # Preserve strict UTF-16 encoding errors for unpaired surrogates.
            char.encode("utf-16-le")
        if cluster and not unicodedata.combining(char):
            # NFKC substrings need no further normalization. For other text,
            # only adjacent ASCII clusters have that same guarantee here.
            independent = nfkc or (cluster.isascii() and char.isascii())
            folded = cluster.casefold() if independent else normalize_text(cluster)
            if independent or normalize_text(cluster + char) == folded + normalize_text(char):
                emit(folded, start, offset)
                cluster = ""
                start = offset
        cluster += char
        offset += 2 if point > 0xFFFF else 1
    if cluster:
        emit(normalize_text(cluster), start, offset)
    return "".join(normalized), spans


class HistoryCursorCodec:
    """Query-only, process-local signing key; no durable Broadcast/recovery token."""

    def __init__(self):
        self._key = secrets.token_bytes(32)

    def encode(self, scope: dict, after) -> str:
        body = json.dumps({**scope, "after": after}, sort_keys=True).encode()
        return base64.urlsafe_b64encode(body + hmac.digest(self._key, body, "sha256")).decode()

    def decode(self, token: str, scope: dict):
        try:
            if not isinstance(token, str) or len(token) > 4096:
                raise ValueError()
            data = base64.b64decode(token, altchars=b"-_", validate=True)
            body, signature = data[:-32], data[-32:]
            if not hmac.compare_digest(hmac.digest(self._key, body, "sha256"), signature):
                raise ValueError()
            value = json.loads(body)
            after = value.pop("after")
            offset_ok = isinstance(after, int) and not isinstance(after, bool) and after >= 0
            keyset_ok = (
                isinstance(after, list)
                and len(after) == 2
                and all(isinstance(x, str) and 0 < len(x) <= 128 for x in after)
            )
            if value != scope or not (offset_ok or keyset_ok):
                raise ValueError()
            return after
        except (ValueError, TypeError, KeyError, UnicodeError) as exc:
            raise HistoryQueryError("invalid_history_cursor") from exc


def publication_receipt(body: dict, reason: str) -> dict:
    return {**{key:body[key] for key in ('moment_id','moment_type','persona','persona_revision','locale') if key in body},
            'content_state':'unavailable','unavailable_reason':reason}


def entry_retained(entry: dict) -> bool:
    """The original entry deadline is live authority, not a refreshed lease."""
    try:
        return datetime.fromisoformat(entry["retained_until"]) > datetime.now(UTC)
    except (KeyError, ValueError, TypeError):
        return False


def project_entry(row: dict) -> dict | None:
    """Only explicitly qualified, owner-visible, retained entry bodies escape storage."""
    if row["visibility"] != "owner" or row["revoked_at"]:
        return None
    try:
        if not entry_retained(row):
            return None
        body = json.loads(row["body"])
        if not isinstance(body, dict):
            return None
    except (ValueError, TypeError):
        return None
    result = {
        k: row[k]
        for k in ("entry_id", "session_id", "order", "kind", "occurred_at", "retained_until")
    }
    result["historical_view_only"] = True
    result["current_display_allowed"] = False
    if row["kind"] == "imported_snapshot":
        # Imported text is a historical record with no source or playback authority.
        result.update(text=body.get("text"), speech_available=False, imported=True)
        if isinstance(body.get("playback"), dict):
            result["playback"] = {key: body["playback"].get(key) for key in ("title", "artist", "album")}
    elif row["kind"] == "playback_observed":
        if body.get("coverage") != "observed_playing_not_full_listen":
            return None
        # json.loads created a private body for this projection.
        body.pop("source_context", None)
        result["playback"] = body
        labels = [str(body[key]) for key in ("title", "artist", "album") if body.get(key)]
        result["text"] = " · ".join(labels)
        result["requires_spotify_attribution"] = body.get("provider") == "Spotify"
    elif row["kind"] == "dj_moment":
        if body.get("archive_basis") not in {
            "cc0_normalized_fields_v1",
            "runtime_authored_direction_v1",
            "runtime_accepted_settings_v1",
            "owner_metadata_narration_v1",
            "public_artist_narration_v1",
            "public_live_impression_v1", "public_music_origin_v1",
        }:
            return None
        if body.get("archive_basis") == "public_music_origin_v1":
            from .music_origin import checked
            if checked(body.get("music_origin")) is None:
                return None
        if body.get("archive_basis") == "public_live_impression_v1":
            from .live_impression import checked
            if checked(body.get("live_impression")) is None:
                return None
        result.update({k: v for k, v in body.items() if k not in {"session_media_reference", "source_context", "live_impression_reference", "user_requested_owner"}})
    elif row["kind"] in {"dj_publication", "dj_silence"}:
        # Only Core-owned publication identity escapes: no unavailable source
        # body, attribution, artwork or model/speech input is reconstructed.
        result.update({key: body[key] for key in (
            "moment_id", "moment_type", "content_state", "unavailable_reason",
            "persona", "persona_revision", "locale") if key in body})
        result["text"] = None
        result["speech_available"] = False
    elif row["kind"] in {"conversation_user", "conversation_dj"}:
        # Text is resolved by the existing Ask DJ history authority, never copied here.
        result["conversation_reference"] = body
    else:
        return None
    return result


def revision_scope(owner: str, session: dict, mode: str, query: str = "") -> dict:
    from .history_entry_contract import cursor_scope
    return cursor_scope({
        "profile_id": owner,
        "session_id": session["session_id"],
        "revision": session["revision"],
        "mode": mode,
        "query": query,
    })


def checked_limit(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 50:
        raise HistoryQueryError("invalid_history_limit")
    return value


def public_session(session: dict) -> dict:
    result = {
        k: session[k]
        for k in (
            "session_id",
            "lifecycle_status",
            "created_at",
            "started_at",
            "ended_at",
            "interrupted_at",
            "revision",
        )
    }
    if "summary" in session:
        import copy

        summary = copy.deepcopy(session["summary"])
        summary["session_revision"] = session["revision"]
        for metric in ("tracks_observed", "moments_published", "mood"):
            summary[metric]["revision"] = session["revision"]
        result["summary"] = summary
    result["read_only"] = session["lifecycle_status"] in {"ENDED", "INTERRUPTED"}
    result["history_coverage"] = "saved_entries_only_no_retrospective_observations"
    return result


def session_retained(session: dict, *, retention_days: int = 90) -> bool:
    from datetime import timedelta

    stamp = session["ended_at"] or session["interrupted_at"] or session["created_at"]
    try:
        return bool(
            session["history_enabled"]
            and (session['lifecycle_status'] in {'OPENING', 'ACTIVE'}
                 or datetime.fromisoformat(stamp) > datetime.now(UTC) - timedelta(days=retention_days))
        )
    except (ValueError, TypeError):
        return False


def is_playback_occurrence(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"occurrence-[a-f0-9]{32}", value) is not None


def new_observation_reference() -> str:
    # Core event identity, explicitly NOT a provider Playback Instance Identity.
    from uuid import uuid4

    return "observation-" + uuid4().hex
