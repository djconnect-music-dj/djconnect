"""Ordinary UIKit host-wake consent proof, separate from direct ActivityKit."""
from __future__ import annotations

import base64
from hashlib import sha256
import re
from urllib.parse import urlsplit

from .direct_rich_wire import HASH, IDENTIFIER, RichError, canonical, original_uuid, require, safe_integer

PREFIX = "/v1/push/host-app-wake/enrollment/ordinary/"
OFFER_PATH = PREFIX + "offer"
ROLE_PATH = PREFIX + "native/"
TARGET_PATH = PREFIX + "target/"
WAKE_PATH = PREFIX + "wake/"
AUDIENCE = "djconnect-host-wake-ordinary-consent"
ORIGIN_AUDIENCE = "djconnect-host-wake-ordinary-paired-origin"
_ORIGINAL_FIELDS = {"version", "transport_operation_id", "operation_id", "platform", "apns_environment",
    "consent_generation", "session_binding_sha256", "original_authorize_request_sha256",
    "role_core_key_thumbprint", "issued_at_ms", "expires_at_ms"}
_CHALLENGE_FIELDS = {"version", "audience", "first_role", "transport_operation_id", "operation_id",
    "install_credential_id", "ha_install_id", "pairing_generation", "paired_transport_sha256",
    "challenge_id", "challenge_nonce", "expires_at_ms"}
_ORIGIN_ORIGINAL_FIELDS = {"version", "ha_install_id", "transport_operation_id", "pairing_generation",
    "role_operation_id", "selected_ha_origin_sha256", "session_binding_sha256", "consent_generation",
    "original_authorize_request_sha256", "issued_at_ms", "expires_at_ms"}
_ORIGIN_CHALLENGE_FIELDS = {"version", "audience", "challenge_id", "nonce_b64url", "expires_at_ms"}


def validate_original(original, now_ms):
    require(type(original) is dict and original.keys() == _ORIGINAL_FIELDS
        and type(original["version"]) is int and original["version"] == 1
        and original["platform"] in ("ios", "ipados")
        and original["apns_environment"] in ("production", "sandbox"))
    require(type(original["transport_operation_id"]) is str and IDENTIFIER.fullmatch(original["transport_operation_id"])
        and original_uuid(original["operation_id"]) and original_uuid(original["consent_generation"]))
    require(all(type(original[key]) is str and HASH.fullmatch(original[key]) for key in
        ("session_binding_sha256", "original_authorize_request_sha256", "role_core_key_thumbprint")))
    issued, expires = original["issued_at_ms"], original["expires_at_ms"]
    require(all(safe_integer(value) for value in (now_ms, issued, expires))
        and now_ms - 15_000 < issued <= now_ms + 1000 and now_ms < expires and 0 < expires - issued <= 15_000)
    return original


def signing_transcripts(original, challenge, neutral, *, now_ms):
    """Bind the API nonce, existing real neutral pair and distinct role key."""
    validate_original(original, now_ms)
    require(type(challenge) is dict and challenge.keys() == _CHALLENGE_FIELDS)
    require(type(challenge["version"]) is int and challenge["version"] == 1 and challenge["audience"] == AUDIENCE
        and type(challenge["first_role"]) is bool and original_uuid(challenge["challenge_id"])
        and type(challenge["paired_transport_sha256"]) is str and HASH.fullmatch(challenge["paired_transport_sha256"]))
    require(original["transport_operation_id"] == neutral["operation_id"]
        and original["apns_environment"] == neutral["apns_environment"]
        and original["role_core_key_thumbprint"] != neutral["core_key_thumbprint"])
    require(all(challenge[key] == neutral[key] for key in ("install_credential_id", "ha_install_id", "pairing_generation"))
        and challenge["transport_operation_id"] == original["transport_operation_id"]
        and challenge["operation_id"] == original["operation_id"])
    nonce, expires = challenge["challenge_nonce"], challenge["expires_at_ms"]
    require(type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce))
    require(base64.urlsafe_b64encode(base64.urlsafe_b64decode(nonce + "=")).decode().rstrip("=") == nonce)
    require(safe_integer(expires) and safe_integer(neutral["evidence_expires_at_ms"])
        and now_ms < expires <= min(now_ms + 5000, original["expires_at_ms"], neutral["evidence_expires_at_ms"]))
    suffix = ["POST", PREFIX + "confirm", challenge, original]
    return canonical(["DJC-HOST-WAKE-ORDINARY-CONSENT-V1", *suffix]), (
        canonical(["DJC-HOST-WAKE-ORDINARY-FIRST-ROLE-POSSESSION-V1", *suffix])
        if challenge["first_role"] else None)



def role_signing_transcript(challenge, original):
    domain = "DJC-HOST-WAKE-ORDINARY-NATIVE-ROLE-V1"
    if "resume" in challenge or "selected_ha_origin_sha256" in challenge:
        origin = challenge.get("selected_ha_origin_sha256")
        require(challenge.get("resume") is True and type(origin) is str and HASH.fullmatch(origin))
        domain = "DJC-HOST-WAKE-ORDINARY-NATIVE-ROLE-RESUME-V1"
    return canonical([domain, "POST", ROLE_PATH + "complete", challenge, original])


def paired_https_origin_digest(value):
    """Normalize the same HTTPS root, host case and default port as the Apple client."""
    require(type(value) is str and value.startswith("https://") and value.isascii()
        and len(value) <= 2048 and not any(ord(char) <= 32 or ord(char) == 127 for char in value)
        and not any(char in value for char in "@\\%?#"))
    try:
        parsed = urlsplit(value)
        hostname, port = parsed.hostname, parsed.port
    except ValueError:
        raise RichError() from None
    require(hostname and parsed.path in ("", "/") and port != 0)
    host = f"[{hostname}]" if ":" in hostname else hostname
    endpoint = host if port is None else f"{host}:{port}"
    require(parsed.netloc.lower() == endpoint)
    origin = host if port == 443 else endpoint
    return sha256(f"https://{origin}".encode("ascii")).hexdigest()


def paired_origin_signing_transcript(challenge, original, *, now_ms, original_deadline_ms):
    """Encode only the closed v1 tuple after its current owner validated its bindings."""
    require(type(original) is dict and original.keys() == _ORIGIN_ORIGINAL_FIELDS
        and type(original["version"]) is int and original["version"] == 1)
    require(type(challenge) is dict and challenge.keys() == _ORIGIN_CHALLENGE_FIELDS
        and type(challenge["version"]) is int and challenge["version"] == 1
        and challenge["audience"] == ORIGIN_AUDIENCE and original_uuid(challenge["challenge_id"]))
    nonce = challenge["nonce_b64url"]
    require(type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce)
        and base64.urlsafe_b64encode(base64.urlsafe_b64decode(nonce + "=")).decode().rstrip("=") == nonce)
    issued, expires, challenge_end = original["issued_at_ms"], original["expires_at_ms"], challenge["expires_at_ms"]
    require(all(safe_integer(value) for value in (now_ms, issued, expires, challenge_end, original_deadline_ms))
        and now_ms - 15_000 < issued <= now_ms + 1000
        and max(now_ms, issued) < expires <= min(issued + 15_000, original_deadline_ms)
        and now_ms < challenge_end <= min(now_ms + 5000, expires))
    return canonical(["DJC-HOST-WAKE-ORDINARY-PAIRED-ORIGIN-V1", challenge, original])
