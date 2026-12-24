"""Authenticated entry points for a selected native enrollment service."""

import asyncio
import json
import logging
import re

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import API_BASE, DOMAIN
from .direct_rich_wire import RichError, canonical, one_header
from .native_pair_enrollment import KEY, NativePairEnrollment
from .native_widget_consent_epoch import WidgetEpochRetired, contract_version
from .surface_push_contract import SurfacePushError, require

_LOGGER = logging.getLogger(__name__)

_BOOTSTRAP_FAILURE_CODES = frozenset({
    "native_pair_changed", "native_widget_consent_required", "native_install_proof_required",
    "native_install_credential_unavailable", "native_install_bootstrap_rejected",
    "native_install_bootstrap_expired", "native_publisher_unavailable",
    "native_installation_unavailable", "native_widget_consent_changed", "rich_not_allowed",
    "native_installation_pending", "rich_unavailable", "surface_issuer_outcome_unknown",
})


_ACTIVITY_READINESS_FAILURE_CODES = frozenset({
    "native_live_activity_platform_unsupported", "native_live_activity_consent_required",
    "native_live_activity_target_unavailable", "native_live_activity_readiness_unavailable",
    "native_pair_changed", "native_transport_unavailable", "invalid_request",
    "rich_not_allowed", "rich_unavailable", "rich_frame_unavailable",
})


def _readiness_failure_code(error, allowed):
    if isinstance(error, (SurfacePushError, RichError)) and error.code in allowed:
        return error.code
    return "other"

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


def _request_headers(request, path):
    require(request.raw_path == path
            and not any(name in request.headers for name in ("Origin", "Cookie", "Content-Encoding")),
            "invalid_request")


async def _payload(request, *, limit, fields, optional_fields=frozenset(), version=1, version_key="contract_version"):
    require(one_header(request.headers, "Content-Type").lower() == "application/json", "invalid_request")
    require(request.content_length is None or request.content_length <= limit, "payload_too_large", 413)
    raw = bytearray()
    async with asyncio.timeout(10):
        async for chunk in request.content.iter_chunked(2048):
            raw.extend(chunk)
            require(len(raw) <= limit, "payload_too_large", 413)
    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    required_fields = fields | {version_key}
    require(type(payload) is dict and required_fields <= payload.keys() <= required_fields | optional_fields
            and type(payload[version_key]) is int and payload[version_key] == version, "invalid_request")
    del payload[version_key]
    return payload


def _failed(error):
    if isinstance(error, WidgetEpochRetired):
        return _response({"error": error.code, "contract_version": 2, "consent_epoch": error.epoch}, error.status)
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
        phase = "request_validation"
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            fields = {"device_id", "client_type"}
            if self.operation in ("register", "status"):
                fields.add("operation_id")
            if self.operation == "register":
                fields.add("apple_proof")
            optional_fields = {"bootstrap_proof"} if self.operation == "bootstrap" else (
                {"apns_environment", "project_release_platform", "project_release_build"} if self.operation == "register" else frozenset())
            payload = await _payload(request, limit=32_768 if self.operation == "register" else 1024,
                                     fields=fields, optional_fields=optional_fields)
            if "bootstrap_proof" in payload:
                require(type(payload["bootstrap_proof"]) is str, "invalid_request")
            if "project_release_platform" in payload:
                require(payload["project_release_platform"] in ("ios", "ipados", "watchos")
                        and "apns_environment" in payload and "project_release_build" in payload, "invalid_request")
            if "project_release_build" in payload:
                from .native_widget_project_role import validate_locator
                validate_locator(payload["client_type"], payload.get("apns_environment", "sandbox"),
                                 payload["project_release_build"], payload.get("project_release_platform"))
            phase = "local_enrollment"
            result = await getattr(service, self.operation)(request.headers, **payload)
            # Older clients require the original response shape. A successful
            # paired bootstrap may negotiate the locator format independently
            # of relay catalog membership or Apple proof.
            if (self.operation == "bootstrap" and service._installation is not None
                    and request.headers.getall("X-DJConnect-Widget-Release-Contract", []) == ["1"]
                    and result == {"contract_version": 1, "ready": True}):
                result = {**result, "project_release_contract": 1}
            return _response(result)
        except Exception as error:
            response = _failed(error)
            if self.operation == "bootstrap":
                _LOGGER.debug(
                    "Native push readiness failed lane=widget_first_key phase=%s http_status=%s reason=%s",
                    phase, response.status, _readiness_failure_code(error, _BOOTSTRAP_FAILURE_CODES),
                )
            else:
                _LOGGER.debug(
                    "Native push registration failed lane=widget_first_key operation=%s phase=%s http_status=%s",
                    self.operation, phase, response.status,
                )
            return response


