"""Authenticated entry points for a selected native enrollment service."""

import asyncio
import json

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import API_BASE, DOMAIN
from .direct_rich_wire import RichError, canonical, one_header
from .installation_management import ManagementError, _auth as _owner_session
from .native_pair_enrollment import KEY, NativePairEnrollment
from .native_pair_recovery_data import RecoveryUnavailable
from .native_pair_recovery_handoff import commit_recovery, confirm_recovery, owner_pair, prepare_recovery, stage_credential
from .native_pair_recovery_status import committed_widget_recovery
from .surface_push_contract import SurfacePushError, require
from .surface_registration import RegistrationReadError

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff"}


def _response(payload, status=200):
    return web.Response(body=canonical(payload), status=status,
                        content_type="application/json", headers=_HEADERS)


def _unique_object(items):
    result = {}
    for key, value in items:
        require(key not in result, "invalid_request")
        result[key] = value
    return result


def _selected_service(hass):
    service = hass.data.get(DOMAIN, {}).get(KEY)
    require(type(service) is NativePairEnrollment, "native_pair_enrollment_unavailable", 503)
    return service


def _request_headers(request, path, *, owner_browser=False):
    require(request.raw_path == path and "Content-Encoding" not in request.headers, "invalid_request")
    if owner_browser:
        if "Origin" in request.headers:
            require(one_header(request.headers, "Origin") == f"{request.scheme}://{request.host}",
                    "invalid_request")
    else:
        require(not any(name in request.headers for name in ("Origin", "Cookie")), "invalid_request")


async def _payload(request, *, limit, fields, optional_fields=frozenset()):
    require(one_header(request.headers, "Content-Type").lower() == "application/json", "invalid_request")
    require(request.content_length is None or request.content_length <= limit, "payload_too_large", 413)
    raw = bytearray()
    async with asyncio.timeout(10):
        async for chunk in request.content.iter_chunked(2048):
            raw.extend(chunk)
            require(len(raw) <= limit, "payload_too_large", 413)
    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    required_fields = fields | {"contract_version"}
    require(type(payload) is dict and required_fields <= payload.keys() <= required_fields | optional_fields
            and type(payload["contract_version"]) is int
            and payload["contract_version"] == 1, "invalid_request")
    del payload["contract_version"]
    return payload


def _failed(error):
    if isinstance(error, (SurfacePushError, RichError)):
        return _response({"error": error.code}, error.status)
    if isinstance(error, (ValueError, RecursionError)):
        return _response({"error": "invalid_request"}, 400)
    # Never expose upstream input, credentials, or proofs.
    return _response({"error": "native_pair_enrollment_unavailable"}, 503)


class NativePairEnrollmentView(HomeAssistantView):
    requires_auth = False  # The service authenticates the exact ordinary pair.

    def __init__(self, hass, operation):
        self.hass = hass
        self.operation = operation
        self.url = API_BASE + "/push/native/pair-witness/" + operation
        self.name = "api:djconnect:native-pair-witness:" + operation

    async def post(self, request):
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            fields = {"device_id", "client_type"}
            if self.operation in ("register", "status"):
                fields.add("operation_id")
            if self.operation == "register":
                fields.add("apple_proof")
            optional_fields = {"bootstrap_proof"} if self.operation == "bootstrap" else frozenset()
            payload = await _payload(request, limit=32_768 if self.operation == "register" else 1024,
                                     fields=fields, optional_fields=optional_fields)
            if "bootstrap_proof" in payload:
                require(type(payload["bootstrap_proof"]) is str, "invalid_request")
            result = await getattr(service, self.operation)(request.headers, **payload)
            return _response(result)
        except Exception as error:
            return _failed(error)


class NativeWidgetConsentView(HomeAssistantView):
    requires_auth = False  # The service authenticates the exact ordinary pair.
    url = API_BASE + "/push/native/consent/widgetkit"
    name = "api:djconnect:native-consent:widgetkit"

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            require(not request.can_read_body, "invalid_request")
            return _response(await service.consent(request.headers))
        except Exception as error:
            return _failed(error)

    async def post(self, request):
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            payload = await _payload(request, limit=1024, fields={"enabled", "operation_id", "expected_revision"})
            require(type(payload["operation_id"]) is str, "invalid_request")
            return _response(await service.consent(request.headers, **payload))
        except Exception as error:
            return _failed(error)


