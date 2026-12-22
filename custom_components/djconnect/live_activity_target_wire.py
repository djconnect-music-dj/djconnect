"""Closed ordinary per-Activity target metadata and exact proof transcripts."""
from __future__ import annotations

import base64
import re
import unicodedata

from .direct_rich_wire import HASH, IDENTIFIER, canonical, digest, domain, original_uuid, require, safe_integer

from .push_evidence import PushOutcome, confirmed_push_outcome

PREFIX = "/v1/push/live-activity/ordinary/target/"
END_PATH = "/v1/push/live-activity/ordinary/dispatch"
ROLE = "live_activity_update"
UPDATE_PATH = "/v1/push/live-activity/ordinary/update"
UPDATE_SCOPE = "neutral_existing_activity_v1"
PLAYBACK_UPDATE_PATH = "/v1/push/live-activity/ordinary/playback-update"
PLAYBACK_UPDATE_SCOPE = "private_existing_activity_playback_v1"
UPDATE_SCOPES = (UPDATE_SCOPE, PLAYBACK_UPDATE_SCOPE)
PLAYBACK_MOODS = frozenset({"chill", "groove", "energy", "party"})
_PLAYBACK_FIELDS = {"item_id", "title", "artist", "position_ms", "duration_ms", "is_playing"}

_ROLE_DOMAIN = "DJC-ORDINARY-ACTIVITY-TARGET-V1"
_FIRST_ROLE_DOMAIN = "DJC-ORDINARY-ACTIVITY-FIRST-ROLE-POSSESSION-V1"
_FIRST_WITHDRAW_ROLE = "DJC-ORDINARY-ACTIVITY-FIRST-TARGET-WITHDRAW-ROLE-V1"
_FIRST_WITHDRAW_PAIR = "DJC-ORDINARY-ACTIVITY-FIRST-TARGET-WITHDRAW-PAIR-V1"
_IDENTIFIERS = {"transport_operation_id", "presentation_id", "presentation_generation"}
_HASHES = {"role_core_key_thumbprint", "owner_binding_sha256", "device_binding_sha256",
    "source_binding_sha256", "session_binding_sha256", "original_authorize_request_sha256",
    "attributes_utf8_sha256", "native_token_sha256"}
_ORIGINAL_FIELDS = _IDENTIFIERS | _HASHES | {
    "version", "token_role", "operation_id", "consent_generation", "platform", "apns_environment",
    "activity_id", "expected_registration_operation_id", "issued_at_ms", "expires_at_ms",
    "original_activity_expires_at_ms",
}
_CHALLENGE_FIELDS = {"version", "challenge_id", "nonce_b64url", "first_role",
    "original_sha256", "deadline_ms"}
_END_BINDING_FIELDS = ("transport_operation_id", "activity_id", "session_binding_sha256",
    "consent_generation", "original_authorize_request_sha256")
_END_CHALLENGE_FIELDS = {"version", "challenge_id", "nonce_b64url", "request_sha256", "deadline_ms"}
_UPDATE_FIELDS = set(_END_BINDING_FIELDS) | {
    "version", "event", "registration_operation_id", "operation_id", "issued_at_ms", "expires_at_ms",
    "revision", "source_observed_at_ms", "source_expires_at_ms",
}


def validate_target(target):
    require(target["platform"] in ("ios", "ipados") and target["apns_environment"] in ("sandbox", "production"))
    require(all(type(target[key]) is str and IDENTIFIER.fullmatch(target[key]) for key in _IDENTIFIERS))
    activity_id = target["activity_id"]
    require(type(activity_id) is str and re.fullmatch(r"[^\x00-\x20\x7f]{1,200}", activity_id))
    require(type(target["native_token_sha256"]) is str and HASH.fullmatch(target["native_token_sha256"]))
    previous = target["expected_registration_operation_id"]
    require(previous is None or original_uuid(previous))