class PushChannelStatusView(HomeAssistantView):
    requires_auth = False  # The handler checks the exact ordinary pair and its current owner.
    url = API_BASE + "/push/channel-status"
    name = "api:djconnect:push:channel-status"

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        from .push_channel_status import read_push_channel_status

        try:
            _request_headers(request, self.url)
            require(not request.can_read_body, "invalid_request")
            return _response(await read_push_channel_status(self.hass, request.headers))
        except SurfacePushError as error:
            if error.status in (400, 401):
                return _failed(error)
            # Never surface storage or pair internals on the diagnostic route.
            status = 403 if error.status == 403 else 503
            return _response({"error": "push_status_unavailable"}, status)
        except Exception:
            return _response({"error": "push_status_unavailable"}, 503)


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
            return _response(await service.consent(request.headers, contract_version=contract_version(request.headers)))
        except Exception as error:
            return _failed(error)

    async def post(self, request):
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            version = contract_version(request.headers)
            fields = {"enabled", "operation_id", "expected_revision"}
            if version == 2:
                fields.add("expected_epoch")
            payload = await _payload(request, limit=1024, fields=fields, version=version)
            require(type(payload["operation_id"]) is str, "invalid_request")
            return _response(await service.consent(request.headers, contract_version=version, **payload))
        except Exception as error:
            return _failed(error)


class NativeLiveActivityConsentView(HomeAssistantView):
    requires_auth = False  # Exact ordinary pairing is authenticated by the service.
    url = API_BASE + "/push/native/consent/live-activity"
    name = "api:djconnect:native-consent:live-activity"

    def __init__(self, hass):
        self.hass = hass

    @staticmethod
    def _version(headers):
        values = headers.getall("X-DJConnect-Live-Activity-Consent-Contract", [])
        require(values in ([], ["1"], ["2"]), "invalid_request")
        return 2 if values == ["2"] else 1

    async def get(self, request):
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            require(not request.can_read_body, "invalid_request")
            return _response(await service.live_activity_consent(
                request.headers, contract_version=self._version(request.headers)))
        except Exception as error:
            return _failed(error)

    async def post(self, request):
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            version = self._version(request.headers)
            fields = {"enabled", "operation_id", "expected_revision"}
            if version == 2:
                fields.add("expected_epoch")
            payload = await _payload(request, limit=1024, fields=fields, version=version)
            require(type(payload["operation_id"]) is str, "invalid_request")
            return _response(await service.live_activity_consent(request.headers, contract_version=version, **payload))
        except Exception as error:
            return _failed(error)


class NativeLiveActivityReadinessView(HomeAssistantView):
    requires_auth = False  # The exact paired request is authenticated below.
    url = API_BASE + "/push/native/readiness/live-activity-host"
    name = "api:djconnect:native-readiness:live-activity-host"

    def __init__(self, hass, *, direct=False):
        self.hass = hass
        self.direct = direct
        if direct:
            self.url = API_BASE + "/push/native/live-activity/target/readiness"
            self.name = "api:djconnect:native-readiness:live-activity-direct"

    async def get(self, request):
        from .host_wake_readiness import read_live_activity_readiness

        try:
            require(
                request.rel_url.raw_path == self.url and not request.can_read_body
                and len(request.rel_url.raw_query_string) <= (512 if self.direct else 256)
                and not any(name in request.headers for name in ("Origin", "Cookie", "Content-Encoding")),
                "invalid_request",
            )
            fields = {"session_id", "platform", "apns_environment"}
            if self.direct:
                fields |= {"transport_operation_id", "consent_revision"}
            query = tuple(request.query.items())
            require(len(query) == len(fields) and {key for key, _ in query} == fields, "invalid_request")
            service = _selected_service(self.hass)
            payload = dict(query)
            if self.direct:
                from .native_paired_transport import NativePairedTransport
                neutral = getattr(service, "_paired_transport", None)
                require(type(neutral) is NativePairedTransport, "native_live_activity_target_unavailable", 503)
                revision = payload["consent_revision"]
                require(type(revision) is str and re.fullmatch(r"[1-9][0-9]{0,15}", revision), "invalid_request")
                payload.update(consent_revision=int(revision), neutral=neutral)

            def service_current():
                return self.hass.data.get(DOMAIN, {}).get(KEY) is service

            return _response(await read_live_activity_readiness(
                self.hass, request.headers, **payload, service_current=service_current,
            ))
        except Exception as error:
            response = _failed(error)
            _LOGGER.debug(
                "Native push readiness failed lane=%s http_status=%s reason=%s",
                "live_activity_target" if self.direct else "host_wake",
                response.status, _readiness_failure_code(error, _ACTIVITY_READINESS_FAILURE_CODES),
            )
            return response


