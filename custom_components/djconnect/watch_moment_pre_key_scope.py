"""Read-only, unmounted native Watch Moments pre-key comparison scope.

No backend signer or approval is created here. An independently provisioned
protected issuer supplies the pre-key statement before any Apple challenge
or key. Core checks that statement against separate local trusted admission
and the exact current paired Watch. The Watch's last confirmed consent
revision and operation are comparison-only, never authority or issuer input.
The app still verifies its own live Watch token, release and connection.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from dataclasses import dataclass
import hashlib
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN
from .direct_rich_pair import capture_watch_moment_pair
from .direct_rich_wire import RichError, canonical, digest, one_header, safe_integer
from .native_pair_enrollment import _durable_pair
from .native_pair_enrollment_http import _payload, _request_headers, _response
from .surface_push_contract import SurfacePushError, require
from .watch_moment_first_key import (
    BASE,
    ROLE,
    WatchMomentFirstKeyBridge,
    WatchMomentNativeAdmission,
    WatchMomentNativeAuthority,
    _LIFECYCLE_ID,
    _match,
    _nonce,
    _same_object,
)
from .watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentOwner, _now_ms, _scope

_PATH = BASE + "scope"
_UNAVAILABLE = "watch_moment_pre_key_scope_unavailable"
_AUDIENCE = "djconnect-watch-moment-protected-pre-key-scope"
_SIGNING_DOMAIN = "DJC-WATCH-MOMENTS-PREKEY-SCOPE-V1"
_MAX_SCOPE_MS = 30_000
_FINGERPRINT = re.compile(r"[a-f0-9]{64}")
_GENERATION = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
_SCOPE_REQUEST = {"scope", "nonce", "expected_consent_revision", "expected_consent_operation"}


@dataclass(frozen=True, repr=False)
class WatchMomentPreKeyPin:
    """Deployment-provided exact issuer pin; never read from a request or proof."""

    installation: str
    generation: str
    public_key_spki: bytes
    public_key_sha256: str
    expires_at_ms: int

    def public_key(self):
        try:
            if (type(self.installation) is not str or _GENERATION.fullmatch(self.generation) is None
                    or type(self.public_key_spki) is not bytes or len(self.public_key_spki) != 91
                    or _FINGERPRINT.fullmatch(self.public_key_sha256) is None
                    or hashlib.sha256(self.public_key_spki).hexdigest() != self.public_key_sha256
                    or not safe_integer(self.expires_at_ms, _now_ms() + 1)):
                return None
            key = serialization.load_der_public_key(self.public_key_spki)
            if (isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1)
                    and key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
                        == self.public_key_spki):
                return key
        except (ValueError, TypeError):
            return None
        return None


class WatchMomentPreKeySource(ABC):
    """Independently approved protected pre-key proof reader; no default implementation."""

    @abstractmethod
    def issuer_is_current(self, pin: WatchMomentPreKeyPin, admission: WatchMomentNativeAdmission) -> bool:
        """Check exact approved issuer, current stable owner and revocation without I/O."""

    @abstractmethod
    async def read_scope_seal(self, admission: WatchMomentNativeAdmission, nonce: str, guard) -> dict | None:
        """Independently revalidate the protected grant; caller fields are comparison only.

        Return a purpose-bound signed, nonce-matching pre-key statement. This
        read must not reserve an App Attest challenge, issue an Apple grant,
        enable consent, or create an ordinary APNs registration.
        """


def watch_pre_key_scope_transcript(payload):
    """Independent issuer domain, not Apple first-key or API machine intent."""
    return canonical([_SIGNING_DOMAIN, payload])


def watch_pre_key_scope_statement(admission, generation, nonce, issued_at, expires):
    """Deterministic exact wire of a separately admitted protected proof."""
    original = admission.challenge_fields()
    del original["audience"]
    binding = digest([
        "DJC-WATCH-MOMENTS-PREKEY-PAIR-BINDING-V1", list(admission.scope.preference_coordinate()),
        admission.scope.registration, admission.scope.apns_environment, admission.registration_token_sha256,
        admission.preference_revision, admission.preference_operation, admission.preference_body_sha256,
    ])
    return {
        **original, "scope": ROLE, "state": "pre_key_scope", "nonce": nonce, "expires_at_ms": expires,
        "audience": _AUDIENCE, "core_binding_sha256": binding, "issuer_generation": generation, "issued_at_ms": issued_at,
    }


def _verified_projection(seal, *, pin, public, admission, nonce, start, now):
    if (type(seal) is not dict or set(seal) != {"payload", "signature_b64url"}
            or type(seal["payload"]) is not dict or type(seal["signature_b64url"]) is not str
            or _SIGNATURE.fullmatch(seal["signature_b64url"]) is None):
        return None
    payload, signature = seal["payload"], seal["signature_b64url"]
    issued, expires = payload.get("issued_at_ms"), payload.get("expires_at_ms")
    if (not safe_integer(issued, max(1, start - 3000)) or not safe_integer(expires, now + 1)
            or not issued <= now < expires <= min(admission.expires_at_ms, pin.expires_at_ms)
            or not 0 < expires - issued <= _MAX_SCOPE_MS):
        return None
    expected = watch_pre_key_scope_statement(admission, pin.generation, nonce, issued, expires)
    if not _same_object(payload, expected):
        return None
    raw = base64.urlsafe_b64decode(signature + "==")
    if len(raw) != 64 or base64.urlsafe_b64encode(raw).decode().rstrip("=") != signature:
        return None
    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        public.verify(der, watch_pre_key_scope_transcript(expected), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        return None
    # The Watch receives only comparison metadata over its exact paired HTTPS
    # connection. Do not expose the issuer key, signature or local pair hashes.
    return {key: value for key, value in expected.items() if key not in {
        "audience", "core_binding_sha256", "issuer_generation", "issued_at_ms",
    }}


class WatchMomentPreKeyScopeView(HomeAssistantView):
    requires_auth = False  # Exact original Watch pair, not HA operator/phone bearer.
    url = _PATH
    name = "api:djconnect:watch-moment-pre-key-scope"

    def __init__(self, bridge, source, pin, public_key, *, select_pin=None):
        self.bridge = bridge
        self.source = source
        self.pin = pin
        self.public_key = public_key
        self.select_pin = select_pin

    async def post(self, request):
        pair = None
        try:
            _request_headers(request, self.url)
            device = one_header(request.headers, "X-DJConnect-Device-ID")
            pair = capture_watch_moment_pair(self.bridge.hass, request.headers, device_id=device)
            body = await _payload(request, limit=1024, fields=_SCOPE_REQUEST, version_key="version")
            revision, operation = body["expected_consent_revision"], body["expected_consent_operation"]
            require(body["scope"] == ROLE and _nonce(body["nonce"]) and safe_integer(revision, 1)
                    and _match(_LIFECYCLE_ID, operation), "invalid_request")
            start = _now_ms()
            if self.bridge.prepare:
                await self.bridge.prepare(pair)
            captured = _scope(pair)
            admission = self.bridge._admission(pair, captured)
            pin = self.select_pin(admission.scope) if self.select_pin and admission is not None else self.pin
            public = pin.public_key() if self.select_pin and pin else self.public_key
            require(type(pin) is WatchMomentPreKeyPin and public is not None
                    and type(admission) is WatchMomentNativeAdmission
                    and (admission.preference_revision, admission.preference_operation) == (revision, operation)
                    and type(captured) is tuple and captured[0].installation == pin.installation
                    and admission.receiver.key_fingerprint != pin.public_key_sha256, _UNAVAILABLE, 403)

            def guard():
                # This re-captures the independently owned consent, not the
                # Watch's comparison fields, and matches the entire snapshot.
                require(self.bridge._admission(pair, captured) == admission and _now_ms() < pin.expires_at_ms
                        and self.source.issuer_is_current(pin, admission) is True, _UNAVAILABLE, 403)

            async with asyncio.timeout(8):
                guard()
                await _durable_pair(pair)
                guard()
                seal = await self.source.read_scope_seal(admission, body["nonce"], guard)
                guard()
                await _durable_pair(pair)
                guard()
                projection = _verified_projection(seal, pin=pin, public=public, admission=admission,
                                                  nonce=body["nonce"], start=start, now=_now_ms())
                require(projection is not None, _UNAVAILABLE, 403)
                return _response(projection)
        except (SurfacePushError, RichError) as error:
            status = error.status
            code = ("unauthorized" if status == 401 else
                    "invalid_request" if status == 400 else
                    "payload_too_large" if status == 413 else _UNAVAILABLE)
            return _response({"error": code}, status if status in (400, 401, 403, 413) else 503)
        except (ValueError, RecursionError):
            return _response({"error": "invalid_request"}, 400)
        except Exception:
            return _response({"error": _UNAVAILABLE}, 503)
        finally:
            if pair is not None:
                pair.retire()


def watch_moment_pre_key_scope_views(hass, *, owner=None, authority=None, source=None, pin=None):
    """Independent optional factory; none of the stock registries mounts it."""
    if (type(owner) is not WatchMomentOwner or owner.hass is not hass
            or hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is not owner
            or not isinstance(authority, WatchMomentNativeAuthority) or not isinstance(source, WatchMomentPreKeySource)
            or type(pin) is not WatchMomentPreKeyPin):
        return ()
    public = pin.public_key()
    if public is None:
        return ()
    return (WatchMomentPreKeyScopeView(WatchMomentFirstKeyBridge(hass, owner, authority), source, pin, public),)
