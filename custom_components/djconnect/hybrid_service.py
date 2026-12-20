"""Paired transport authority and one bounded operation owner over existing services."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from contextvars import ContextVar
from copy import copy
import hashlib
import inspect
import json
import re
import time

from .const import DOMAIN
from .transport_operations import OperationError, OperationJournal
from .transport_delivery import (
    capture_delivery_admissions,
    register_delivery_admission,
    OwnerDeliveryResult,
)

from .hybrid_contract import (
    ACTION_OPERATIONS,
    APPLE_ACTION_CLIENTS,
    COMMANDS,
    MOMENTS_ACTION_OPERATIONS,
    MOMENTS_READ_OPERATIONS,
    PI_ACTION_OPERATIONS,
    PI_PROFILE_READ_OPERATIONS,
    PI_READ_COMMANDS,
    PI_READ_OPERATIONS,
    PI_WSS_ACTION_COMMANDS,
    READ_OPERATIONS,
    pi_wss_policy,
)

HTTP_OPERATIONS = ACTION_OPERATIONS | {"session/start", "session/end"}
_current_operation: ContextVar = ContextVar("djconnect_transport_operation", default=None)


def digest(value):
    try:
        raw = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    except (ValueError, TypeError):
        raise OperationError("invalid_request", 400) from None
    if len(raw) > 60_000:
        raise OperationError("request_too_large", 413)
    return hashlib.sha256(raw).hexdigest()


class PairedAuthority:
    """Resolved server binding; never accepts a client-selected Profile or account."""

    client_types = frozenset(APPLE_ACTION_CLIENTS)

    def __init__(self, hass, identity, headers, runtime, context, binding, *, pi_moments=False, pi_wss=False):
        self.hass, self.identity, self.headers = hass, identity, headers
        self.runtime, self.context, self.binding = runtime, context, binding
        self.pi_moments = pi_moments
        self.pi_wss = pi_wss and identity["client_type"] == "raspberry_pi"
        self.transport_guard = None
        self.transport_guard_now = None
        self.owner_final_guard = None
        self.owner = hashlib.sha256(context.profile_id.encode()).hexdigest()
        self.device = hashlib.sha256(identity["device_id"].encode()).hexdigest()

    @classmethod
    async def resolve(cls, hass, identity, headers, *, pi_moments=False, pi_wss=False):
        from .request_auth import (
            resolve_runtime,
            authorize_runtime_device_request,
            runtime_matches_device,
        )
        from .profile_context import async_resolve_device_bound_request_context
        from .session_conversation import async_history_grant_revision
        from .ask_dj.dialogue import source_scope
        from .profile_context import profile_storage

        if (
            not isinstance(identity, dict)
            or set(identity) != {"device_id", "client_type"}
            or not isinstance(identity.get("client_type"), str)
            or (identity.get("client_type") not in cls.client_types
                and not ((pi_moments or pi_wss) and identity.get("client_type") == "raspberry_pi"))
            or not isinstance(identity.get("device_id"), str)
        ):
            raise OperationError("invalid_identity", 400)
        runtime = resolve_runtime(hass, identity["device_id"], headers)
        if (
            runtime is None
            or not runtime_matches_device(runtime, identity["device_id"])
            or not authorize_runtime_device_request(runtime, headers, **identity)
        ):
            raise OperationError("unauthorized", 401)
        try:
            context = await async_resolve_device_bound_request_context(
                hass, runtime, identity, request_source="hybrid_transport"
            )
            grant = await async_history_grant_revision(hass, context.profile_id)
            mapped_device = profile_storage(hass).household.devices.get(identity['device_id'])
            binding_generation = getattr(mapped_device, 'binding_generation', '')
            if not re.fullmatch('[a-f0-9]{32}', binding_generation):
                raise OperationError('profile_binding_unavailable', 503)
        except Exception:
            raise OperationError("profile_unavailable", 403) from None
        entry_id = runtime.entry.entry_id
        if hass.data.get(DOMAIN, {}).get(entry_id) is not runtime:
            raise OperationError("pairing_revoked", 401)
        manager = hass.data.get(DOMAIN, {}).get("session_runtime_manager")
        generation = getattr(runtime, "_receiver_end_generation", 0)
        if manager and manager.receiver_entry_generation(entry_id) != generation:
            raise OperationError("pairing_revoked", 401)
        binding = digest(
            {
                "device": identity,
                "entry": entry_id,
                "generation": generation,
                'profile_binding_generation': binding_generation,
                "pairing": hashlib.sha256(
                    str(getattr(runtime, "device_token", "")).encode()
                ).hexdigest(),
                "profile": context.profile_id,
                "source": source_scope(context.profile),
                "backend": context.backend_id,
                "account": context.music_account_id,
                "privacy": str(context.privacy_mode),
                "grant": grant,
            }
        )
        authority = cls(hass, dict(identity), dict(headers), runtime, context, binding, pi_moments=pi_moments, pi_wss=pi_wss)

        def owner_final_guard():
            from .api_handlers import _conversation_profile_fence
            from .session_conversation import history_grant_revision, SessionConversationError

            try:
                _conversation_profile_fence(hass, runtime, authority.identity, authority.headers, context)
            except SessionConversationError as exc:
                raise OperationError(exc.code, exc.status) from None
            current_manager = hass.data.get(DOMAIN, {}).get("session_runtime_manager")
            current_device = profile_storage(hass).household.devices.get(identity['device_id'])
            if (
                getattr(runtime, "_receiver_end_generation", 0) != generation
                or (current_manager and current_manager.receiver_entry_generation(entry_id) != generation)
                or history_grant_revision(hass, context.profile_id) != grant
                or getattr(current_device, 'binding_generation', '') != binding_generation
            ):
                raise OperationError("operation_context_changed", 403)

        authority.owner_final_guard = owner_final_guard
        return authority

    async def validate(self):
        scope = {"pi_moments": True} if self.pi_moments else {}
        if self.pi_wss:
            scope["pi_wss"] = True
        current = await self.resolve(self.hass, self.identity, self.headers, **scope)
        if current.runtime is not self.runtime or current.binding != self.binding:
            raise OperationError("operation_context_changed", 403)
        if self.transport_guard is not None:
            await self.transport_guard()
        self.validate_now()

    def validate_now(self):
        if self.owner_final_guard is None:
            raise OperationError("operation_context_changed", 403)
        self.owner_final_guard()
        if self.transport_guard_now is not None:
            self.transport_guard_now()

    def for_active_session(self, session_id):
        """Fence this operation to the Pi's current Session until provider dispatch."""
        if not isinstance(session_id, str) or not session_id:
            raise OperationError("session_id_required", 400)
        manager = self.hass.data.get(DOMAIN, {}).get("session_runtime_manager")
        original_guard = self.owner_final_guard

        def guard():
            original_guard()
            if (manager is None
                    or self.hass.data.get(DOMAIN, {}).get("session_runtime_manager") is not manager):
                raise OperationError("session_context_changed", 409)
            active = manager.current_active(self.context.profile_id)
            if active is None or active.session_id != session_id:
                raise OperationError("session_context_changed", 409)

        bound = copy(self)
        bound.owner_final_guard = guard
        bound.validate_now()
        return bound

    def payload(self, value):
        if not isinstance(value, dict):
            raise OperationError("invalid_request", 400)
        forbidden = (
            "device_token",
            "authorization",
            "ha_user_id",
            "user_id",
            "_ha_service_runtime",
        )
        sources = [value]
        if "identity" in value:
            sources.append(value["identity"])
        if value.get("command") == "ask_dj_message" and isinstance(value.get("value"), dict):
            # The existing compatibility adapter flattens this command value
            # into the shared Ask DJ request. Fence that exact normalization.
            sources.append(value["value"])
        for source in sources:
            if not isinstance(source, dict):
                raise OperationError("invalid_identity", 400)
            if any(key in source for key in forbidden):
                raise OperationError("invalid_request", 400)
            for key, expected in {
                **self.identity,
                "profile_id": self.context.profile_id,
                "explicit_profile_id": self.context.profile_id,
            }.items():
                if key in source and source[key] != expected:
                    raise OperationError("profile_device_mismatch", 403)
        return {**value, **self.identity}


