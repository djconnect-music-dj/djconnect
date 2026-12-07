"""Local ordinary UIKit target validation, separate from enrollment or send authority."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from . import host_wake_api_wire as receiving, host_wake_target_wire as command
from .direct_rich_wire import canonical, original_uuid, require, safe_integer
from .host_wake_ordinary_wire import TARGET_PATH, validate_original

_SCOPE = ("transport_operation_id", "platform", "apns_environment", "consent_generation",
    "session_binding_sha256", "original_authorize_request_sha256", "role_core_key_thumbprint")
_ROLE_SCOPE = _SCOPE[1:]
_ROLE_FIELDS = {"version", "state", "role_operation_id", "offer_id", "host_installation_id",
    "native_key_id_b64", "signed_environment_receipt_sha256", "expires_at_ms", *_ROLE_SCOPE}


@dataclass(frozen=True, repr=False)
class OrdinaryHostWakeTarget:
    """Immutable comparison data from an independently retained authorized native original."""

    role_operation_id: str
    _native_original: bytes
    _witness: bytes
    _deadline_ms: int
    retain_session: bool

    @classmethod
    def bind(cls, retained_original, *, role, role_witness, current_witness, purpose_id,
            display_expires_at_ms, now_ms, retain_session=False):
        """Join originals without learning an origin, policy, key or token from a request."""
        original = receiving.original(retained_original)
        require(type(role) is dict and role.keys() == _ROLE_FIELDS
            and type(role["version"]) is int and role["version"] == 1 and role["state"] == "verified"
            and original_uuid(role["role_operation_id"]) and original_uuid(role["offer_id"]))
        receiving.hashes(role, {"signed_environment_receipt_sha256"})
        require(type(role_witness) is dict)
        validate_original(role_witness, role_witness.get("issued_at_ms"))
        validate_original(current_witness, now_ms)
        require(all(role[key] == role_witness[key] for key in _ROLE_SCOPE)
            and all(current_witness[key] == role_witness[key] for key in _SCOPE)
            and current_witness["operation_id"] != role_witness["operation_id"])
        require(safe_integer(role["expires_at_ms"])
            and now_ms < role["expires_at_ms"] <= role_witness["expires_at_ms"])
        require(original["core_purpose_id"] == purpose_id
            and original["original_display_expires_at_ms"] == display_expires_at_ms
            and original["original_wake_issued_at_ms"] <= now_ms < original["original_wake_expires_at_ms"]
            and original["target"] == {"host_bundle_id": "dev.djconnect.ios", "installation_id": role["host_installation_id"]}
            and all(original[key] == role[key] for key in ("platform", "apns_environment", "native_key_id_b64")))
        return cls(role["role_operation_id"], canonical(original), canonical(current_witness),
            min(role["expires_at_ms"], current_witness["expires_at_ms"], original["original_wake_expires_at_ms"]),
            retain_session)

    def challenge_request(self):
        return {"version": 1, "role_operation_id": self.role_operation_id,
            "native_original": json.loads(self._native_original), "current_witness": json.loads(self._witness),
            **({"retain_session": True} if self.retain_session else {})}

    def signing_transcript(self, challenge, *, now_ms):
        original = json.loads(self._native_original)
        require(type(challenge) is dict)
        short_challenge = dict(challenge)
        if self.retain_session:
            lease = short_challenge.pop("lease_expires_at_ms", None)
            require(safe_integer(lease) and now_ms < lease <= original["original_wake_expires_at_ms"])
        receiving.challenge(short_challenge, original)
        require(safe_integer(now_ms) and challenge["captured_at_ms"] <= now_ms + 1000
            and now_ms < challenge["expires_at_ms"] <= min(self._deadline_ms, challenge["captured_at_ms"] + 5000))
        return canonical(["DJC-HOST-WAKE-ORDINARY-TARGET-V1", "POST", TARGET_PATH + "confirm",
            challenge, original, json.loads(self._witness)])

    def register_command(self, uikit_token):
        original = json.loads(self._native_original)
        require(type(uikit_token) is bytes and 16 <= len(uikit_token) <= 2048
            and hashlib.sha256(uikit_token).hexdigest() == original["native_token_sha256"])
        return command.request("register", {"version": command.VERSION, "purpose_id": original["core_purpose_id"],
            **{name: original[name] for name in ("operation_id", "generation", "revision", "token_role", "target",
                "apns_environment")}, "apns_token": uikit_token.hex()})

    def registered_receipt(self, status, value, request_hash, sent, *, lease_expires_at_ms=None):
        """Accept only the correlated registered ACK. An uncertain reply stays unknown."""
        original = json.loads(self._native_original)
        require(type(status) is int and status == 200 and request_hash == command.request_hash("register", sent))
        reply = command.reply("register", status, value, sent, original, original["core_purpose_id"])
        require(reply["state"] == reply["operation_state"] == "registered"
            and reply["transport_expires_at_ms"] == lease_expires_at_ms
            and self.retain_session == (lease_expires_at_ms is not None) and reply["provider_status"] is None)
        return dict(reply)
