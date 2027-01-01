"""Authenticated, short-lived Relay selection for signed WidgetKit roles.

The app's build is a selector, never authority. The Relay returns a nonce-bound
projection of its retained Apple, pair, consent and protected-catalog state.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass

from .surface_push_contract import SurfacePushError, require
from .surface_push_wire import canonical

PATH = "/v1/push/native/installation/issuer/project-widget-role/status"
DOMAIN = "DJC-MAC-PROJECT-WIDGET-ROLE-STATUS-V1"
MOBILE_DOMAIN = "DJC-MOBILE-PROJECT-WIDGET-ROLE-STATUS-V1"
SUFFIX = "djc-project-widget-role/1"
ERROR = "native_project_widget_role_unavailable"
READ_REJECTED = "native_project_widget_role_read_rejected"
READ_DEFERRED = "native_project_widget_role_read_temporarily_unavailable"
COORDINATES = {
    "role": "widgetkit", "platform": "macos", "apns_environment": "sandbox",
    "app_attest_environment": "production",
}
_FIELDS = frozenset(COORDINATES) | {
    "contract_version", "project_release_build", "first_key_receipt_sha256",
    "release_descriptor_sha256", "expires_at_ms", "grant_expires_at_ms",
    "publication_operation_id", "nonce", "prior_grant_binding", "prior_source_binding",
}


def validate_locator(client_type, apns_environment, build, platform=None):
    require(type(build) is str and re.fullmatch(r"[1-9][0-9]{0,15}", build), ERROR, 400)
    if client_type == "macos":
        require(platform is None and apns_environment == "sandbox", ERROR, 400)
        return dict(COORDINATES)
    watch = client_type == "watchos" and platform == "watchos"
    require((watch or (client_type == "ios" and platform in ("ios", "ipados")))
            and apns_environment in ("sandbox", "production"), ERROR, 400)
    return {"role": "watch_smart_stack" if watch else "widgetkit", "platform": platform, "apns_environment": apns_environment,
            "app_attest_environment": "development" if apns_environment == "sandbox" else "production"}


def validate_publication(publication):
    try:
        value = uuid.UUID(publication)
        current = value.version in (4, 7) and str(value) == publication
    except (ValueError, TypeError, AttributeError):
        current = False
    require(current, ERROR, 400)


@dataclass(frozen=True)
class WidgetSelection:
    build: str
    descriptor_sha256: str
    grant_expires_at_ms: int
    expires_at_ms: int
    deadline: float
    wall: object
    monotonic: object
    prior_bindings: tuple[str, str] | None

    platform: str
    realm: str

    def current(self):
        require(int(self.wall() * 1000) < self.expires_at_ms
                and self.monotonic() < self.deadline, ERROR, 403)

    def wire(self, publication):
        coordinates = validate_locator("macos", self.realm, self.build) if self.platform == "macos" else (
            validate_locator("watchos" if self.platform == "watchos" else "ios", self.realm, self.build, self.platform))
        return {**coordinates, "project_release_build": self.build,
                "publication_operation_id": publication}

    def fields(self, *, rotation=False):
        result = {"project_release_platform": self.platform}
        if rotation:
            result["project_release_build"] = self.build
        return result

    def suffix(self, *, rotation=False):
        return [SUFFIX, *self.fields(rotation=rotation).values()]


async def read_selection(service, token, receipt, publication, build, sign, *, guard, deadline, linked=False,
                         platform="macos", realm="sandbox"):
    from .native_installation_runtime import InstallationHTTPS

    transport = service.transport
    require(type(transport) is InstallationHTTPS and transport.origin == "https://api.djconnect.dev"
            and type(token) is str and re.fullmatch(r"djci_[A-Za-z0-9_-]{43}", token),
            ERROR, 503)
    mobile = platform != "macos"
    coordinates = (validate_locator("watchos" if platform == "watchos" else "ios", realm, build, platform) if mobile else
                   validate_locator("macos", realm, build))
    validate_publication(publication)
    wall, monotonic = service.wall, service.monotonic
    start, start_mono = int(wall() * 1000), monotonic()
    nonce = secrets.token_urlsafe(32)
    extra = {"project_release_platform": platform, "apns_environment": realm} if mobile else {}
    content = canonical([MOBILE_DOMAIN if mobile else DOMAIN, "POST", PATH, receipt,
                         publication, build, nonce, *extra.values()]).encode()

    def guard_exact():
        guard()
        require(service.transport is transport and service.wall is wall and service.monotonic is monotonic
                and start <= int(wall() * 1000) and start_mono <= monotonic() < deadline,
                ERROR, 403)

    guard_exact()
    signature = await sign(content)
    guard_exact()
    require(type(signature) is str and re.fullmatch(r"[A-Za-z0-9_-]{86}", signature), ERROR, 503)
    request = {"contract_version": 1, "first_key_receipt": receipt, "publication_operation_id": publication,
               "project_release_build": build, "nonce": nonce, "core_signature_b64url": signature, **extra}

    async def read_once():
        guard_exact()
        return await transport._post(transport.origin, PATH, request,
            {"Authorization": "Bearer " + token}, guard=guard_exact, deadline=deadline)

    try:
        reply = await read_once()
    except SurfacePushError as error:
        # Only the pure selection before the original enrolment. Keep the
        # exact RAM witness, signed nonce and deadline. Never retry a write.
        if linked or error.code != READ_DEFERRED:
            raise
        reply = await read_once()
    guard_exact()
    if linked and reply.status == 403:
        raise SurfacePushError(READ_REJECTED, 502)
    body = reply.body
    now = int(wall() * 1000)
    require(reply.status == 200 and type(body) is dict and set(body) == _FIELDS
            and type(body["contract_version"]) is int and body["contract_version"] == 1
            and all(body[k] == v for k, v in coordinates.items())
            and body["project_release_build"] == build and body["publication_operation_id"] == publication
            and body["nonce"] == nonce
            and body["first_key_receipt_sha256"] == hashlib.sha256(canonical(receipt).encode()).hexdigest()
            and type(body["release_descriptor_sha256"]) is str
            and re.fullmatch(r"[0-9a-f]{64}", body["release_descriptor_sha256"])
            and type(body["expires_at_ms"]) is int and type(body["grant_expires_at_ms"]) is int
            and now < body["expires_at_ms"] <= now + 5_000
            and body["expires_at_ms"] <= body["grant_expires_at_ms"] <= min(
                receipt["apple_evidence_expires_at_ms"], receipt["apple_status_expires_at_ms"]),
            ERROR, 403)
    anchors = (body["prior_grant_binding"], body["prior_source_binding"])
    if linked:
        require(all(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) for value in anchors), ERROR, 403)
    else:
        require(anchors == (None, None), ERROR, 403)
    result = WidgetSelection(build, body["release_descriptor_sha256"], body["grant_expires_at_ms"],
        body["expires_at_ms"], min(deadline, monotonic() + (body["expires_at_ms"] - now) / 1000),
        wall, monotonic, anchors if linked else None, platform, realm)
    result.current()
    return result