def validate_original(original, now_ms):
    require(type(original) is dict and _ORIGINAL_FIELDS <= original.keys() <= _ORIGINAL_FIELDS | {"update_scope"})
    if "update_scope" in original:
        require(original["update_scope"] in UPDATE_SCOPES)
    domain(original)
    validate_target(original)
    require(type(original["version"]) is int and original["version"] == 1 and original["token_role"] == ROLE)
    require(all(type(original[key]) is str and HASH.fullmatch(original[key]) for key in _HASHES))
    require(original_uuid(original["operation_id"]) and original_uuid(original["consent_generation"])
        and original["expected_registration_operation_id"] != original["operation_id"])
    issued, expires, display_end = (original[key] for key in (
        "issued_at_ms", "expires_at_ms", "original_activity_expires_at_ms"))
    require(all(safe_integer(value) for value in (now_ms, issued, expires, display_end))
        and issued <= now_ms + 1000 and now_ms < expires and 0 < expires - issued <= 15_000
        and expires <= display_end <= issued + 28_800_000)
    return original


def _validate_challenge(challenge, fields, now_ms, deadline_ms):
    require(type(challenge) is dict and challenge.keys() == fields)
    domain(challenge)
    require(type(challenge["version"]) is int and challenge["version"] == 1
        and original_uuid(challenge["challenge_id"]))
    nonce = challenge["nonce_b64url"]
    require(type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce))
    require(base64.urlsafe_b64encode(base64.urlsafe_b64decode(nonce + "=")).decode().rstrip("=") == nonce)
    deadline = challenge["deadline_ms"]
    require(safe_integer(deadline) and safe_integer(deadline_ms)
        and now_ms < deadline <= min(now_ms + 5000, deadline_ms))


def signing_transcripts(original, challenge, *, now_ms, paired_evidence_expires_ms):
    """Neutral possession bytes exist only for the selected first-role nonce."""
    validate_original(original, now_ms)
    require(safe_integer(paired_evidence_expires_ms))
    _validate_challenge(challenge, _CHALLENGE_FIELDS, now_ms,
        min(original["expires_at_ms"], paired_evidence_expires_ms))
    require(type(challenge["first_role"]) is bool and challenge["original_sha256"] == digest(original))
    suffix = ["POST", PREFIX + "confirm", challenge, original]
    return canonical([_ROLE_DOMAIN, *suffix]), (
        canonical([_FIRST_ROLE_DOMAIN, *suffix]) if challenge["first_role"] else None)


def end_request(original, operation_id, *, captured_ms, deadline_ms):
    """Bind the terminal event to the exact already-confirmed Activity."""
    require(original_uuid(operation_id) and original_uuid(original["operation_id"])
        and operation_id != original["operation_id"])
    require(safe_integer(captured_ms) and safe_integer(deadline_ms)
        and captured_ms < deadline_ms <= min(captured_ms + 15_000, original["original_activity_expires_at_ms"]))
    return {key: original[key] for key in _END_BINDING_FIELDS} | {
        "version": 1, "event": "end", "registration_operation_id": original["operation_id"],
        "operation_id": operation_id, "issued_at_ms": captured_ms, "expires_at_ms": deadline_ms,
    }


def end_signing_transcript(original, operation_id, challenge, *, captured_ms, deadline_ms, now_ms):
    """No other action may use this terminal role-signing transcript."""
    request = end_request(original, operation_id, captured_ms=captured_ms, deadline_ms=deadline_ms)
    require(safe_integer(now_ms) and captured_ms <= now_ms < deadline_ms)
    _validate_challenge(challenge, _END_CHALLENGE_FIELDS, now_ms, deadline_ms)
    require(challenge["request_sha256"] == digest(request))
    return canonical(["DJC-ORDINARY-ACTIVITY-DISPATCH-V1", "POST", END_PATH, challenge, request])


def update_request(original, operation_id, *, captured_ms, deadline_ms, revision, observed_ms, stale_ms):
    """Only clock metadata for an explicitly opted-in, existing target."""
    require(original.get("update_scope") == UPDATE_SCOPE)
    return _update_request(original, operation_id, captured_ms=captured_ms, deadline_ms=deadline_ms,
        revision=revision, observed_ms=observed_ms, stale_ms=stale_ms, event="update")


def validate_playback_update(playback):
    """Closed private media payload; sender never exports a URL or cover bytes."""
    require(type(playback) is dict and playback.keys() - {"mood"} == _PLAYBACK_FIELDS)
    if "mood" in playback:
        require(type(playback["mood"]) is str and playback["mood"] in PLAYBACK_MOODS)
    item, title, artist = (playback[key] for key in ("item_id", "title", "artist"))
    require(type(item) is str and re.fullmatch(r"[a-f0-9]{24}", item))
    for value in (title, artist):
        require(type(value) is str and value and value.strip() == value
            and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value)
            and len(value.encode("utf-8")) <= 256)
    pos, length = (playback[key] for key in ("position_ms", "duration_ms"))
    require(safe_integer(pos) and safe_integer(length, 1)
        and pos <= length <= 86_400_000 and type(playback["is_playing"]) is bool)
    return dict(playback)


