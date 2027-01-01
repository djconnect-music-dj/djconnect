"""Dedicated single-attempt issuer HTTPS; no installation bearer or bootstrap.

The original owner and lifecycle supply admission and immutable deadlines.
This transport neither enrolls nor discovers a key, origin or operator secret.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass, field
import json
import logging
import re
import time

from .host_wake_ordinary_wire import TARGET_PATH as ORDINARY_HOST_WAKE_TARGET_PATH
from .host_wake_ordinary_wire import WAKE_PATH as ORDINARY_HOST_WAKE_DISPATCH_PATH
from .host_wake_target_wire import CORRELATION_HEADER as HOST_WAKE_CORRELATION_HEADER
from .live_activity_target_wire import PLAYBACK_UPDATE_PATH, UPDATE_PATH
from .native_widget_project_role import (
    PATH as PROJECT_ROLE_STATUS,
    READ_DEFERRED as PROJECT_ROLE_READ_DEFERRED,
    READ_REJECTED as PROJECT_ROLE_READ_REJECTED,
)
from .surface_issuer_owner import DNS_HOST, IssuerOwnerCapture
from .surface_issuer_wire import PREFIX, signing_bytes
from .surface_push_contract import SurfacePushError, require
from .surface_push_wire import canonical


@dataclass(frozen=True, repr=False)
class IssuerHTTPReply:
    status: int
    body: dict = field(repr=False)
    target_request_sha256: str | None = None


class IssuerTransport(ABC):
    @abstractmethod
    async def post_once(self, capture, action, envelope, *, guard, deadline):
        """One exact-origin request; guard before/after every suspending step."""
        raise NotImplementedError


def strict_body(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'surface_issuer_response_invalid', 502)
            result[key] = value
        return result
    def constant(_):
        raise SurfacePushError('surface_issuer_response_invalid', 502)
    require(type(raw) is bytes and len(raw) <= 8192,
        'surface_issuer_response_invalid', 502)
    try:
        body = json.loads(raw.decode('utf-8', errors='strict'),
            object_pairs_hook=pairs, parse_constant=constant)
        require(type(body) is dict, 'surface_issuer_response_invalid', 502)
        canonical(body)
        return body
    except (ValueError, UnicodeError, RecursionError):
        raise SurfacePushError('surface_issuer_response_invalid', 502) from None


_LOGGER = logging.getLogger(__name__)

_FIRST_KEY_PREFIX = "/v1/push/native/key/"
_FIRST_KEY_REGISTER = _FIRST_KEY_PREFIX + "register"
_DEFAULT_REQUEST_LIMIT = 16_384
_FIRST_KEY_REGISTER_LIMIT = 32_768
_REGISTRATION_LANES = {
    _FIRST_KEY_REGISTER: "widget_first_key",
    "/v1/push/native/installation/transport/register": "paired_transport",
}
_WIDGET_ROLE_DIAGNOSTIC_LANES = {
    "/v1/push/native/installation/issuer/project-widget-role/status": "widget_role_selection",
    "/v1/push/native/installation/issuer/enrol": "widget_role_enrolment",
}
_REGISTRATION_DIAGNOSTIC_HEADER = "X-DJConnect-Registration-Diagnostic"
_REGISTRATION_DIAGNOSTICS = frozenset({
    "apple_attestation", "apple_certificate_status", "release_policy", "signed_release",
    "registration_store", "registration_outcome", "request_aborted", "relay_internal",
})
ACTIVITY_CHALLENGE_DEFERRED = "activity_update_challenge_temporarily_unavailable"
_ACTIVITY_CHALLENGE_BACKPRESSURE = frozenset({429, 502, 503, 504})
_ACTIVITY_CHALLENGE_PATHS = frozenset({UPDATE_PATH + "/challenge", PLAYBACK_UPDATE_PATH + "/challenge"})
_ACTIVITY_UPDATE_PATHS = _ACTIVITY_CHALLENGE_PATHS | {UPDATE_PATH, PLAYBACK_UPDATE_PATH}


class IssuerHTTPS(IssuerTransport):
    """A fresh no-cookie, no-proxy, no-auth session for each original attempt."""
    def __init__(self, *, monotonic=time.monotonic):
        self.monotonic = monotonic

    async def post_once(self, capture, action, envelope, *, guard, deadline):
        require(type(capture) is IssuerOwnerCapture,
            'surface_issuer_owner_capture_invalid', 503)
        capture.comparisons()
        path = PREFIX + action
        require(type(envelope) is dict and set(envelope) == {'payload', 'signature'},
            'surface_issuer_wire_invalid')
        signing_bytes(path, envelope['payload'])
        return await self._post(capture.origin, path, envelope, {},
            guard=guard, deadline=deadline)

    async def _post(self, origin, path, body, auth_headers, *, guard, deadline, receipt_guard=None):
        import aiohttp  # Supplied by HA; pure journal/owner users need no SDK.

        # The receipt guard may differ only after the POST has started.
        if receipt_guard is None:
            receipt_guard = guard
        encoded = canonical(body).encode('utf-8')
        limit = {_FIRST_KEY_REGISTER: _FIRST_KEY_REGISTER_LIMIT,
                 _FIRST_KEY_PREFIX + "retire": 4096,
                 "/v1/install/bootstrap-proof": 4096}.get(path, _DEFAULT_REQUEST_LIMIT)
        if path.startswith("/v1/internal/widget-core/"):
            limit = 4096
        require(len(encoded) <= limit, 'surface_issuer_request_too_large',
            413 if path.startswith(_FIRST_KEY_PREFIX) else 400)
        guard()
        remaining = min(10.0, deadline - self.monotonic())
        require(0 < remaining <= 10, 'surface_issuer_reply_expired')
        lane = _REGISTRATION_LANES.get(path) or _WIDGET_ROLE_DIAGNOSTIC_LANES.get(path)
        phase, status, response_format, relay_ray, relay_diagnostic = "connect", None, None, None, None
        registration_headers = {_REGISTRATION_DIAGNOSTIC_HEADER: "1"} if path in _REGISTRATION_LANES else {}
        try:
            async with asyncio.timeout(remaining):
                # A per-attempt session has no persistent connection to retry,
                # ambient bearer/default-auth, cookie jar or environment proxy.
                async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(),
                        trust_env=False, auth=None, raise_for_status=False,
                        auto_decompress=False, read_bufsize=8192,
                        timeout=aiohttp.ClientTimeout(total=remaining)) as session:
                    guard()
                    async with session.post(origin + path, data=encoded,
                            headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                                'Accept-Encoding': 'identity', **registration_headers, **auth_headers},
                            allow_redirects=False, proxy=None, auth=None) as response:
                        phase, status = "response_status", response.status
                        receipt_guard()
                        if path == PROJECT_ROLE_STATUS and type(status) is int and status in (502, 503, 504):
                            raise SurfacePushError(PROJECT_ROLE_READ_DEFERRED, status)
                        if (path in _ACTIVITY_CHALLENGE_PATHS and type(response.status) is int
                                and response.status in _ACTIVITY_CHALLENGE_BACKPRESSURE):
                            # This exact endpoint cannot submit an APNs effect. Don't
                            # read upstream prose or generalize to a dispatch route.
                            raise SurfacePushError(ACTIVITY_CHALLENGE_DEFERRED, response.status)
                        if lane:
                            rays = response.headers.getall("CF-Ray", [])
                            if len(rays) == 1 and re.fullmatch(r"[a-f0-9]{16,32}(?:-[A-Z]{3})?", rays[0]):
                                relay_ray = rays[0]
                        if lane and status not in (200, 202):
                            media = response.headers.getall('Content-Type', [])
                            response_format = ("json" if len(media) == 1
                                and media[0].partition(";")[0].strip().lower() == "application/json" else "other")
                            if type(status) is int and status >= 500 and response_format == "json":
                                diagnostics = response.headers.getall(_REGISTRATION_DIAGNOSTIC_HEADER, [])
                                if len(diagnostics) == 1 and diagnostics[0] in _REGISTRATION_DIAGNOSTICS:
                                    relay_diagnostic = diagnostics[0]
                        if path == PROJECT_ROLE_STATUS and status == 403:
                            raise SurfacePushError(PROJECT_ROLE_READ_REJECTED, 502)
                        require(type(response.status) is int and (response.status in (200, 202)
                                or response.status == 409 and path in _ACTIVITY_UPDATE_PATHS
                                or response.status == 502 and path == "/v1/push/surface/event"),
                            'surface_issuer_outcome_unknown', 502)
                        phase = "response_headers"
                        encodings = response.headers.getall('Content-Encoding', [])
                        media = response.headers.getall('Content-Type', [])
                        require((not encodings or (len(encodings) == 1
                                and encodings[0].strip().lower() == 'identity'))
                            and len(media) == 1 and re.fullmatch(
                                r'application/json(?:\s*;\s*charset=(?:utf-8|"utf-8"))?',
                                media[0].strip().lower()) is not None,
                            'surface_issuer_response_invalid', 502)
                        phase = "response_body"
                        raw = bytearray()
                        while True:
                            receipt_guard()
                            chunk = await response.content.read(min(2048, 8193 - len(raw)))
                            receipt_guard()
                            if not chunk:
                                break
                            raw.extend(chunk)
                            require(len(raw) <= 8192, 'surface_issuer_response_invalid', 502)
                        body = strict_body(bytes(raw))
                        if status == 502:
                            require(body.get("success") is False and body.get("operation_state") == "provider_rejected",
                                "surface_issuer_outcome_unknown", 502)
                        receipt_guard()
                        correlation = None
                        if (path == ORDINARY_HOST_WAKE_TARGET_PATH + "confirm"
                                or path == ORDINARY_HOST_WAKE_DISPATCH_PATH + "dispatch" and status == 200):
                            values = response.headers.getall(HOST_WAKE_CORRELATION_HEADER, [])
                            require(len(values) == 1 and re.fullmatch(r"[a-f0-9]{64}", values[0]),
                                'surface_issuer_response_invalid', 502)
                            correlation = values[0]
                        if lane:
                            _LOGGER.debug("Native push relay registration response lane=%s http_status=%s relay_ray=%s",
                                          lane, status, relay_ray)
                        return IssuerHTTPReply(response.status, body, correlation)
        except asyncio.CancelledError:
            raise
        except SurfacePushError:
            if lane:
                _LOGGER.warning("Native push relay registration failed lane=%s phase=%s http_status=%s "
                              "response_format=%s relay_ray=%s relay_diagnostic=%s",
                              lane, phase, status, response_format, relay_ray, relay_diagnostic)
            raise
        except Exception as error:
            if lane:
                failure = "unexpected"
                if isinstance(error, TimeoutError):
                    failure = "timeout"
                elif isinstance(error, getattr(aiohttp, "ClientSSLError", ())):
                    failure = "tls"
                elif isinstance(error, getattr(aiohttp, "ClientConnectionError", ())):
                    failure = "connection"
                _LOGGER.warning("Native push relay registration failed lane=%s phase=%s http_status=%s "
                              "failure=%s relay_ray=%s", lane, phase, status, failure, relay_ray)
            if (path == PROJECT_ROLE_STATUS and isinstance(error, (TimeoutError, ConnectionError))
                    and not isinstance(error, getattr(aiohttp, "ClientSSLError", ()))):
                guard()
                raise SurfacePushError(PROJECT_ROLE_READ_DEFERRED, 503) from None
            if path in _ACTIVITY_CHALLENGE_PATHS and (
                    isinstance(error, (TimeoutError, OSError))
                    or isinstance(error, getattr(aiohttp, "ClientConnectionError", ()))):
                guard()
                raise SurfacePushError(ACTIVITY_CHALLENGE_DEFERRED, 503) from None
            # Upstream content, signatures, nonces and URLs never escape as errors.
            raise SurfacePushError('surface_issuer_outcome_unknown', 502) from None


class FirstKeyHTTPS(IssuerHTTPS):
    """Send first-key requests using the credential captured by the pairing owner."""

    def __init__(self, origin, *, machine_headers=None, monotonic=time.monotonic):
        super().__init__(monotonic=monotonic)
        require(type(origin) is str and origin.startswith("https://")
            and DNS_HOST.fullmatch(origin.removeprefix("https://")) is not None,
            "surface_first_key_origin_invalid", 503)
        self._origin = origin
        self._machine_headers = machine_headers

    @property
    def origin(self):
        return self._origin

    def _headers(self):
        require(self._machine_headers is not None, "native_machine_authority_unavailable", 503)
        headers = self._machine_headers(self._origin)
        require(type(headers) is dict and set(headers) == {"CF-Access-Client-Id", "CF-Access-Client-Secret"}
                and all(type(value) is str and re.fullmatch(r"[!-~]{1,256}", value) for value in headers.values()),
                "native_machine_authority_unavailable", 503)
        return dict(headers)

    async def post_bootstrap_proof(self, body, *, guard, deadline):
        guard()
        return await self._post(self._origin, "/v1/install/bootstrap-proof", body, self._headers(),
                                guard=guard, deadline=deadline)

    async def post_install_token(self, body, *, guard, deadline):
        guard()
        return await self._post(self._origin, "/v1/install/token", body, self._headers(),
                                guard=guard, deadline=deadline)

    async def post_retirement(self, body, *, guard, deadline):
        guard()
        return await self._post(self._origin, _FIRST_KEY_PREFIX + "retire", body, self._headers(),
                                guard=guard, deadline=deadline)

    async def post_first_key(self, action, body, install_token, *, currentness, guard, deadline):
        require(type(action) is str and action in {"challenge", "register", "status/challenge", "status"},
            "surface_first_key_operation_invalid")
        require(type(install_token) is str and re.fullmatch(r"djci_[A-Za-z0-9_-]{1,256}", install_token),
            "surface_first_key_install_auth_required", 401)
        require(type(body) is dict, "surface_first_key_request_invalid")
        header = canonical(currentness)
        require(header.isascii() and len(header) <= 2048, "native_currentness_invalid")
        guard()
        headers = self._headers()
        headers["Authorization"] = "Bearer " + install_token
        headers["X-DJC-First-Key-Currentness"] = header
        return await self._post(self._origin, _FIRST_KEY_PREFIX + action, body,
                                headers, guard=guard, deadline=deadline)


class WidgetPublisherHTTPS(FirstKeyHTTPS):
    """Publish exact WidgetKit authority with separate Access credentials."""

    async def publish(self, action, body, *, guard, deadline):
        require(action in ("bind", "operation", "withdraw"), "native_publisher_action_invalid")
        guard()
        reply = await self._post(self.origin, "/v1/internal/widget-core/" + action, body,
                                 self._headers(), guard=guard, deadline=deadline)
        require(reply.status == 200 and canonical(reply.body) == '{"ok":true}',
                "native_publisher_ack_invalid", 502)