async def invoke(hass, authority, operation, payload):
    """Closed normalization only; all domain behavior stays in its existing owner."""
    from . import api_handlers

    if operation in {'ask_dj/moments','ask_dj/moments/status','ask_dj/moments/request','ask_dj/moments/cancel'}:
        from . import requested_moments
        register_delivery_admission(authority.owner_final_guard)
        handler = {'ask_dj/moments': requested_moments.inventory,
            'ask_dj/moments/status':requested_moments.status,
            'ask_dj/moments/request':requested_moments.request,
            'ask_dj/moments/cancel':requested_moments.cancel}[operation]
        return await handler(hass,authority,payload)
    if operation == "session/history":
        return await api_handlers.async_handle_session_history_payload(
            hass, payload, headers=authority.headers, operation="timeline"
        )
    if operation == "ask_dj/history":
        result, status = await api_handlers.async_handle_ask_dj_history_payload(
            hass, payload, headers=authority.headers
        )
        if status == 200 and result.get("success") is True:
            result = {
                **result,
                "ask_dj_clear_required": payload.get("clear_revision", 0) < result["clear_revision"],
            }
        return result, status
    if operation == "music_discovery/feedback":
        register_delivery_admission(authority.owner_final_guard)
        return await api_handlers.async_handle_music_discovery_feedback_payload(
            hass, payload, headers=authority.headers, operation_guard=guard_transport_effect
        )
    if operation == "command":
        command = payload.get("command")
        allowed = PI_WSS_ACTION_COMMANDS if getattr(authority, "pi_wss", False) else COMMANDS
        if not isinstance(command, str) or command not in allowed:
            raise OperationError("unsupported_command", 400)
        handler = api_handlers.async_handle_command_payload
    else:
        handler = {
            "ask_dj/message": api_handlers.async_handle_ask_dj_message_payload,
            "track_insight": api_handlers.async_handle_track_insight_payload,
            "session/start": api_handlers.async_handle_session_start_payload,
            "session/end": api_handlers.async_handle_session_end_payload,
            "session/active": api_handlers.async_handle_active_session_payload,
            "session/broadcast/snapshot": api_handlers.async_handle_session_broadcast_snapshot_payload,
            "session/broadcast/recover": api_handlers.async_handle_session_broadcast_recovery_read_payload,
        }.get(operation)
    if handler is not None:
        result = await handler(hass, payload, headers=authority.headers)
        if operation == "command":
            # Reuse the existing synchronous paired/Profile/source owner fence.
            # This bounds in-flight snapshots, without refreshing a command or
            # reconstructing source/artwork rights in the transport layer.
            manager = hass.data.get(DOMAIN, {}).get("session_runtime_manager")
            active = manager.current_active(authority.context.profile_id) if manager else None
            captured_session = active.session_id if active else None
            captured_item = active.broadcast.state.playback.item_id if active else None
            deadline = time.monotonic() + 5

            def command_delivery():
                api_handlers._conversation_profile_fence(
                    hass,
                    authority.runtime,
                    authority.identity,
                    authority.headers,
                    authority.context,
                )
                current_manager = hass.data.get(DOMAIN, {}).get("session_runtime_manager")
                current = (
                    current_manager.current_active(authority.context.profile_id)
                    if current_manager
                    else None
                )
                if (
                    time.monotonic() >= deadline
                    or current_manager is not manager
                    or (current.session_id if current else None) != captured_session
                    or (current.broadcast.state.playback.item_id if current else None)
                    != captured_item
                ):
                    raise OperationError("command_result_withdrawn", 409)

            register_delivery_admission(command_delivery)
        return result
    if operation in {"session/mood", "session/presence", "session/persona"}:
        from .session_mood import async_handle_owner_setting

        return await async_handle_owner_setting(
            hass, payload, headers=authority.headers, setting=operation.split("/")[1]
        )
    if operation == 'session/speech/play':
        from .speaker_delivery import async_play
        return await async_play(hass, authority, payload)
    if operation == 'speech/preview':
        from .voice_preview import async_preview
        return await async_preview(hass, authority, payload)
    if operation in {'session/persona/reaction', 'session/persona/reaction/cancel'}:
        from .persona_reactions import async_react, async_cancel
        return await (async_cancel if operation.endswith('/cancel') else async_react)(hass, authority, payload)
    if operation == "session/forecast":
        from .session_forecast_transport import async_handle_forecast

        return await async_handle_forecast(hass, payload, headers=authority.headers)
    if operation in {'profile/settings', 'profile/settings/operation'}:
        from .profile_settings import async_handle_settings
        return await async_handle_settings(hass, payload, headers=authority.headers,
                                           operation=operation.endswith('/operation'),
                                           validate_ingress=authority.validate_now)
    raise OperationError("unsupported_operation", 400)


