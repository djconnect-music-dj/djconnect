"""One-shot private Watch transport; stock setup does not provision this bridge."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import re
from urllib.parse import urlsplit

import aiohttp

from .direct_rich_wire import canonical, digest, safe_integer
from .watch_moment_first_key import ROLE
from .watch_moment_owner import _now_ms
from .watch_moment_relay_runtime import AUDIENCE, SNAPSHOT_REQUEST_DOMAIN, BoundWatchRPC

MACHINE_PATH = "/v1/watch/moments/machine"
_ACTOR_DOMAIN = "DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1"
_ENROLLMENT = frozenset({"pre_key_scope", "native_challenge", "native_register", "native_status"})
_PUBLICATION = frozenset({"publication_challenge", "publication_dispatch"})
_LIMITS = {"owner_snapshot": 256, **dict.fromkeys(_ENROLLMENT, 16_384), **dict.fromkeys(_PUBLICATION, 4_096)}
_MAX_ENVELOPE = 36_864
_MAX_REPLY = 32_768
_PROOF = re.compile(r"v1\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]{86})")
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_ID = re.compile(r"[A-Za-z0-9._~-]{1,160}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CLAIMS = frozenset({"version", "installation", "credential_id", "machine_generation", "action",
                     "request_sha256", "issued_at_ms", "submit_before_ms"})


def _endpoint(value: str) -> str:
    """One exact reviewed project hostname; never a supplied origin/route."""
    try:
        split = urlsplit(value) if type(value) is str and len(value) <= 300 else None
        if (split is None or split.scheme != "https" or not _HOST.fullmatch(split.netloc)
                or len(split.netloc) > 253 or split.path != MACHINE_PATH
                or value != "https://" + split.netloc + MACHINE_PATH):
            raise ValueError
        return value
    except ValueError:
        raise ValueError("watch_project_bridge_invalid_endpoint") from None


def _b64(value: str) -> bytes:
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if base64.urlsafe_b64encode(raw).decode().rstrip("=") != value:
        raise ValueError
    return raw


def _pairs(items: list) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _no_constants(_value) -> None:
    raise ValueError


def _decode(raw: bytes):
    return json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_pairs, parse_constant=_no_constants)


def _with_wire(action, proof, wire, now):
    """Check exact canonical bytes and signed transcript shape, not signer authority."""
    try:
        if (type(action) is not str or action not in _LIMITS or type(proof) is not str
                or len(proof) > 4_096 or type(wire) is not str or len(wire) > _LIMITS[action]):
            return None
        wrapped = _PROOF.fullmatch(proof)
        raw = wire.encode("utf-8", errors="strict")
        if wrapped is None or not 0 < len(raw) <= _LIMITS[action] or len(_b64(wrapped[2])) != 64:
            return None
        original = _decode(raw)
        if canonical(original) != raw:
            return None
        if action == "native_challenge":
            if original is not None:
                return None
        elif action == "pre_key_scope":
            if type(original) is not str or not _NONCE.fullmatch(original) or len(_b64(original)) != 32:
                return None
        elif type(original) is not dict:
            return None
        claims_raw = _b64(wrapped[1])
        claims = _decode(claims_raw)
        if (type(claims) is not dict or set(claims) != _CLAIMS or canonical(claims) != claims_raw
                or type(claims["version"]) is not int or claims["version"] != 1
                or claims["action"] != action or not safe_integer(claims["machine_generation"], 1)
                or any(type(claims[key]) is not str or not _ID.fullmatch(claims[key])
                       for key in ("installation", "credential_id"))):
            return None
        issued, expires = claims["issued_at_ms"], claims["submit_before_ms"]
        if (not safe_integer(issued, 1) or not safe_integer(expires, now + 1)
                or not issued <= now < expires <= issued + 8_000):
            return None
        domain = SNAPSHOT_REQUEST_DOMAIN if action == "owner_snapshot" else _ACTOR_DOMAIN
        want = digest([domain, AUDIENCE, ROLE, action, original])
        if type(claims["request_sha256"]) is not str or not hmac.compare_digest(want, claims["request_sha256"]):
            return None
        envelope = canonical({"version": 1, "action": action, "proof": proof, "wire": wire})
        return (envelope, expires) if len(envelope) <= _MAX_ENVELOPE else None
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError, binascii.Error):
        return None


async def _reply(response):
    if response.status not in {200, 202}:
        return None
    media = response.headers.getall("Content-Type", [])
    if (len(media) != 1 or media[0].lower() not in {"application/json", "application/json; charset=utf-8"}
            or response.headers.getall("Content-Encoding", [])
            or response.content_length is not None and not 0 < response.content_length <= _MAX_REPLY):
        return None
    data = bytearray()
    async for chunk in response.content.iter_chunked(4_096):
        if len(data) + len(chunk) > _MAX_REPLY:
            return None
        data.extend(chunk)
    value = _decode(bytes(data))
    if type(value) is not dict:
        return None
    # Bound nesting, non-scalar keys, and integer precision before data crosses the boundary.
    canonical(value)
    return value


class HTTPSBoundWatchRPC(BoundWatchRPC):
    """Exact Core HTTPS methods for independently provisioned Watch custody.

    Remains abstract: product composition must provide capture / current /
    machine signing / owner ports. No host is chosen here, no static shared
    credential is sent by Core, and no existing app bearer can enable this
    transport. The project's bridge authenticates the machine transcript and
    uses its separately held Access identity to reach the Relay service.
    """

    def __init__(self, *, project_bridge_endpoint: str):
        self.__project_bridge_endpoint = _endpoint(project_bridge_endpoint)

    async def watch_owner_snapshot(self, proof, wire, guard):
        return await self._exchange("owner_snapshot", proof, wire, guard)

    async def watch_enrollment(self, proof, action, wire, guard):
        if type(action) is not str or action not in _ENROLLMENT:
            return None
        return await self._exchange(action, proof, wire, guard)

    async def watch_publication(self, proof, action, wire, guard):
        if type(action) is not str or action not in _PUBLICATION:
            return None
        return await self._exchange(action, proof, wire, guard)

    async def _exchange(self, action, proof, wire, guard):
        guard()
        framed = _with_wire(action, proof, wire, _now_ms())
        if framed is None:
            return None
        data, deadline = framed
        guard()
        remaining = (deadline - _now_ms()) / 1_000
        if remaining <= 0:
            return None
        timeout = aiohttp.ClientTimeout(total=remaining, connect=min(remaining, 3.0))
        # One request, isolated from Home Assistant's cookies, headers and proxies.
        try:
            async with asyncio.timeout(remaining):
                async with aiohttp.ClientSession(
                    cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
                    skip_auto_headers={"User-Agent", "Accept-Encoding"}, timeout=timeout,
                ) as client:
                    guard()
                    if _now_ms() >= deadline:
                        return None
                    async with client.post(
                        self.__project_bridge_endpoint, data=data,
                        headers={"Content-Type": "application/json", "Accept": "application/json"},
                        allow_redirects=False, ssl=True,
                    ) as response:
                        guard()
                        result = await _reply(response)
                        guard()
                        return result if _now_ms() < deadline else None
        except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError, RecursionError, OverflowError):
            return None
