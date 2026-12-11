"""Diagnostic signer for the candidate private Watch receipt transcript.

Not installed by default. A caller must retain the actual fresh write and
acknowledgement plus an independently authenticated read of the Relay receipt;
cached registration status or caller JSON is not a qualifying substitute.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
from dataclasses import dataclass

from custom_components.djconnect.surface_push_wire import canonical

_SAFELIMIT = (1 << 53) - 1
_TTL_MS = 30_000
_TOPIC = "dev.djconnect.ios.watch"
_FIELDS = frozenset({"operation", "registration", "installation", "owner_hash",
    "device", "credential", "topic", "token_sha256", "nonce_sha256", "issued_ms", "expires_ms"})
_ID = re.compile(r"[A-Za-z0-9._~-]{1,160}")
_HASH = re.compile(r"[0-9a-f]{64}")
_WATCH = re.compile(r"djconnect-watchos-[A-Za-z0-9]{12}")
_PROFILE = re.compile(r"[0-9a-f]{32}")
_UUID4 = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")


@dataclass(frozen=True, repr=False)
class ObservedWatchAck:
    """Only captured after success from exactly one fresh ordinary operation, no role."""

    operation: str
    registration: str
    token_sha256: str
    owner_hash: str
    credential: str
    started_ms: int
    ack_ms: int


def _match(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _time(value):
    return type(value) is int and 0 < value <= _SAFELIMIT


def _same(got, expected):
    return isinstance(got, tuple) and len(got) == 5 and isinstance(expected, tuple) and len(expected) == 5 and (
        got[:2] == expected[:2] and got[2] is expected[2] and got[3] == expected[3] and got[4] is expected[4]
    )


def corroborate_ack(receipt, *, ack, captured, now_ms):
    """Match immutable evidence only, not a permission grant or stored recipient."""
    try:
        if type(ack) is not ObservedWatchAck or type(receipt) is not dict or set(receipt) != _FIELDS:
            return None
        scope = captured[0]
        if (scope.apns_environment != "production"
                or not _match(_WATCH, scope.device) or not _match(_ID, scope.installation)
                or not _match(_ID, scope.registration) or scope.registration != ack.registration
                or not all(_match(_ID, value) for value in (ack.operation, ack.credential))
                or not all(_match(_HASH, value) for value in (
                    ack.token_sha256, ack.owner_hash, receipt["nonce_sha256"]))
                or receipt["nonce_sha256"] == "0" * 64
                or not all(_time(x) for x in (now_ms, ack.started_ms, ack.ack_ms, receipt["issued_ms"], receipt["expires_ms"]))
                or not (ack.started_ms <= receipt["issued_ms"] <= ack.ack_ms <= now_ms < receipt["expires_ms"])
                or receipt["expires_ms"] - receipt["issued_ms"] > _TTL_MS):
            return None
        if not all(type(receipt[k]) is str and hmac.compare_digest(receipt[k], value) for k, value in {
            "operation": ack.operation, "registration": ack.registration, "installation": scope.installation,
            "owner_hash": ack.owner_hash, "device": scope.device, "credential": ack.credential,
            "topic": _TOPIC, "token_sha256": ack.token_sha256,
        }.items()):
            return None
        return hashlib.sha256(canonical(["DJC-WATCH-PRIVATE-ORDINARY-ACK-RECEIPT-V1", receipt]).encode()).hexdigest()
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


async def prepare_owner_witness(pair, ack, *, scope_capture, ensure_durable_pair, read_protected_receipt, clock_ms):
    """Bound independent evidence, rechecking committed Core pairing around the private read.

    The caller owns protected signature custody and replay reservation; this
    function deliberately cannot sign, mint a role, or send an acknowledgement.
    """
    try:
        captured = scope_capture(pair)
        if captured is None or pair.current() is not True:
            return None
        await ensure_durable_pair(pair)
        if not _same(scope_capture(pair), captured):
            return None
        result = await read_protected_receipt(ack.operation)
        if type(result) is not tuple or len(result) != 2 or type(result[0]) is not dict:
            return None
        raw, expected_digest = result
        receipt = raw.copy()
        digest = corroborate_ack(receipt, ack=ack, captured=captured, now_ms=clock_ms())
        if digest is None or not _match(_HASH, expected_digest) or not hmac.compare_digest(digest, expected_digest):
            return None
        await ensure_durable_pair(pair)
        if not _same(scope_capture(pair), captured) or pair.current() is not True:
            return None
        checked = corroborate_ack(receipt, ack=ack, captured=captured, now_ms=clock_ms())
        return (captured[0],digest,receipt["nonce_sha256"],receipt["expires_ms"]) if checked == digest else None
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


@dataclass(frozen=True, repr=False)
class WatchWitnessIssuer:
    """Selected by custody, never constructed from the transport request."""

    kid: str
    receiver: str
    incarnation: str
    epoch: int
    receiver_key_sha256: str
    machine_generation: int
    expires_ms: int


async def issue_private_core_witness(pair, ack, operation, *, issuer, scope_capture, ensure_durable_pair,
        read_protected_receipt, issuer_is_current, reserve_once, sign, clock_ms):
    """Sign one staging statement only; a subsequent recipient grant is independent."""
    try:
        if (type(ack) is not ObservedWatchAck or type(issuer) is not WatchWitnessIssuer
                or not all(_match(_ID,x) for x in (operation,issuer.kid,issuer.receiver,issuer.incarnation))
                or operation==ack.operation or not _match(_HASH,issuer.receiver_key_sha256)
                or issuer.receiver_key_sha256=="0"*64 or not all(_time(x) for x in (
                    issuer.epoch,issuer.machine_generation,issuer.expires_ms))):
            return None
        captured=scope_capture(pair)
        if captured is None:
            return None
        scope=captured[0]
        if (not _match(_HASH,scope.pair_binding)
                or not _match(_PROFILE,scope.profile_binding)
                or not _match(_UUID4,scope.pair_generation)):
            return None

        def current():
            return (pair.current() is True and _same(scope_capture(pair),captured)
                    and issuer_is_current(issuer,scope) is True)

        if not current():
            return None
        proof=await prepare_owner_witness(pair,ack,scope_capture=scope_capture,
            ensure_durable_pair=ensure_durable_pair,read_protected_receipt=read_protected_receipt,clock_ms=clock_ms)
        if proof is None or proof[0]!=scope or not current():
            return None
        _,receipt_sha,nonce_sha,expiry=proof
        now=clock_ms()
        until=min(expiry,issuer.expires_ms,now+_TTL_MS)
        if not _time(now) or not now<until:
            return None
        body=canonical({"v":1,"operation":operation,"receipt":ack.operation,"receipt_sha256":receipt_sha,
            "nonce_sha256":nonce_sha,"scope":{"installation":scope.installation,"receiver":issuer.receiver,
                "incarnation":issuer.incarnation,"epoch":issuer.epoch,"key_fingerprint":issuer.receiver_key_sha256},
            "owner_hash":ack.owner_hash,"device":scope.device,"credential":ack.credential,
            "machine_generation":issuer.machine_generation,
            "core_pair":{"pair_binding":scope.pair_binding,"pair_generation":scope.pair_generation,
                         "profile_binding":scope.profile_binding},
            "issued_ms":now,"submit_before_ms":until})
        if await reserve_once(ack.operation,operation,until) is not True:
            return None
        after=clock_ms()
        if not current() or not now<=after<until:
            return None
        # The digest and P-256 signature are not returned via an app endpoint.
        frame=canonical(["DJC-WATCH-CORE-ORDINARY-ACK-WITNESS-V1",issuer.kid,body]).encode()
        raw=await sign(issuer,frame)
        await ensure_durable_pair(pair)
        after=clock_ms()
        if type(raw) is not bytes or len(raw)!=64 or not any(raw) or not current() or not now<=after<until:
            return None
        return {"kid":issuer.kid,"body":body,
                "signature":base64.urlsafe_b64encode(raw).decode().rstrip("=")}
    except (AttributeError,IndexError,OSError,RuntimeError,TypeError,ValueError):
        return None
