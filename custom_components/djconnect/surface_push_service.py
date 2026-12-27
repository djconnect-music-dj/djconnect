"""One HA-owned surface registry; no purpose enrolment or credential repair.

The internal widget adoption port requires a separately qualified enrolled
owner; normal startup supplies none. It is empty by default, is never read from config/Store/client JSON,
and disappears at unload/restart. HTTP cannot import a credential into it.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
from contextlib import suppress
import secrets
import time

from .surface_push_contract import SurfacePushError, require
from .surface_push_journal import SurfaceOperationStore
from .surface_push_registry import SurfaceAdmission, SurfacePushRegistry, WidgetAdmissionLoss, observer_cancelled
from .surface_push_wire import canonical
from .transport_operations import OperationJournal

MAX_TASKS = 8
MAX_WIDGET_COVER_BYTES = 192_000
WIDGET_COVER_PLATFORMS = frozenset({"ios", "ipados", "macos"})


def _online_retained_widget_frame(original, entry_id, active_session, current, fallback,
                                  project, locked_display, images=None, owner=""):
    """Select only this device's explicit v4 grant, retaining its original identity.

    Ordinary online registration can exist before v4 is approved. Once observed,
    an observed withdrawal is terminal. A continuous explicit reauthorization
    can replace a still-current grant only within the original display scope.
    Without that grant the online schema-2 projection serves only playback. No artwork
    or ordinary application bearer is added to the online extension response.
    """
    broadcast = original.broadcast
    key = (entry_id, "widget")
    selected = None
    withdrawn = False

    def playback_only():
        from .passive_session import digest, status

        base = fallback()
        if base.get("contribution") is None:
            return base
        result = {**base, "contribution": None,
                  "contribution_status": status("surface_consent_required", "suppressed")}
        result["revision"] = digest({k: v for k, v in result.items() if k not in {"as_of", "revision"}})
        return result

    def frame(*, with_cover=False):
        nonlocal selected, withdrawn
        latest = active_session()
        require(current() and latest is not None and latest.broadcast is broadcast
                and latest.session_id == original.session_id, "surface_read_withdrawn", 403)
        if withdrawn:
            return playback_only()
        grant = broadcast.passive_grants.get(key)
        valid = (grant is not None and grant.entry_id == entry_id and grant.surface == "widget"
                 and grant.projection_version == 4 and (locked_display or not grant.locked_display)
                 and grant.authority())
        if not valid:
            withdrawn = selected is not None
            return playback_only()
        if selected is not None and grant is not selected:
            # Each paired authorization mints all three coordinates anew. Do
            # not transfer a stale authority, expand lock scope or reuse a
            # prior binding. Project afresh under the new grant below.
            if (not selected.authority() or grant.locked_display != selected.locked_display
                    or grant.grant_id == selected.grant_id or grant.binding_id == selected.binding_id
                    or grant.generation == selected.generation):
                withdrawn = True
                return playback_only()
        selected = grant
        if with_cover and images is not None:
            result = project(latest, grant, registry=images(), owner=owner)
        else:
            result = project(latest, grant, registry=None)
        require(current(), "surface_read_withdrawn", 403)
        if broadcast.passive_grants.get(key) is not grant or not grant.authority():
            withdrawn = True
            return playback_only()
        if not with_cover:
            return {**result, "artwork": []}
        return result

    return frame

class SurfacePushService:
    def __init__(self, hass, manager, persistence):
        self.hass, self.manager = hass, manager
        self.closed = False
        self._widget_cover_key = secrets.token_bytes(32)
        manager._surface_push_service = self
        self._purposes = {}  # Never a public client/enrolment/config ingestion route.
        from .surface_widget_adoption import WidgetPurposeAdoptions
        self._widget_adoptions = WidgetPurposeAdoptions(self, persistence)
        self._tasks = set()
        self._signals = {}
        self._unsubscribe_stop = None
        async def relay(action, request, admission):
            from .surface_push_relay import post_once
            return await post_once(hass, admission.runtime, action, request, admission)
        self.registry = SurfacePushRegistry(OperationJournal(SurfaceOperationStore(persistence)), relay)
        from .surface_push_context import SurfaceContextContinuations
        self.contexts = SurfaceContextContinuations(self, wall=self.registry.journal.now_ms, monotonic=time.monotonic)

    def begin_widget_adoption(self, lifecycle, operation_id, identity, headers):
        """Internal required-owner port; captures before caller task scheduling."""
        return self._widget_adoptions.begin(lifecycle, operation_id, identity, headers)

    async def adopt_widget(self, handle):
        return await self.run(self._widget_adoptions.acquire(handle))

    def withdraw_widget_adoption(self, handle):
        """Local irreversible fence; remote withdrawal retains its own authority."""
        self._widget_adoptions.fence(handle)

    async def run(self, coroutine):
        if self.closed or len(self._tasks) >= MAX_TASKS:
            coroutine.close()
            raise SurfacePushError("surface_unavailable", 503)
        task = self.hass.async_create_background_task(coroutine, "djconnect-surface-operation")
        self._tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self.closed:
                raise SurfacePushError("surface_unavailable", 503) from None
            raise
        finally:
            self._tasks.discard(task)

    def spawn(self, coroutine):
        """Bounded background owner, shared with foreground operation capacity."""
        if self.closed or len(self._tasks)>=MAX_TASKS:
            coroutine.close()
            return None
        try:
            task = self.hass.async_create_background_task(coroutine, "djconnect-widget-signal")
        except RuntimeError:
            coroutine.close()
            return None
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def track_registration(self, response):
        if not response.get("success"):
            return
        from .surface_push_events import WidgetSignals
        row = self.registry._entries.get((response.get("registration") or {}).get("registration_id"))
        if row is None or row.metadata["token_role"]!="widget" or row.admission.broadcast is None:
            return
        previous = self._signals.get(row.registration_id)
        if previous is not None:
            if previous.row is row and previous.current():
                return  # Replayed registration never resubscribes/rearms.
            previous.stop()
        if row.live(self.registry.journal.now_ms()):
            self._signals[row.registration_id] = WidgetSignals(self,row,row.admission.broadcast)

    def collect_signals(self):
        for key,signals in tuple(self._signals.items()):
            if not signals.current():
                signals.stop()
                self._signals.pop(key,None)

    def capture_retained_widget(self, row, grant_id):
        """Keep the original v4 consent and Session bound to the widget read."""
        from .passive_session import projection
        admission = row.admission
        broadcast = admission.broadcast
        require(broadcast is not None and admission.active_session is not None,
            "surface_read_withdrawn", 403)
        key = (admission.runtime.entry.entry_id, "widget")
        grant = broadcast.passive_grants.get(key)
        require(grant is not None and grant.projection_version == 4
            and secrets.compare_digest(grant.grant_id, grant_id),
            "surface_retained_consent_required", 403)
        require(not grant.locked_display or row.metadata["consent"]["locked_display"],
            "surface_retained_consent_required", 403)

        def project():
            require(broadcast.passive_grants.get(key) is grant and grant.authority(),
                "surface_read_withdrawn", 403)
            latest = admission.active_session()
            require(latest is not None and latest.broadcast is broadcast,
                "surface_read_withdrawn", 403)
            return projection(latest, grant)

        project()
        return grant, project

    def read_watch_widget(self, registration_id, credential, *, online=False):
        """Deliver only the original registered Watch projection and its prepared cover."""
        result = self.registry.read(registration_id, credential, watch_widget=True, online=online)
        row = self.registry._entries[registration_id]
        frame = result["passive_session"]
        require((frame.get("schema_version"), frame.get("scope")) in {
            (1, "paired_watch_widget_v1"), (2, "paired_watch_widget_v2")}
            and row.metadata["consent"]["locked_display"], "surface_read_withdrawn", 403)
        active = row.admission.active_session()
        require(active is not None, "surface_read_withdrawn", 403)
        images = self.hass.data.get("djconnect", {}).get("session_images")
        artwork = frame["artwork"]
        image = None
        if artwork and images is not None and not images.closed:
            descriptor = artwork[0]
            for key, asset in images.assets.items():
                if (key[:2] == (active.owner_profile_id, active.session_id)
                        and not asset["historical"] and asset["asset_id"] == descriptor["asset_id"]
                        and asset["projection"]["artwork"]["media_revision"] == descriptor["media_revision"]
                        and asset["deadline"] > time.monotonic() and asset["authority"]()):
                    body = asset["body"]
                    if type(body) is bytes and 0 < len(body) <= 24_000 and asset["mime"] in {"image/jpeg", "image/png"}:
                        image = base64.b64encode(body).decode("ascii")
                    break
        require(row.live(self.registry.journal.now_ms()), "surface_read_withdrawn", 403)
        if artwork and image is None:
            from .passive_session import digest, status
            frame = {**frame, "artwork": [], "artwork_status": status("asset_not_supported")}
            frame["revision"] = digest({key: value for key, value in frame.items() if key not in {"as_of", "revision"}})
        return {**result, "passive_session": frame, "artwork_b64": image}

    def read_online_widget(self, registration_id, credential):
        row = self.registry._entries.get(registration_id)
        if row is not None and row.metadata["platform"] == "watchos":
            return self.read_watch_widget(registration_id, credential, online=True)
        return self.registry.read(registration_id, credential, online=True)

    def read_widget_cover(self, registration_id, credential, cover_authorization=None):
        """Explicit widget rendering route, plus separate exact-asset redemption."""
        result = self.registry.read(registration_id, credential, online=True)
        row = self.registry._entries[registration_id]
        project = row.admission.widget_cover_projection
        require(row.metadata["platform"] in WIDGET_COVER_PLATFORMS and project is not None,
                "widget_cover_not_supported", 404)
        frame = project()
        cover, body = self._current_widget_cover(row, frame)
        require(row.live(self.registry.journal.now_ms()), "surface_read_withdrawn", 403)
        if cover is None:
            require(cover_authorization is None, "widget_cover_unavailable", 404)
            return {**result, "cover": None, "cover_authorization": None}
        authorization = hmac.new(self._widget_cover_key,
            canonical({"registration": row.coordinate(), "session_id": frame["session_id"],
                       "binding_id": frame["binding_id"], "generation": frame["generation"],
                       "cover": cover}).encode(), "sha256").hexdigest()
        if cover_authorization is not None:
            require(hmac.compare_digest(cover_authorization, authorization), "widget_cover_unavailable", 404)
            return {"success": True, "contract_version": 1,
                    "cover_authorization": authorization, "image_b64": base64.b64encode(body).decode("ascii")}
        descriptor = {**cover, "image_path": "/api/djconnect/v1/push/surface/widget/read-cover-v1"}
        return {**result, "cover": descriptor, "cover_authorization": authorization}

    def _current_widget_cover(self, row, frame):
        if frame.get("schema_version") != 4 or frame.get("state") != "active":
            return None, None
        cover = next((value for value in frame["artwork"] if value["slot"] == "now_playing"), None)
        images = self.hass.data.get("djconnect", {}).get("session_images")
        active = row.admission.active_session() if row.admission.active_session is not None else None
        if (cover is None or images is None or images.closed or active is None
                or active.session_id != row.admission.session_id):
            return None, None
        for key, asset in images.assets.items():
            if (key[:2] != (active.owner_profile_id, row.admission.session_id)
                    or asset["historical"] or asset["asset_id"] != cover["asset_id"]
                    or asset["projection"]["artwork"]["media_revision"] != cover["media_revision"]):
                continue
            body = asset["body"]
            if (asset["authority"]() and asset["deadline"] > time.monotonic()
                    and asset["mime"] in {"image/jpeg", "image/png"}
                    and type(body) is bytes and 0 < len(body) <= MAX_WIDGET_COVER_BYTES):
                return cover, body
        return None, None

    def widget_signal_frame(self, row):
        if row.retained_read is not None:
            try:
                return self.registry.retained_projection(row)
            except SurfacePushError:
                row.retained_read = None
        frame = row.current_projection()
        project = getattr(row.admission, "widget_cover_projection", None)
        if row.online_widget and row.metadata["platform"] in WIDGET_COVER_PLATFORMS and project is not None:
            cover, _ = self._current_widget_cover(row, project())
            if cover is not None:
                return {**frame, "artwork": [cover]}
        return frame

    def _context_runtime(self, payload, headers):
        from .request_auth import resolve_runtime, authorize_runtime_device_request
        identity = {key: payload[key] for key in ("device_id", "client_type")}
        runtime = resolve_runtime(self.hass, identity["device_id"], headers)
        require(runtime is not None and authorize_runtime_device_request(runtime, headers, **identity),
            "unauthorized", 401)
        return runtime

    def preauthorize_context(self, payload, headers):
        """Synchronous paired check before any bounded context reservation."""
        return self._context_runtime(payload, headers)

    async def admission(self, payload, headers, *, observer=False):
        """Original paired/source/Session/issuer snapshot BEFORE async resolution."""
        from .const import DOMAIN
        from .domain.storage import STORE_KEY
        from .hybrid_service import PairedAuthority
        from .forecast_imagery import artist_authority
        from .passive_session import SurfaceGrant, projection
        from .surface_push_purpose import SurfacePurposeCredential
        identity = {key:payload[key] for key in ("device_id","client_type")}
        runtime = self._context_runtime(payload, headers)
        data = self.hass.data.get(DOMAIN,{})
        storage = data.get(STORE_KEY)
        require(not self.closed and data.get("surface_push_service") is self and storage is not None,
            "surface_unavailable",503)
        try:
            profile = storage.resolver().resolve_bound_device(identity["device_id"])
            active = self.manager.current_active(profile.profile_id)
        except Exception:
            raise SurfacePushError("surface_not_allowed",403) from None
        require(active is not None and active.session_id==payload["session_id"],
            "active_session_not_found",404)
        entry = runtime.entry
        from .surface_widget_adoption import widget_entry_current
        original = (storage.authority_revision, entry.modified_at, active.broadcast)
        original_pair = getattr(runtime, "surface_pair_registration", None)
        purposes = tuple(self._purposes.values())
        source_guard = artist_authority(self.hass,runtime,owner_profile_id=profile.profile_id,
            expected_source=self.manager._history_source_contexts.get(active.session_id,{}))
        authority = await PairedAuthority.resolve(self.hass,identity,headers)
        authority.validate_now()
        if observer and observer_cancelled():
            raise asyncio.CancelledError
        purpose = self._purposes.get((authority.owner,authority.device,authority.binding,active.session_id))
        require(type(purpose) is SurfacePurposeCredential and any(purpose is p for p in purposes),
            "surface_purpose_unavailable",503)
        watch = identity["client_type"] == "watchos"
        grant_key = (entry.entry_id, "watch_widget")
        watch_grant = active.broadcast.passive_grants.get(grant_key) if watch else None
        if watch:
            policy = json.loads(purpose.policy_json)
            require(policy["platform"] == "watchos" and policy["token_role"] == "widget"
                and policy["target"] == {"app_bundle_id": "dev.djconnect.ios.watch",
                    "extension_bundle_id": "dev.djconnect.ios.watch.complications",
                    "widget_kind": "DJConnectComplication"}
                and watch_grant is not None and watch_grant.projection_version in (1, 2)
                and watch_grant.locked_display and watch_grant.authority(),
                "surface_watch_consent_required", 403)
        withdrawn = False
        loss = WidgetAdmissionLoss()
        def current():
            nonlocal withdrawn
            reason = "session_lookup"
            try:
                latest = self.manager.current_active(profile.profile_id)
                reason = "service"
                if withdrawn or self.closed or data.get("surface_push_service") is not self:
                    raise PermissionError
                reason = "manager"
                if data.get("session_runtime_manager") is not self.manager:
                    raise PermissionError
                reason = "profile_store"
                if data.get(STORE_KEY) is not storage or storage.authority_revision != original[0]:
                    raise PermissionError
                reason = "entry_lineage"
                if not widget_entry_current(runtime, original[1], original_pair):
                    raise PermissionError
                reason = "session"
                if latest is None or latest.session_id != active.session_id:
                    raise PermissionError
                reason = "broadcast"
                if latest.broadcast is not original[2] or latest.runtime_state.value != "active":
                    raise PermissionError
                reason = "source"
                if not source_guard():
                    raise PermissionError
                reason = "watch_grant"
                if watch and (latest.broadcast.passive_grants.get(grant_key) is not watch_grant
                              or not watch_grant.authority()):
                    raise PermissionError
                reason = "purpose_replaced"
                if self._purposes.get((authority.owner,authority.device,authority.binding,active.session_id)) is not purpose:
                    raise PermissionError
                reason = "paired_authority"
                authority.validate_now()
                return True
            except Exception:
                if not withdrawn:
                    loss.reason = reason
                withdrawn = True
                purpose.withdraw()
                return False
        metadata = payload.get("consent") or {}
        grant = SurfaceGrant(purpose.capability_id,authority.binding,purpose.delegation_id,entry.entry_id,
            "widget",metadata.get("locked_display",False),current,2)
        def frame():
            latest = self.manager.current_active(profile.profile_id)
            require(current() and latest is not None,"surface_read_withdrawn",403)
            if watch:
                result = projection(latest, watch_grant, registry=data.get("session_images"), owner=profile.profile_id)
            else:
                result = projection(latest, grant, registry=None, owner=profile.profile_id)
                # No ordinary image route/app bearer is exported to extensions.
                result["artwork"] = []
            require(current(),"surface_read_withdrawn",403)
            return result
        online_widget_projection = None if watch else _online_retained_widget_frame(
            active, entry.entry_id, lambda: self.manager.current_active(profile.profile_id),
            current, frame, projection, metadata.get("locked_display") is True,
            images=lambda: data.get("session_images"), owner=profile.profile_id)
        widget_cover_projection = None if watch else lambda: online_widget_projection(with_cover=True)
        result = SurfaceAdmission(authority.owner,authority.device,authority.binding,
            active.session_id,current,frame,purpose=purpose,runtime=runtime,broadcast=active.broadcast,
            active_session=lambda: self.manager.current_active(profile.profile_id),
            online_widget_projection=online_widget_projection, widget_cover_projection=widget_cover_projection,
            widget_loss=loss)
        result.validate()
        return result

    def begin_widget_end(self, owner, session_id):
        import hashlib
        owner_binding = hashlib.sha256(owner.encode()).hexdigest()
        targets = self.registry.begin_widget_end(owner_binding, session_id)
        self._withdraw_session_surfaces(owner_binding, session_id,
                                        keep_purposes=tuple(admission.purpose for admission, _, _ in targets))
        return targets

    async def signal_widget_end(self, targets):
        async def send(target):
            admission, coordinate, operation = target
            await self.registry.signal_widget(
                admission, coordinate, operation_id=operation, terminal=True,
            )

        # A best-effort reload must not hold up committed Session teardown.
        with suppress(TimeoutError):
            async with asyncio.timeout(4):
                await asyncio.gather(*(send(target) for target in targets), return_exceptions=True)

    def _withdraw_session_surfaces(self, owner_binding, session_id, *, keep_purposes=()):
        def keep(purpose):
            return any(purpose is retained for retained in keep_purposes)

        self.contexts.invalidate(owner_binding, session_id)
        self._widget_adoptions.invalidate(owner_binding, session_id, keep_purposes=keep_purposes)
        for key, purpose in tuple(self._purposes.items()):
            if key[0] == owner_binding and key[3] == session_id and not keep(purpose):
                purpose.withdraw()
                self._purposes.pop(key, None)
        for row in self.registry._entries.values():
            if (row.admission.owner == owner_binding and row.admission.session_id == session_id
                    and not keep(row.admission.purpose)):
                row.admission.purpose.withdraw()
                row.phase, row.read_secret = "withdrawn", ""
                row.retained_read = None
        self.collect_signals()

    def invalidate_session(self, owner, session_id):
        """Close the final signaling window and discard the original credentials."""
        import hashlib
        self._withdraw_session_surfaces(hashlib.sha256(owner.encode()).hexdigest(), session_id)
        self.registry.ending_sessions.discard(session_id)

    def invalidate_entry(self, entry_id):
        """Entry unload conservatively withdraws all process-local surfaces.

        Do this synchronously before platform-unload awaits. A failed unload
        must not silently rearm a previously withdrawn background grant.
        """
        self.contexts.invalidate()
        self._widget_adoptions.invalidate()
        for purpose in self._purposes.values():
            purpose.withdraw()
        self._purposes.clear()
        for row in self.registry._entries.values():
            row.phase,row.read_secret = "withdrawn",""
            row.retained_read = None
        self.collect_signals()

    async def close(self, _event=None):
        if self.closed:
            return
        self.closed = True
        self.contexts.invalidate()
        self._widget_adoptions.invalidate()
        if getattr(self.manager,"_surface_push_service",None) is self:
            self.manager._surface_push_service = None
        if self._unsubscribe_stop is not None:
            remove,self._unsubscribe_stop = self._unsubscribe_stop,None
            if _event is None:
                remove()
        for purpose in self._purposes.values():
            purpose.withdraw()
        self._purposes.clear()
        for signals in tuple(self._signals.values()):
            signals.stop()
        self._signals.clear()
        await self.registry.close()
        tasks = tuple(task for task in self._tasks if task is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            with suppress(asyncio.CancelledError):
                await asyncio.gather(*tasks,return_exceptions=True)
        self._tasks.clear()


def start_surface_service(hass):
    from .const import DOMAIN
    from .persistence import persistence_service
    from .session_runtime import session_runtime_manager
    data = hass.data[DOMAIN]
    if "surface_push_service" in data:
        return
    service = SurfacePushService(hass,session_runtime_manager(hass),persistence_service(hass))
    data["surface_push_service"] = service
    service._unsubscribe_stop = hass.bus.async_listen_once("homeassistant_stop",service.close)


async def close_surface_service(hass):
    from .const import DOMAIN
    service = hass.data.get(DOMAIN,{}).pop("surface_push_service",None)
    if service is not None:
        await service.close()


def now_ms():
    return int(time.time()*1000)