def _validate_pi_operation_payload(operation, payload):
    """Keep the new Pi envelopes narrow while leaving values to the owning handler."""
    fields = {
        "session/history": {"session_id", "cursor", "limit", "window", "anchor_entry_id", "revision",
                            "history_contract_version", "historical_playback_contract_version", "locale", "language"},
        "ask_dj/history": {"conversation_scope", "since_revision", "clear_revision"},
        "music_discovery/feedback": {"discovery_item_id", "item_id", "section_id", "feedback", "action"},
    }[operation]
    if not isinstance(payload, dict) or set(payload) - fields - {"profile_id", "privacy_mode"}:
        raise OperationError("invalid_request", 400)
    numeric = {"limit", "history_contract_version", "historical_playback_contract_version",
               "since_revision", "clear_revision"}
    if any(not isinstance(value, str) and not (key in numeric and type(value) is int)
           for key, value in payload.items()):
        raise OperationError("invalid_request", 400)
    if operation == "session/history" and not payload.get("session_id"):
        raise OperationError("invalid_request", 400)
    if operation == "ask_dj/history" and (
        payload.get("conversation_scope", "profile") != "profile"
        or any(type(payload[key]) is not int or payload[key] < 0
               for key in ("since_revision", "clear_revision") if key in payload)
    ):
        raise OperationError("invalid_request", 400)


