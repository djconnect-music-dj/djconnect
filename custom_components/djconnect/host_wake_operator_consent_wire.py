"""Exact authenticated operator/Core Live Activity readback bytes."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from hashlib import sha256
import re
import secrets
import time
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

from . import host_wake_api_wire as api
from .direct_rich_wire import HASH, IDENTIFIER, RichError, canonical, original_uuid, require, safe_integer
from .host_wake_proxy_wire import decode_json

PATH = "/api/djconnect/v1/host-wake/operator/consent"
DISPATCH_PATH = "/api/djconnect/v1/host-wake/operator/dispatch-consent"
PAIRED_PATH = "/api/djconnect/v1/session/rich/push/handoff"
INTAKE_PATH = "/v1/push/host-app-wake/operator/consent-intents"
VERSION = "djc-host-wake-operator-consent/1"
AUDIENCE = "djconnect-host-wake-operator"
REQUEST_SIGNATURE = "x-djconnect-operator-consent-signature"
RESPONSE_SIGNATURE = "x-djconnect-core-consent-signature"
_REQUEST_DOMAIN = b"DJC-HOST-WAKE-CONSENT-REQUEST-V1\n"
_RESPONSE_DOMAIN = b"DJC-HOST-WAKE-CONSENT-RESPONSE-V1\n"
_INTENT_DOMAIN = b"DJC-HOST-WAKE-CONSENT-INTENT-V1\n"
_ACK_DOMAIN = b"DJC-HOST-WAKE-CONSENT-INTENT-ACK-V1\n"
_HASH_FIELDS = ("prepare_request_sha256", "scope_sha256",
    "signed_artifact_sha256", "signed_environment_receipt_sha256")
_REQUEST_KEYS = {"version", "audience", "installation_id", "authorization_id", "handoff_id",
    "nonce", "issued_at_ms", "expires_at_ms", *_HASH_FIELDS}
WINDOW_MS = 30_000
DISPATCH_WINDOW_MS = 2_500
_DISPATCH_CLOCK_SKEW_MS = 1_000
_DISPATCH_VERSION = "djc-host-wake-dispatch-consent/1"
_DISPATCH_REQUEST_DOMAIN = b"DJC-HOST-WAKE-DISPATCH-CONSENT-REQUEST-V1\n"
_DISPATCH_RESPONSE_DOMAIN = b"DJC-HOST-WAKE-DISPATCH-CONSENT-RESPONSE-V1\n"
_DISPATCH_SCOPE = ("authorization_id", "core_purpose_id", "original_sha256", "operation_id", "wake_request_sha256")
_DISPATCH_KEYS = {"version", "audience", "installation_id", "nonce", "issued_at_ms", "expires_at_ms", *_DISPATCH_SCOPE}


def utc_ms():
    return time.time_ns() // 1_000_000


def _base64(raw):
    return urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decoded(value, length=None):
    require(type(value) is str and 0 < len(value) <= 512 and re.fullmatch(r"[A-Za-z0-9_-]+", value))
    raw = urlsafe_b64decode(value + "=" * (-len(value) % 4))
    require(_base64(raw) == value and (length is None or len(raw) == length))
    return raw


def _identifier(value):
    return type(value) is str and IDENTIFIER.fullmatch(value) is not None


def _origin(value):
    require(type(value) is str and value.isascii() and len(value) <= 256
        and not any(char.isspace() for char in value))
    url = urlsplit(value)
    require(url.scheme == "https" and url.hostname and url.username is None and url.password is None
        and not url.path and not url.query and not url.fragment and value == "https://" + url.netloc)
    require(url.port is None or 0 < url.port <= 65535)
    return value


def load_keys(config):
    fields = {"purpose", "installation_id", "api_verify_spki_b64url", "core_signing_pkcs8_b64url"}
    require(type(config) is dict and (config.keys() == fields or config.keys() == fields | {"api_intake_origin"})
        and config["purpose"] == "host-wake-operator-consent-v1" and _identifier(config["installation_id"]))
    origin = _origin(config["api_intake_origin"]) if "api_intake_origin" in config else None
    api = serialization.load_der_public_key(_decoded(config["api_verify_spki_b64url"]))
    core = serialization.load_der_private_key(_decoded(config["core_signing_pkcs8_b64url"]), None)
    require(isinstance(api, ec.EllipticCurvePublicKey) and isinstance(api.curve, ec.SECP256R1)
        and isinstance(core, ec.EllipticCurvePrivateKey) and isinstance(core.curve, ec.SECP256R1)
        and api.public_numbers() != core.public_key().public_numbers())
    return config["installation_id"], api, core, origin


def _verify(signature, domain, body, key):
    signed = _decoded(signature, 64)
    der = encode_dss_signature(int.from_bytes(signed[:32], "big"), int.from_bytes(signed[32:], "big"))
    key.verify(der, domain + body, ec.ECDSA(hashes.SHA256()))


def _sign(domain, body, key):
    r, s = decode_dss_signature(key.sign(domain + body, ec.ECDSA(hashes.SHA256())))
    return _base64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def request_current(value, now):
    require(value["issued_at_ms"] <= now < value["expires_at_ms"], "rich_not_allowed", 403)


def dispatch_current(value, now):
    require(value["issued_at_ms"] <= now + _DISPATCH_CLOCK_SKEW_MS
        and now < value["expires_at_ms"], "rich_not_allowed", 403)


def authenticate_dispatch(raw, signature, installation_id, api):
    try:
        value = decode_json(raw)
        require(type(value) is dict and value.keys() == _DISPATCH_KEYS and raw == canonical(value)
            and value["version"] == _DISPATCH_VERSION and value["audience"] == AUDIENCE
            and value["installation_id"] == installation_id
            and all(_identifier(value[key]) for key in ("authorization_id", "core_purpose_id", "operation_id")))
        require(all(type(value[key]) is str and HASH.fullmatch(value[key])
            for key in ("original_sha256", "wake_request_sha256")))
        _decoded(value["nonce"], 32)
        require(safe_integer(value["issued_at_ms"], 1) and safe_integer(value["expires_at_ms"], 1)
            and 0 < value["expires_at_ms"] - value["issued_at_ms"] <= DISPATCH_WINDOW_MS)
        _verify(signature, _DISPATCH_REQUEST_DOMAIN, raw, api)
    except (ValueError, InvalidSignature):
        raise RichError("rich_not_allowed", 403) from None
    return value, sha256(raw).hexdigest()


def dispatch_response(value, request_digest, observed, deadline, core):
    dispatch_current(value, observed)
    require(observed < deadline <= value["expires_at_ms"], "rich_not_allowed", 403)
    body = canonical({**value, "request_sha256": request_digest,
        "observed_at_ms": observed, "current_until_ms": deadline})
    return body, _sign(_DISPATCH_RESPONSE_DOMAIN, body, core)


def authenticate(raw, signature, installation_id, api):
    """Authenticate explicit operator intent before looking up any handoff."""
    try:
        value = decode_json(raw)
        require(type(value) is dict and value.keys() == _REQUEST_KEYS and raw == canonical(value)
            and value["version"] == VERSION and value["audience"] == AUDIENCE
            and value["installation_id"] == installation_id and _identifier(value["authorization_id"])
            and original_uuid(value["handoff_id"]))
        require(all(type(value[name]) is str and HASH.fullmatch(value[name]) for name in _HASH_FIELDS))
        _decoded(value["nonce"], 32)
        require(safe_integer(value["issued_at_ms"], 1) and safe_integer(value["expires_at_ms"], 1)
            and 0 < value["expires_at_ms"] - value["issued_at_ms"] <= WINDOW_MS)
        _verify(signature, _REQUEST_DOMAIN, raw, api)
        request_current(value, utc_ms())
    except (ValueError, InvalidSignature):
        raise RichError("rich_not_allowed", 403) from None
    return value, sha256(raw).hexdigest()


def response(value, request_digest, witness, observed, core):
    """Sign the exact current witness inside its original owning task."""
    require(all(value[name] == actual for name, actual in (
        ("prepare_request_sha256", witness.prepare_request_sha256),
        ("scope_sha256", witness.role_scope_sha256),
        ("signed_artifact_sha256", witness.signed_host.artifact_sha256),
        ("signed_environment_receipt_sha256", witness.signed_host.signed_environment_receipt_sha256),
    )), "rich_not_allowed", 403)
    request_current(value, observed)
    original = witness.original
    require(original.surface == "live_activity" and value["handoff_id"] == witness.handoff_id
        and original.issued_ms <= observed < min(original.expires_ms, witness.request_expires_at_ms),
        "rich_not_allowed", 403)
    body = canonical({
        "version": VERSION, "audience": AUDIENCE,
        **{name: value[name] for name in ("installation_id", "authorization_id", "handoff_id", "nonce", *_HASH_FIELDS)},
        "request_sha256": request_digest, "original_generation": witness.original_generation,
        "original_operation_id": original.operation_id, "original_purpose_id": original.purpose_id,
        "original_authorize_request_sha256": original.request_hash, "intent_sha256": witness.intent_sha256,
        "original_display_expires_at_ms": original.expires_ms,
        "handoff_expires_at_ms": witness.request_expires_at_ms, "observed_at_ms": observed,
    })
    return body, _sign(_RESPONSE_DOMAIN, body, core)


def intent(witness, installation_id, observed, core):
    role_lookup = api.request("authorization/resolve", decode_json(witness.role_lookup))
    require(observed < witness.request_expires_at_ms, "rich_unavailable", 503)
    original = witness.original
    value = {"version": VERSION, "audience": AUDIENCE, "installation_id": installation_id,
        "handoff_id": witness.handoff_id, "prepare_request_sha256": witness.prepare_request_sha256,
        "scope_sha256": witness.role_scope_sha256, "role_scope": role_lookup["scope"],
        "signed_artifact_sha256": witness.signed_host.artifact_sha256,
        "signed_environment_receipt_sha256": witness.signed_host.signed_environment_receipt_sha256,
        "original_generation": witness.original_generation, "original_purpose_id": original.purpose_id,
        "original_operation_id": original.operation_id, "original_authorize_request_sha256": original.request_hash,
        "intent_sha256": witness.intent_sha256, "handoff_expires_at_ms": witness.request_expires_at_ms,
        "observed_at_ms": observed, "nonce": _base64(secrets.token_bytes(32))}
    raw = canonical(value)
    return value, raw, _sign(_INTENT_DOMAIN, raw, core)


def verify_ack(raw, signature, sent, sent_digest, now, api_key):
    try:
        value = decode_json(raw)
        require(type(value) is dict and value.keys() == {"version", "audience", "intent_request_sha256",
            "nonce", "handoff_id", "authorization_id", "accepted_at_ms"} and raw == canonical(value))
        _verify(signature, _ACK_DOMAIN, raw, api_key)
        require(value["version"] == VERSION and value["audience"] == AUDIENCE
            and value["intent_request_sha256"] == sent_digest and value["nonce"] == sent["nonce"]
            and value["handoff_id"] == sent["handoff_id"] and _identifier(value["authorization_id"])
            and safe_integer(value["accepted_at_ms"], 1))
        require(sent["observed_at_ms"] <= value["accepted_at_ms"] <= now < sent["handoff_expires_at_ms"])
    except (ValueError, InvalidSignature):
        raise RichError("rich_unavailable", 503) from None
    return value["authorization_id"]