class NativeLiveActivityTargetView(HomeAssistantView):
    requires_auth = False  # The controller authenticates the exact paired client.

    def __init__(self, hass, action):
        self.hass, self.action = hass, action
        self.url = API_BASE + "/push/native/live-activity/target/" + action
        self.name = "api:djconnect:native-live-activity-target:" + action

    async def post(self, request):
        from .native_live_activity_target import CHALLENGE_FIELDS, CONFIRM_FIELDS, NativeLiveActivityTarget

        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            controller = getattr(service, "_live_activity_target", None)
            require(type(controller) is NativeLiveActivityTarget, "native_live_activity_target_unavailable", 503)
            if self.action == "cover-v1":
                from .native_live_activity_cover import FIELDS, read_cover
                payload = await _payload(request, limit=2048, fields=FIELDS)
                return _response(await read_cover(controller, payload, request.headers))
            challenge = self.action == "challenge"
            payload = await _payload(request, limit=4096 if challenge else 16_384,
                fields=CHALLENGE_FIELDS if challenge else CONFIRM_FIELDS,
                optional_fields={"update_scope"} if challenge else frozenset())
            return _response(await getattr(controller, self.action)(payload, request.headers))
        except Exception as error:
            return _failed(error)


class NativeAlertConsentView(HomeAssistantView):
    requires_auth = False  # The controller authenticates the exact paired client.
    def __init__(self, hass, readback=False):
        self.hass, self.readback = hass, readback
        self.url = API_BASE + "/push/native/installation/alerts/consent" + ("/status" if readback else "")
        self.name = "api:djconnect:native-alert-consent" + ("-status" if readback else "")

    async def get(self, request):
        from .native_alert_consent_proof import OrdinaryAlertConsentProofs

        try:
            require(not self.readback, "invalid_request", 404)
            _request_headers(request, self.url)
            service = _selected_service(self.hass)
            controller = getattr(service, "_ordinary_alert_consent", None)
            require(type(controller) is OrdinaryAlertConsentProofs, "ordinary_alert_consent_unavailable", 503)
            pair = controller.neutral._pair(request.headers)
            require(pair.client_type in ("ios", "macos") and pair.current(), "ordinary_alert_consent_unavailable", 403)
            return _response({"version": 1, "not_dispatched_readback": True})
        except Exception as error:
            return _failed(error)

    async def post(self, request):
        from .native_alert_consent_proof import OrdinaryAlertConsentProofs, OrdinaryAlertNotDispatched

        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            controller = getattr(service, "_ordinary_alert_consent", None)
            require(type(controller) is OrdinaryAlertConsentProofs, "ordinary_alert_consent_unavailable", 503)
            if self.readback:
                payload = await _payload(request, limit=1024, version_key="version",
                    fields={"operation_id", "transport_operation_id", "apns_environment"})
                return _response(await controller.status(request.headers, {"version": 1, **payload}))
            payload = await _payload(
                request, limit=8192, version_key="version",
                fields={"action", "operation_id", "transport_operation_id", "apns_environment"},
                optional_fields={"enabled", "channel", "previous", "apns_token", "private_reply_readback",
                                 "previous_registration_id"},
            )
            return _response(await controller.submit(request.headers, {"version": 1, **payload}))
        except OrdinaryAlertNotDispatched as error:
            return _response({"error": error.code, "operation_id": error.operation_id}, error.status)
        except Exception as error:
            return _failed(error)


class OrdinaryHostWakeView(HomeAssistantView):
    requires_auth = False  # The controller authenticates the exact paired client.

    def __init__(self, hass, action):
        self.hass, self.action = hass, action
        self.url = API_BASE + "/push/native/live-activity/host-wake/" + action
        self.name = "api:djconnect:ordinary-host-wake:" + action.replace("/", ":")

    async def post(self, request):
        from .host_wake_ordinary_role import OPERATIONS, OPTIONAL_FIELDS, OrdinaryHostWakeEnrollment

        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            controller = getattr(service, "_ordinary_host_wake", None)
            require(type(controller) is OrdinaryHostWakeEnrollment, "host_wake_ordinary_witness_unavailable", 503)
            fields, limit = OPERATIONS[self.action]
            payload = await _payload(request, limit=limit, fields=fields,
                optional_fields=OPTIONAL_FIELDS.get(self.action, frozenset()))
            return _response(await controller.perform(self.action, payload, request.headers))
        except Exception as error:
            return _failed(error)