class HybridOperations:
    """One Store journal and bounded task owner shared by HTTP and paired WS."""

    def __init__(self, hass, store):
        self.hass = hass
        self.journal = OperationJournal(store)
        self.tasks = {}
        self._closed = False
        self._unsubscribe_stop = None
        self._sweep_task = asyncio.create_task(self._sweep())

    async def _sweep(self):
        try:
            while True:
                await asyncio.sleep(30)
                await self.journal.collect_expired()
        except (asyncio.CancelledError, OperationError):
            return

    async def close(self, _event=None):
        self._closed = True
        if self._unsubscribe_stop is not None:
            remove, self._unsubscribe_stop = self._unsubscribe_stop, None
            if _event is None:
                remove()
        self._sweep_task.cancel()
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(self._sweep_task, *tuple(self.tasks.values()), return_exceptions=True)

    def _require_open(self):
        if self._closed:
            raise OperationError("operation_unavailable", 503)

    async def context(self, authority):
        from .const import CONF_HA_INSTALL_ID

        self._require_open()
        await authority.validate()
        async with self.journal._lock:
            await self.journal._load()
            clock = self.journal.now_ms()
        install_id = authority.runtime.config.get(CONF_HA_INSTALL_ID)
        if not isinstance(install_id, str) or not install_id:
            raise OperationError("installation_identity_unavailable", 409)
        from .requested_moment_inventory import capability as moments_capability

        pi = authority.identity["client_type"] == "raspberry_pi"
        return {
            "success": True,
            "contract_version": 1,
            "ask_dj_moments": moments_capability(),
            "ha_install_id": install_id,
            "operation_epoch": self.journal.epoch,
            "server_time_ms": clock,
            "operation_lifetime_ms": 300_000,
            "requires_authenticated_tls": True,
            "action_operations": sorted(PI_ACTION_OPERATIONS if authority.pi_wss else
                                        MOMENTS_ACTION_OPERATIONS if authority.pi_moments else ACTION_OPERATIONS),
            "http_operations": sorted(MOMENTS_ACTION_OPERATIONS if pi else HTTP_OPERATIONS),
            "read_operations": sorted(PI_READ_OPERATIONS if authority.pi_wss else
                                      MOMENTS_READ_OPERATIONS if pi else READ_OPERATIONS),
            **({"pi_wss": pi_wss_policy()} if pi else {}),
        }

    async def read(self, authority, operation, payload):
        self._require_open()
        pi_wss = getattr(authority, "pi_wss", False)
        allowed = (PI_READ_OPERATIONS if pi_wss else
                   MOMENTS_READ_OPERATIONS if getattr(authority, "pi_moments", False) else READ_OPERATIONS)
        if not isinstance(operation, str) or operation not in allowed:
            raise OperationError("unsupported_read", 400)
        if operation in PI_PROFILE_READ_OPERATIONS:
            _validate_pi_operation_payload(operation, payload)
        payload = authority.payload(payload)
        if pi_wss and operation == "command":
            command = payload.get("command")
            if not isinstance(command, str) or command not in PI_READ_COMMANDS:
                raise OperationError("unsupported_command", 400)
            from .api_handlers import _current_track_question_text

            if _current_track_question_text(payload, payload["command"], payload.get("value")):
                raise OperationError("unsupported_read", 400)
        await authority.validate()
        if operation not in PI_PROFILE_READ_OPERATIONS:
            result = await invoke(self.hass, authority, operation, payload)
            await authority.validate()
            return result
        with capture_delivery_admissions() as admissions:
            result, status = await invoke(self.hass, authority, operation, payload)
        await authority.validate()
        if status == 200 and result.get("success") is True:
            if not admissions:
                raise OperationError("history_unavailable", 409)
            try:
                for validate in admissions:
                    recheck = validate()
                    if inspect.isawaitable(recheck):
                        await recheck
            except (PermissionError, RuntimeError, ValueError) as exc:
                raise OperationError("history_unavailable", 409) from exc
            authority.validate_now()
        return result, status

    async def status(self, authority, request):
        self._require_open()
        self._envelope(request, status=True)
        await authority.validate()
        receipt = await self.journal.status(
            owner=authority.owner,
            device=authority.device,
            binding=authority.binding,
            identifier=request["operation_id"],
            epoch=request["operation_epoch"],
        )
        await authority.validate()
        return self._status_result(receipt)

    @staticmethod
    def _envelope(request, *, status=False):
        fields = {"contract_version", "operation_id", "operation_epoch"}
        if not status:
            fields |= {"operation", "payload"}
        if (
            not isinstance(request, dict)
            or set(request) != fields
            or type(request.get("contract_version")) is not int
            or request["contract_version"] != 1
            or not isinstance(request.get("operation_epoch"), str)
        ):
            raise OperationError("invalid_request", 400)

    @staticmethod
    def _status_result(receipt):
        phase = receipt["phase"]
        result = {
            "success": phase not in {"unknown", "rejected", "cancelled"},
            "operation_receipt": receipt,
            "result_available": False,
        }
        if phase in {"accepted", "sent_unknown"}:
            return result, 202
        if phase != "confirmed":
            result["error"] = receipt.get("error") or "operation_" + phase
            return result, receipt.get("response_status") or 409
        return result, 200

    async def execute(self, authority, request, *, transport):
        self._require_open()
        self._envelope(request)
        operation = request["operation"]
        pi_wss = getattr(authority, "pi_wss", False)
        allowed = ACTION_OPERATIONS
        if getattr(authority, "pi_moments", False):
            allowed = MOMENTS_ACTION_OPERATIONS if transport == "http" else frozenset()
        elif transport != "websocket":
            allowed = frozenset() if pi_wss else HTTP_OPERATIONS
        elif pi_wss:
            allowed = PI_ACTION_OPERATIONS
        if not isinstance(operation, str) or operation not in allowed:
            raise OperationError("unsupported_operation", 400)
        if operation == "music_discovery/feedback":
            _validate_pi_operation_payload(operation, request["payload"])
        payload = authority.payload(request["payload"])
        if pi_wss and operation == "command":
            command = payload.get("command")
            if not isinstance(command, str) or command not in PI_WSS_ACTION_COMMANDS:
                raise OperationError("unsupported_command", 400)
            authority = authority.for_active_session(payload.get("session_id"))
        await authority.validate()
        key, receipt, created = await self.journal.reserve(
            owner=authority.owner,
            device=authority.device,
            binding=authority.binding,
            identifier=request["operation_id"],
            epoch=request["operation_epoch"],
            operation=operation,
            digest=digest(payload),
        )
        if not created:
            await authority.validate()
            return self._status_result(receipt)
        if self._closed:
            try:
                await self.journal.transition(
                    key, "rejected", response_status=503, error="operation_unavailable"
                )
            finally:
                self.journal.release(key)
            raise OperationError("operation_unavailable", 503)
        task = asyncio.create_task(self._run(key, authority, operation, payload))
        self.tasks[key] = task

        # Retain the task even after caller/socket cancellation. Its callback consumes
        # unexpected exceptions without logging private request/response content.
        def done(future):
            self.tasks.pop(key, None)
            with suppress(asyncio.CancelledError):
                future.exception()

        task.add_done_callback(done)
        result = await asyncio.shield(task)
        await authority.validate()
        return result

    async def _run(self, key, authority, operation, payload):
        scope = [self, key, authority]
        token = _current_operation.set(scope)
        invoked = False
        try:
            await authority.validate()
            remaining = (
                self.journal._state["records"][key]["expires_ms"] - self.journal.now_ms()
            ) / 1000
            with capture_delivery_admissions() as admissions:
                async with asyncio.timeout(max(0, min(300, remaining))):
                    invoked = True
                    result, status = await invoke(self.hass, authority, operation, payload)
            successful = status < 400 and result.get("success") is not False
            code = result.get("error")
            code = (
                code
                if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code)
                else None
            )
            # Existing setting owners reject stale CAS before any write. This
            # narrow qualified error is not a generic HTTP-code assumption.
            rejected = (
                operation in {"session/mood", "session/presence", "session/persona"}
                and status == 409
                and code == operation.split("/")[1] + "_revision_conflict"
                and self.journal._state["records"][key]["phase"] == "accepted"
            )
            if (operation == "music_discovery/feedback" and 400 <= status < 500
                    and self.journal._state["records"][key]["phase"] == "accepted"):
                rejected = True
            # This closed domain adapter reports definitive pre-acceptance
            # outcomes itself. Do not confuse no-found/cancel with a lost effect.
            requested_terminal = (operation == 'ask_dj/moments/request'
                and result.get('state') in {'not_found','temporarily_unavailable','denied','cancelled'})
            phase = ('confirmed' if successful else 'cancelled' if requested_terminal
                and result['state']=='cancelled' else 'rejected' if rejected or requested_terminal else 'unknown')
            receipt = await self.journal.transition(
                key,
                phase,
                response_status=status,
                error=code,
            )
            await authority.validate()
            return OwnerDeliveryResult({**result, "operation_receipt": receipt}, admissions), status
        except asyncio.CancelledError:
            with suppress(OperationError):
                await self.journal.transition(key, "unknown", error="operation_unknown")
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, OperationError) else "operation_unknown"
            with suppress(OperationError):
                await self.journal.transition(
                    key,
                    "rejected" if not invoked and isinstance(exc, OperationError) else "unknown",
                    response_status=getattr(exc, "status", 503),
                    error=code,
                )
            raise OperationError(code, getattr(exc, "status", 503)) from None
        finally:
            # Detached tasks must not retain pairing headers or a live execution
            # grant through an inherited ContextVar after this operation ends.
            scope.clear()
            _current_operation.reset(token)
            self.journal.release(key)