def playback_update_request(original, operation_id, *, captured_ms, deadline_ms, revision, observed_ms, stale_ms, playback):
    require(original.get("update_scope") == PLAYBACK_UPDATE_SCOPE)
    return _update_request(original, operation_id, captured_ms=captured_ms, deadline_ms=deadline_ms,
        revision=revision, observed_ms=observed_ms, stale_ms=stale_ms, event="playback_update") | {
        "playback": validate_playback_update(playback),
    }


def _update_request(original, operation_id, *, captured_ms, deadline_ms, revision, observed_ms, stale_ms, event):
    require(safe_integer(revision, 1)
        and all(safe_integer(value, 1) for value in (observed_ms, captured_ms, deadline_ms, stale_ms))
        and original["issued_at_ms"] <= observed_ms <= captured_ms < deadline_ms <= stale_ms
        <= min(observed_ms + 120_000, original["original_activity_expires_at_ms"]))
    return end_request(original, operation_id, captured_ms=captured_ms, deadline_ms=deadline_ms) | {
        "event": event, "revision": revision, "source_observed_at_ms": observed_ms,
        "source_expires_at_ms": stale_ms,
    }


def update_signing_transcript(request, challenge, *, now_ms):
    """Sign the exact pre-captured request in the separate update domain."""
    return _update_transcript(request, challenge, now_ms=now_ms, event="update",
        fields=_UPDATE_FIELDS, label="DJC-ORDINARY-ACTIVITY-UPDATE-V1", path=UPDATE_PATH)


def playback_update_signing_transcript(request, challenge, *, now_ms):
    require(type(request) is dict and "playback" in request)
    validate_playback_update(request["playback"])
    return _update_transcript(request, challenge, now_ms=now_ms, event="playback_update",
        fields=_UPDATE_FIELDS | {"playback"}, label="DJC-ORDINARY-ACTIVITY-PLAYBACK-UPDATE-V1", path=PLAYBACK_UPDATE_PATH)


def _update_transcript(request, challenge, *, now_ms, event, fields, label, path):
    require(type(request) is dict and request.keys() == fields and request["event"] == event
        and safe_integer(now_ms) and request["issued_at_ms"] <= now_ms < request["expires_at_ms"])
    _validate_challenge(challenge, _END_CHALLENGE_FIELDS, now_ms, request["expires_at_ms"])
    require(challenge["request_sha256"] == digest(request))
    return canonical([label, "POST", path, challenge, request])


def first_target_withdrawal_transcripts(original, challenge, *, now_ms, paired_evidence_expires_ms):
    """Negative proof may cover only the retained first-role target challenge."""
    validate_original(original, now_ms)
    require(safe_integer(paired_evidence_expires_ms))
    _validate_challenge(challenge, _CHALLENGE_FIELDS, now_ms,
        min(original["expires_at_ms"], paired_evidence_expires_ms))
    require(challenge["first_role"] is True and challenge["original_sha256"] == digest(original))
    fields = ["POST", PREFIX + "withdraw-first", challenge, original]
    return canonical([_FIRST_WITHDRAW_ROLE, *fields]), canonical([_FIRST_WITHDRAW_PAIR, *fields])


def withdrawal_signing_transcript(request):
    return canonical(["DJC-ORDINARY-ACTIVITY-WITHDRAW-V1", "POST", END_PATH + "/withdraw", request])


def activity_effect_receipt(response, operation_id, error):
    """One exact reply contract for update/end; callers keep separate policy."""
    body = response.body
    require(response.status == 200 and type(body) is dict and body.keys() == {
        "version", "state", "operation_id", "provider_status",
    } and safe_integer(body["version"], 1) and body["version"] == 1
        and body["operation_id"] == operation_id, error, 503)
    outcome = confirmed_push_outcome(body["state"], body["provider_status"])
    require(outcome in (PushOutcome.PROVIDER_ACCEPTED, PushOutcome.PROVIDER_REJECTED), error, 503)
    return outcome, body["provider_status"]