class NativePairedTransportView(HomeAssistantView):
    requires_auth = False  # The selected service authenticates the exact paired client.

    def __init__(self, hass, action):
        self.hass, self.action = hass, action
        self.url = API_BASE + "/push/native/paired-transport/" + action
        self.name = "api:djconnect:native-paired-transport:" + action

    async def post(self, request):
        from .native_paired_transport import NativePairedTransport, RESTORE_RECEIPT_HEADER

        phase = "request_validation"
        try:
            service = _selected_service(self.hass)
            _request_headers(request, self.url)
            controller = getattr(service, "_paired_transport", None)
            require(type(controller) is NativePairedTransport, "native_transport_unavailable", 503)
            fields = {
                "bootstrap": set(), "challenge": {"apns_environment"},
                "register": {"operation_id", "apple_proof"}, "restore-evidence": {"operation_id", "apple_proof"},
                "status": {"operation_id", "apns_environment"}, "retire": {"operation_id"},
            }[self.action]
            optional = {"bootstrap_proof"} if self.action == "bootstrap" else (
                {"attestation_profile"} if self.action in ("challenge", "status") else frozenset())
            if self.action == "challenge":
                optional.add("expired_predecessor_id")
            payload = await _payload(request, limit=16_384 if self.action in ("register", "restore-evidence") else 1024,
                fields=fields, optional_fields=optional, version_key="version")
            phase = "local_enrollment"
            if self.action == "status":
                status_contract = request.headers.getall("X-DJConnect-Paired-Transport-Status", [])
                if status_contract == ["3"]:
                    return _response(await controller.status(request.headers, **payload, recover_expired_evidence=True))
                if status_contract == ["2"]:
                    return _response(await controller.status(request.headers, **payload, confirmed_expiry=True))
            if self.action == "restore-evidence":
                receipt_mode = request.headers.getall(RESTORE_RECEIPT_HEADER, [])
                require(receipt_mode in ([], ["1"]), "invalid_request")
                if receipt_mode:
                    return _response(await controller.restore_evidence(request.headers, **payload, restore_receipt=True))
            return _response(await getattr(controller, self.action.replace("-", "_"))(request.headers, **payload))
        except Exception as error:
            response = _failed(error)
            if self.action == "register":
                _LOGGER.debug("Native push registration failed lane=paired_transport phase=%s http_status=%s",
                              phase, response.status)
            return response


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
            payload = await _payload(request, limit={"register": 32768, "challenge": 8192, "status": 1024}[self.action],
                fields=fields, optional_fields={"apns_environment", "project_release_platform", "project_release_build",
                    "current_publication_operation_id"} if self.action == "challenge" else frozenset())
            controller = getattr(service, "_widget_reauthorization", None)
            if controller is None:
                controller = NativeWidgetReauthorization(service)
                service._widget_reauthorization = controller
            require(type(controller) is NativeWidgetReauthorization, "native_widget_reauthorization_unavailable", 503)
            response = _response(await getattr(controller, self.action)(payload, request.headers))
        except Exception as error:
            response = _failed(error)
        _LOGGER.debug("Native push registration: lane=widget_reauthorization phase=%s http_status=%s",
                      self.action, response.status)
        return response


def native_pair_enrollment_views(hass):
    return [
        *(NativePairedTransportView(hass, action) for action in
          ("bootstrap", "challenge", "register", "status", "retire", "restore-evidence")),
        *(NativeLiveActivityTargetView(hass, action) for action in ("challenge", "confirm", "cover-v1")),
        *(OrdinaryHostWakeView(hass, action) for action in ("witness/challenge", "witness/confirm",
                                                          "role/challenge", "role/complete",
                                                          "witness/renew/challenge", "witness/renew/confirm",
                                                          "origin/challenge", "origin/confirm",
                                                          "target/challenge", "target/confirm")),
        *(NativeWidgetReauthorizationView(hass, operation) for operation in ("challenge", "register", "status")),
        *(NativePairEnrollmentView(hass, operation) for operation in ("bootstrap", "challenge", "register", "status")),
        NativeAlertConsentView(hass),
        NativeAlertConsentView(hass, readback=True),
        PushChannelStatusView(hass),
        NativeWidgetConsentView(hass),
        NativeLiveActivityConsentView(hass),
        NativeLiveActivityReadinessView(hass),
        NativeLiveActivityReadinessView(hass, direct=True),
    ]
