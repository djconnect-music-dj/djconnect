"""Signed, installation-scoped return path for live app Moment proofs."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import re
import time

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN
from .direct_rich_http import HEADERS
from .direct_rich_wire import RichError, one_header
from .host_wake_proxy_wire import decode_json

CALLBACK_PATH = "/api/djconnect/v1/push/moments/proof"
CALLBACK_DOMAIN = b"DJC-APP-MOMENT-CALLBACK-V1\0"
_BODY_LIMIT = 4096


@dataclass(frozen=True)
class AppMomentProducerEnrollment:
    entry_id: str
    installation: str
    api_origin: str
    audience: str
    generation: int
    expires_at_ms: int
    credential_fingerprint: str = field(repr=False)
    callback_public_spki: bytes = field(repr=False)
    sign: object = field(repr=False)
    _callback_key: object = field(init=False, repr=False)
    _deadline: float = field(init=False, repr=False)

    def __post_init__(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = serialization.load_der_public_key(self.callback_public_spki)
        if (not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1)
                or not callable(self.sign) or type(self.generation) is not int or self.generation <= 0
                or type(self.expires_at_ms) is not int or not 0 < self.expires_at_ms < 2**53
                or not re.fullmatch(r"[a-f0-9]{64}", self.credential_fingerprint)):
            raise ValueError("Invalid Moment producer enrollment")
        remaining = max(0, self.expires_at_ms - time.time_ns() // 1_000_000)
        object.__setattr__(self, "_callback_key", key)
        object.__setattr__(self, "_deadline", time.monotonic() + remaining / 1000)

    def is_current(self):
        return time.time_ns() // 1_000_000 < self.expires_at_ms and time.monotonic() < self._deadline

    def admits_callback(self, raw, signature):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, utils

        try:
            decoded = base64.urlsafe_b64decode(signature + "==")
            if len(decoded) != 64:
                return False
            der = utils.encode_dss_signature(int.from_bytes(decoded[:32]), int.from_bytes(decoded[32:]))
            self._callback_key.verify(der, CALLBACK_DOMAIN + raw, ec.ECDSA(hashes.SHA256()))
            return True
        except (ValueError, InvalidSignature):
            return False


class AppMomentProducerAuthority:
    """Deployment-selected enrollments only. HTTP can neither issue nor replace them."""
    def __init__(self, enrollments):
        original = tuple(enrollments)
        self._by_entry = {(item.entry_id, item.installation, item.api_origin): item for item in original}
        self._by_install = {(item.installation, item.generation): item for item in original}
        if len(self._by_entry) != len(original) or len(self._by_install) != len(original):
            raise ValueError("Ambiguous Moment producer enrollment")

    def current_enrollment(self, entry_id, installation, api_origin, credential_fingerprint):
        item = self._by_entry.get((entry_id, installation, api_origin))
        return item if item is not None and item.is_current() and item.credential_fingerprint == credential_fingerprint else None

    async def sign_callback(self, relay, raw, signature):
        if not isinstance(signature, str) or not re.fullmatch(r"[A-Za-z0-9_-]{86}", signature):
            raise PermissionError("Moment callback unavailable")
        payload = decode_json(raw)
        if (type(payload) is not dict or set(payload) != {"event", "challenge", "action", "deadline_ms", "generation"}
                or payload["action"] != "send" or type(payload["generation"]) is not int
                or type(payload["deadline_ms"]) is not int or type(payload["event"]) is not dict
                or not isinstance(payload["event"].get("ha_install_id"), str)):
            raise PermissionError("Moment callback unavailable")
        item = self._by_install.get((payload["event"]["ha_install_id"], payload["generation"]))
        if (item is None or not item.is_current() or payload["deadline_ms"] > item.expires_at_ms
                or not item.admits_callback(raw, signature)):
            raise PermissionError("Moment callback unavailable")
        return await relay.sign_original(
            self, item, payload["event"], payload["challenge"], payload["action"], payload["deadline_ms"],
        )


class AppMomentProofView(HomeAssistantView):
    url = CALLBACK_PATH
    name = "api:djconnect:app_moment_proof"
    requires_auth = False  # The exact request bytes require the enrolled callback signature.

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request):
        domain = self.hass.data.get(DOMAIN, {})
        relay, authority = domain.get("app_moment_relay"), domain.get("app_moment_producer_authority")
        if relay is None or type(authority) is not AppMomentProducerAuthority:
            return web.json_response({"error": "moment_unavailable"}, status=404, headers=HEADERS)
        try:
            if (request.raw_path != self.url or any(key in request.headers for key in ("Cookie", "Origin", "Content-Encoding"))
                    or one_header(request.headers, "Content-Type").lower() != "application/json"
                    or (request.content_length is not None and request.content_length > _BODY_LIMIT)):
                raise PermissionError("Moment callback unavailable")
            signature = one_header(request.headers, "X-DJConnect-Moment-Callback")
            raw = bytearray()
            async with asyncio.timeout(5):
                async for chunk in request.content.iter_chunked(1024):
                    raw.extend(chunk)
                    if len(raw) > _BODY_LIMIT:
                        raise PermissionError("Moment callback unavailable")
                proof = await authority.sign_callback(relay, bytes(raw), signature)
            if domain.get("app_moment_producer_authority") is not authority or domain.get("app_moment_relay") is not relay:
                raise PermissionError("Moment callback unavailable")
            return web.json_response({"signature": base64.urlsafe_b64encode(proof).decode().rstrip("=")}, headers=HEADERS)
        except (RichError, PermissionError, TimeoutError, ValueError):
            return web.json_response({"error": "moment_unavailable"}, status=403, headers=HEADERS)