def current_operation_identity(authority):
    """Read this already-reserved operation; never mint a second intent or lease."""
    scope = _current_operation.get()
    if not scope or scope[2] is not authority:
        raise OperationError('operation_context_changed', 409)
    manager, key, _ = scope
    validate_transport_effect_now()
    record = manager.journal._state['records'][key]
    return record['operation_id'], record['expires_ms']


async def cancel_original_reaction(authority, identifier, *, operation="session/persona/reaction"):
    """Reuse the current journal; never synthesize an unbound cancellation owner."""
    scope = _current_operation.get()
    if not scope or scope[2] is not authority:
        raise OperationError('operation_context_changed', 409)
    manager, _, _ = scope
    await manager.journal.cancel_reaction(owner=authority.owner, device=authority.device,
        binding=authority.binding, identifier=identifier, epoch=manager.journal.epoch, operation=operation)


async def guard_transport_effect():
    """Existing provider adapters call this through their established send guard."""
    current = _current_operation.get()
    if current is not None:
        if not current:
            raise OperationError("operation_context_changed", 409)
        manager, key, authority = current
        await authority.validate()
        manager.journal._validate_time(manager.journal._state["records"][key]["operation_id"])
        await manager.journal.transition(key, "sent_unknown")
        await authority.validate()
        validate_transport_effect_now()


def validate_transport_effect_now():
    """Final non-yielding fence after every Ask DJ/domain owner await."""
    current = _current_operation.get()
    if current is not None:
        if not current:
            raise OperationError("operation_context_changed", 409)
        manager, key, authority = current
        final_guard = getattr(authority, "validate_now", None)
        if final_guard is not None:
            final_guard()
        if manager.journal._failed:
            raise OperationError("operation_unavailable", 503)
        if manager.journal._state["records"][key].get("cancelled_before_send"):
            raise OperationError(manager.journal._state["records"][key].get("error") or "persona_reaction_withdrawn", 409)
        manager.journal._validate_time(manager.journal._state["records"][key]["operation_id"])


def operations(hass):
    data = hass.data.setdefault(DOMAIN, {})
    manager = data.get("hybrid_operation_manager")
    if manager is None:
        from homeassistant.helpers.storage import Store

        manager = HybridOperations(hass, Store(hass, 1, "djconnect_transport_operations"))
        data["hybrid_operation_manager"] = manager
        bus = getattr(hass, "bus", None)
        if bus is not None:
            manager._unsubscribe_stop = bus.async_listen_once("homeassistant_stop", manager.close)
    return manager