class NativeWidgetReauthorizationView(HomeAssistantView):
    requires_auth = False  # Exact ordinary pair and current SQLite consent.

    def __init__(self, hass, operation):
        self.hass, self.action = hass, operation
        self.url = API_BASE + "/native/widget/reauthorize/" + operation
        self.name = "api:djconnect:native-widget-reauthorize:" + operation

    async def post(self, request):
        try:
            from .native_widget_reauthorization import NativeWidgetReauthorization
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            fields = {"device_id", "client_type", "operation_id"}
            if self.action == "challenge":
                fields.add("first_key_receipt")
            if self.action == "register":
                fields.add("apple_proof")
            payload = await _payload(request, limit={"register": 32768, "challenge": 8192, "status": 1024}[self.action], fields=fields)
            controller = getattr(service, "_widget_reauthorization", None)
            if controller is None:
                controller = NativeWidgetReauthorization(service)
                service._widget_reauthorization = controller
            require(type(controller) is NativeWidgetReauthorization, "native_widget_reauthorization_unavailable", 503)
            return _response(await getattr(controller, self.action)(payload, request.headers))
        except Exception as error:
            return _failed(error)


class NativeWidgetPairRecoveryStatusView(HomeAssistantView):
    requires_auth = False  # Exact current device bearer and durable replacement ACK.
    url = API_BASE + "/push/native/pair-recovery/widgetkit/status"
    name = "api:djconnect:native-pair-recovery:widgetkit:status"

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request):
        try:
            _request_headers(request, self.url)
            require(request.scheme == "https", "invalid_request")
            payload = await _payload(request, limit=1024,
                                     fields={"operation_id", "original_generation", "binding_digest"})
            return _response(await committed_widget_recovery(self.hass, request.headers, **payload))
        except RecoveryUnavailable:
            return _response({"error": "native_pair_recovery_unavailable"}, 503)
        except Exception as error:
            return _failed(error)



def widget_pair_recovery_owner(hass, request):
    """Capture the exact authenticated Home Assistant owner session."""
    require(request is not None and request.scheme == "https",
            "native_pair_recovery_owner_required", 403)
    manager, refresh, user, token = _owner_session(hass, request)

    def owner_current():
        return (hass.auth is manager and manager.async_validate_access_token(token) is refresh
                and refresh.user is user and user.is_owner and user.is_active
                and user.is_admin and not user.system_generated)

    require(owner_current(), "native_pair_recovery_owner_required", 403)
    return owner_current


class NativeWidgetPairRecoveryOwnerView(HomeAssistantView):
    requires_auth = True
    url = API_BASE + "/push/native/pair-recovery/widgetkit/prepare"
    name = "api:djconnect:native-pair-recovery:widgetkit:prepare"

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request):
        try:
            _request_headers(request, self.url, owner_browser=True)
            owner_current = widget_pair_recovery_owner(self.hass, request)
            payload = await _payload(request, limit=1024, fields={"entry_id"})
            return _response(await prepare_recovery(owner_pair(self.hass, payload["entry_id"]), owner_current))
        except ManagementError as error:
            return _response({"error": error.code}, error.status)
        except Exception as error:
            return _recovery_failed(error)


def _recovery_failed(error):
    if isinstance(error, RegistrationReadError):
        return _response({"error": "native_pair_recovery_unavailable"}, error.status)
    if isinstance(error, RecoveryUnavailable):
        return _response({"error": "native_pair_recovery_unavailable"}, 503)
    return _failed(error)


class NativeWidgetPairRecoveryAppView(HomeAssistantView):
    requires_auth = False  # The original and staged app bearers have separately bounded roles.

    def __init__(self, hass, action):
        self.hass = hass
        self.action = action
        self.url = API_BASE + "/push/native/pair-recovery/widgetkit/" + action
        self.name = "api:djconnect:native-pair-recovery:widgetkit:" + action

    async def post(self, request):
        try:
            _request_headers(request, self.url)
            require(request.scheme == "https", "invalid_request")
            fields = {"operation_id", "original_generation", "binding_digest"}
            fields |= {"challenge"} if self.action == "confirm" else {"replacement_generation", "credential_sha256"}
            payload = await _payload(request, limit=1024, fields=fields)
            if self.action == "commit":
                return _response(await commit_recovery(self.hass, request.headers, **payload))
            pair, state = await confirm_recovery(self.hass, request.headers, **payload)
            return _response(await stage_credential(pair, state))
        except Exception as error:
            return _recovery_failed(error)

def native_pair_enrollment_views(hass):
    return [
        *(NativeWidgetReauthorizationView(hass, operation) for operation in ("challenge", "register", "status")),
        *(NativePairEnrollmentView(hass, operation) for operation in ("bootstrap", "challenge", "register", "status")),
        NativeWidgetConsentView(hass),
        NativeWidgetPairRecoveryStatusView(hass),
        NativeWidgetPairRecoveryOwnerView(hass),
        *(NativeWidgetPairRecoveryAppView(hass, action) for action in ("confirm", "commit")),
    ]
