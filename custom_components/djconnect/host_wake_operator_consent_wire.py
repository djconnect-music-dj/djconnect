"""Exact authenticated operator/Core Live Activity readback bytes."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from hashlib import sha256
import re
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

from .direct_rich_wire import HASH, IDENTIFIER, RichError, canonical, original_uuid, require, safe_integer
from .host_wake_proxy_wire import decode_json

PATH = "/api/djconnect/v1/host-wake/operator/consent"
VERSION = "djc-host-wake-operator-consent/1"
AUDIENCE = "djconnect-host-wake-operator"
REQUEST_SIGNATURE = "x-djconnect-operator-consent-signature"
RESPONSE_SIGNATURE = "x-djconnect-core-consent-signature"
_REQUEST_DOMAIN = b"DJC-HOST-WAKE-CONSENT-REQUEST-V1\n"
_RESPONSE_DOMAIN = b"DJC-HOST-WAKE-CONSENT-RESPONSE-V1\n"
_HASH_FIELDS = ("prepare_request_sha256", "scope_sha256",
    "signed_artifact_sha256", "signed_environment_receipt_sha256")
_REQUEST_KEYS = {"version", "audience", "installation_id", "authorization_id", "handoff_id",
    "nonce", "issued_at_ms", "expires_at_ms", *_HASH_FIELDS}
WINDOW_MS = 30_000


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


def load_keys(config):
    require(type(config) is dict and config.keys() == {"purpose", "installation_id",
        "api_verify_spki_b64url", "core_signing_pkcs8_b64url"}
        and config["purpose"] == "host-wake-operator-consent-v1" and _identifier(config["installation_id"]))
    api = serialization.load_der_public_key(_decoded(config["api_verify_spki_b64url"]))
    core = serialization.load_der_private_key(_decoded(config["core_signing_pkcs8_b64url"]), None)
    require(isinstance(api, ec.EllipticCurvePublicKey) and isinstance(api.curve, ec.SECP256R1)
        and isinstance(core, ec.EllipticCurvePrivateKey) and isinstance(core.curve, ec.SECP256R1)
        and api.public_numbers() != core.public_key().public_numbers())
    return config["installation_id"], api, core


def request_current(value, now):
    require(value["issued_at_ms"] <= now < value["expires_at_ms"], "rich_not_allowed", 403)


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
        signed = _decoded(signature, 64)
        der = encode_dss_signature(int.from_bytes(signed[:32], "big"), int.from_bytes(signed[32:], "big"))
        api.verify(der, _REQUEST_DOMAIN + raw, ec.ECDSA(hashes.SHA256()))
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
    r, s = decode_dss_signature(core.sign(_RESPONSE_DOMAIN + body, ec.ECDSA(hashes.SHA256())))
    return body, _base64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
