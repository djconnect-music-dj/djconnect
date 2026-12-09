"""Dormant paired Watch-to-Core forwarding of the private first-key protocol.

This factory is deliberately not in the stock HTTP registry. Only an explicitly
qualified owner may provide the native authority. The opaque Apple proof is
transient and travels once through the private port, not through legacy,
Widget, phone or generic APNs registration code. Nothing creates credentials
or an API origin from request headers/body, config, or environment flags.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
import binascii
from dataclasses import dataclass
import hashlib
import re

from homeassistant.components.http import HomeAssistantView

from .const import API_BASE, DOMAIN
from .direct_rich_pair import capture_watch_moment_pair
from .direct_rich_wire import RichError, digest, one_header, safe_integer
from .native_pair_enrollment import _durable_pair
from .native_pair_enrollment_http import _payload, _request_headers, _response
from .surface_push_contract import SurfacePushError, require
from .watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentOwner, WatchMomentScope, _now_ms, _scope, _valid_receiver
from .watch_preference_client import EnrolledWatchReceiver

ROLE = "watch_moment_alert"
AUDIENCE = "djconnect-watch-moment-alert-first-key"
PRIVATE_PROOF_PATH = "/internal/push/watch/moments/first-key"
BASE = API_BASE + "/push/native/watch-moments/"
_UNAVAILABLE = "watch_moment_first_key_unavailable"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_LIFECYCLE_ID = re.compile(r"[A-Za-z0-9._~-]{1,160}")
_HASH = re.compile(r"[a-f0-9]{64}")
_BUILD = re.compile(r"[1-9][0-9]{0,19}")
_WEB_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_REGISTRATION = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CHALLENGE_REQUEST = {"scope", "consent_generation", "registration_id", "apns_token_sha256",
                      "apns_environment", "protected_release_receipt_sha256"}
_REGISTER_REQUEST = {"scope", "operation_id", "consent_generation", "apple_proof"}
_STATUS_REQUEST = {"scope", "operation_id", "consent_generation", "first_key_transcript_sha256", "apple_key_sha256"}
_PROOF_FIELDS = {"version", "operation_id", "key_id_b64", "attestation_b64"}
_REQUESTS = {"challenge": (_CHALLENGE_REQUEST, 1024), "register": (_REGISTER_REQUEST, 12_768),
             "status": (_STATUS_REQUEST, 1024)}
_MAX_CHALLENGE_MS = 120_000
_MAX_RECEIPT_MS = 86_400_000


def first_key_intent_sha256(action, value):
    """The protected Core-to-owner envelope, separate from the Apple transcript."""
    if action not in _REQUESTS or (action == "challenge") != (value is None):
        raise ValueError("invalid Watch first-key intent")
    return digest(["DJC-WATCH-MOMENTS-CORE-PORT-V1", "POST", PRIVATE_PROOF_PATH, ROLE, action, value])


def _match(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _base64(value, minimum, maximum):
    if type(value) is not str or len(value) > ((maximum + 2) // 3) * 4 or not value.isascii():
        return False
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return False
    return minimum <= len(raw) <= maximum and base64.b64encode(raw).decode() == value


def _nonce(value):
    if not _match(_WEB_NONCE, value):
        return False
    raw = base64.urlsafe_b64decode(value + "=")
    return len(raw) == 32 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == value


def _same_object(left, right):
    """Closed exact fields; a JSON bool must never alias a numeric version."""
    return type(left) is dict and left.keys() == right.keys() and all(
        type(left[key]) is type(want) and left[key] == want for key, want in right.items()
    )


@dataclass(frozen=True, repr=False)
class WatchMomentNativeAdmission:
    """Protected current Watch coordinates before any Apple App Attest proof.

    The dependency must supply stable-owner verified signed ON and protected
    release/ordinary Watch registration evidence. Neither the app request nor
    a generic Watch push_registered flag may create one of these observations.
    """

    scope: WatchMomentScope
    receiver: EnrolledWatchReceiver
    owner_hash: str
    registration_token_sha256: str
    protected_release_sha256: str
    watch_build: str
    app_attest_environment: str
    preference_revision: int
    preference_operation: str
    preference_body_sha256: str
    expires_at_ms: int

    @property
    def consent_generation(self):
        return digest([self.preference_revision, self.preference_operation, self.preference_body_sha256])

    def valid_for(self, scope, now_ms):
        return (
            self.scope == scope and _match(_REGISTRATION, scope.registration)
            and _valid_receiver(self.receiver, scope.installation)
            and all(_match(_HASH, value) for value in (self.owner_hash, self.registration_token_sha256,
                                                       self.protected_release_sha256, self.preference_body_sha256))
            and _match(_BUILD, self.watch_build)
            and (scope.apns_environment, self.app_attest_environment)
                in (("sandbox", "development"), ("production", "production"))
            and safe_integer(self.preference_revision, 1)
            and _match(_LIFECYCLE_ID, self.preference_operation)
            and safe_integer(self.expires_at_ms, now_ms + 1)
        )

    def challenge_fields(self):
        scope, receiver = self.scope, self.receiver
        return {
            "version": 1, "audience": AUDIENCE,
            "installation": scope.installation, "receiver": receiver.receiver, "incarnation": receiver.incarnation,
            "epoch": receiver.epoch, "key_fingerprint": receiver.key_fingerprint,
            "ha_user_hash": self.owner_hash, "device_id": scope.device, "registration_id": scope.registration,
            "apns_token_sha256": self.registration_token_sha256, "apns_environment": scope.apns_environment,
            "protected_release_receipt_sha256": self.protected_release_sha256,
            "consent_generation": self.consent_generation, "watch_build": self.watch_build,
            "app_attest_environment": self.app_attest_environment,
        }

    def client_challenge_fields(self):
        return {"scope": ROLE, "consent_generation": self.consent_generation,
                "registration_id": self.scope.registration, "apns_token_sha256": self.registration_token_sha256,
                "apns_environment": self.scope.apns_environment, "protected_release_receipt_sha256": self.protected_release_sha256}


class WatchMomentNativeAuthority(ABC):
    """Dependency for an independently authenticated, closed private owner.

    No Watch bearer, raw token, session owner object, or caller-selected API
    destination crosses the seam. The implementation must resolve this exact
    current stable owner and be backed by the API's durable first-key ledger.
    It must not retry register. Only status may recover a lost response.
    """

    @abstractmethod
    def current_admission(self, scope: WatchMomentScope) -> WatchMomentNativeAdmission | None:
        """Return verified local admission evidence; no I/O or client flags."""

    @abstractmethod
    async def challenge(self, admission: WatchMomentNativeAdmission, guard) -> dict | None:
        """Read/reserve the server-owned canonical original without client input."""

    @abstractmethod
    async def register(self, admission: WatchMomentNativeAdmission, proof, guard) -> dict | None:
        """Forward the four opaque raw-proof fields once to the stable owner."""

    @abstractmethod
    async def status(self, admission: WatchMomentNativeAdmission, query, guard) -> dict | None:
        """Read back only the exact six status fields from the stable owner."""


class WatchMomentFirstKeyBridge:
    """Bind the unmounted views to current PairJournal, consent and trusted API."""

    def __init__(self, hass, owner, authority, *, prepare=None):
        self.hass = hass
        self.owner = owner
        self.authority = authority
        self.prepare = prepare

    def _admission(self, pair, captured):
        if (captured is None or not pair.current()
                or self.hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is not self.owner):
            return None
        current = self.authority.current_admission(captured[0])
        if (type(current) is not WatchMomentNativeAdmission or not current.valid_for(captured[0], _now_ms())
                or not self.owner.permits_native_admission(
                    pair, captured, receiver=current.receiver, revision=current.preference_revision,
                    operation=current.preference_operation, preference_sha256=current.preference_body_sha256,
                )):
            return None
        return current

    async def run(self, action, pair, request):
        if self.prepare:
            await self.prepare(pair)
        captured = _scope(pair)
        admission = self._admission(pair, captured)
        require(admission is not None, _UNAVAILABLE, 403)

        def guard():
            require(self._admission(pair, captured) == admission, _UNAVAILABLE, 403)

        async def verify():
            guard()
            await _durable_pair(pair)
            guard()

        if action == "challenge":
            require(_same_object(request, admission.client_challenge_fields()), _UNAVAILABLE, 403)
        else:
            require(request["scope"] == ROLE and _match(_ID, request["operation_id"])
                    and _match(_HASH, request["consent_generation"]), "invalid_request")
            require(request["consent_generation"] == admission.consent_generation, _UNAVAILABLE, 403)
        expected_key, expected_transcript = None, None
        if action == "register":
            proof = request["apple_proof"]
            require(type(proof) is dict and proof.keys() == _PROOF_FIELDS
                    and type(proof["version"]) is int and proof["version"] == 1
                    and proof["operation_id"] == request["operation_id"]
                    and _base64(proof["key_id_b64"], 32, 32)
                    and _base64(proof["attestation_b64"], 1, 9216), "invalid_request")
            expected_key = hashlib.sha256(proof["key_id_b64"].encode()).hexdigest()
        elif action == "status":
            expected_key, expected_transcript = request["apple_key_sha256"], request["first_key_transcript_sha256"]
            require(_match(_HASH, expected_key) and _match(_HASH, expected_transcript), "invalid_request")
        # No retry around an ambiguous register. The API owns the durable
        # operation; it validates the pending canonical original before using raw proof.
        async with asyncio.timeout(8):
            await verify()
            if action == "challenge":
                reply = await self.authority.challenge(admission, guard)
            elif action == "register":
                reply = await self.authority.register(admission, proof.copy(), guard)
            else:
                reply = await self.authority.status(admission, {"version": 1, **request}, guard)
            await verify()
            return self._reply(action, admission, reply, request, expected_key, expected_transcript)

    @staticmethod
    def _reply(action, admission, reply, request, expected_key, expected_transcript):
        require(type(reply) is dict, _UNAVAILABLE, 403)
        now = _now_ms()
        if action == "challenge":
            fields = admission.challenge_fields()
            expires = reply.get("expires_at_ms")
            operation, nonce = reply.get("operation_id"), reply.get("challenge_nonce")
            require(_match(_ID, operation) and _nonce(nonce) and safe_integer(expires, now + 1)
                    and expires <= now + _MAX_CHALLENGE_MS, _UNAVAILABLE, 403)
            expected = {**fields, "operation_id": operation, "challenge_nonce": nonce, "expires_at_ms": expires}
        else:
            transcript, expires = reply.get("first_key_transcript_sha256"), reply.get("expires_at_ms")
            require(_match(_HASH, transcript) and safe_integer(expires, now + 1) and expires <= now + _MAX_RECEIPT_MS
                    and (expected_transcript is None or transcript == expected_transcript), _UNAVAILABLE, 403)
            expected = {"version": 1, "scope": ROLE, "state": "retained", "operation_id": request["operation_id"],
                        "consent_generation": admission.consent_generation, "first_key_transcript_sha256": transcript,
                        "apple_key_sha256": expected_key, "expires_at_ms": expires}
        require(_same_object(reply, expected), _UNAVAILABLE, 403)
        return expected


class WatchMomentFirstKeyView(HomeAssistantView):
    requires_auth = False  # Exact original Watch paired bearer; never HA user or bridged phone auth.

    def __init__(self, bridge, action):
        self.bridge = bridge
        self.action = action
        self.url = BASE + action
        self.name = "api:djconnect:watch-moment-first-key:" + action

    async def post(self, request):
        pair = None
        try:
            _request_headers(request, self.url)
            device = one_header(request.headers, "X-DJConnect-Device-ID")
            pair = capture_watch_moment_pair(self.bridge.hass, request.headers, device_id=device)
            fields, limit = _REQUESTS[self.action]
            payload = await _payload(request, limit=limit, fields=fields, version_key="version")
            return _response(await self.bridge.run(self.action, pair, payload))
        except (SurfacePushError, RichError) as error:
            status = error.status
            code = ("unauthorized" if status == 401 else
                    "invalid_request" if status == 400 else
                    "payload_too_large" if status == 413 else _UNAVAILABLE)
            return _response({"error": code}, status if status in (400, 401, 403, 413) else 503)
        except (ValueError, RecursionError, UnicodeError):
            return _response({"error": "invalid_request"}, 400)
        except Exception:
            return _response({"error": _UNAVAILABLE}, 503)
        finally:
            if pair is not None:
                pair.retire()


def watch_moment_first_key_views(hass, *, owner=None, authority=None):
    """Build the views only for a separately admitted private composition."""
    if (type(owner) is not WatchMomentOwner or owner.hass is not hass
            or hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is not owner
            or not isinstance(authority, WatchMomentNativeAuthority)):
        return ()
    bridge = WatchMomentFirstKeyBridge(hass, owner, authority)
    return tuple(WatchMomentFirstKeyView(bridge, action) for action in _REQUESTS)
