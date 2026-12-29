"""Installation-owned Canvas lifecycle, original operations and bounded assets."""
from __future__ import annotations
import asyncio
from collections import Counter, deque
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import logging
from pathlib import Path
import re
import secrets
import time

from .music_canvas import (
    Cadence, CanvasError, apply_update, digest, ensure_asset_origin, finish_forget, need, profile, reserve_forget,
    screen_cadence,
    screen_matte_size, screen_presentation,
)
from .persistence import persistence_service
from .persistence.music_canvas import CanvasRepository
from . import music_canvas_adapters as adapters
from . import music_canvas_render as render

KEY = "music_canvas"
_LOGGER = logging.getLogger(__name__)
# Allow the image provider's 120-second deadline plus polling and composition time.
PREPARE_AHEAD_SECONDS = 150
PREPARED_LIFETIME_SECONDS = 180
MAX_PREPARED_BYTES = 64 * 1024 * 1024
MAX_PREPARED_ENTRIES = 128
MAX_PARALLEL_GENERATIONS = 3


@dataclass(frozen=True)
class UpcomingArtwork:
    item_id: str
    title: str
    target_name: str
    current_item_id: str

    def matches(self, playback):
        return (self.item_id, self.title, self.target_name) == (
            playback.item_id, playback.title, playback.target_name)


@dataclass(frozen=True)
class PreparedArtwork:
    expires: float
    raw: bytes = b""
    image: bytes = b""


@dataclass(frozen=True)
class ArtworkReplacement:
    operation_id: str
    session_id: str
    epoch: int
    preview: str | None
    source_image: str | None


class CanvasEffects:
    """Allow screen effects in parallel and give installation-wide changes exclusive access."""

    def __init__(self):
        self.changed = asyncio.Condition()
        self.targets = set()
        self.exclusive = False
        self.waiting_exclusive = 0

    def locked(self):
        return self.exclusive or bool(self.targets)

    async def __aenter__(self):
        async with self.changed:
            self.waiting_exclusive += 1
            try:
                await self.changed.wait_for(lambda: not self.locked())
                self.exclusive = True
            finally:
                self.waiting_exclusive -= 1
                self.changed.notify_all()

    async def __aexit__(self, *_):
        async with self.changed:
            self.exclusive = False
            self.changed.notify_all()

    @asynccontextmanager
    async def for_target(self, target, *, wait=True, busy_reason=None):
        async with self.changed:
            def available():
                return not self.exclusive and not self.waiting_exclusive and target not in self.targets

            need(wait or available(), busy_reason or "canvas_preview_unavailable", 409 if busy_reason else 404)
            await self.changed.wait_for(available)
            self.targets.add(target)
        try:
            yield
        finally:
            async with self.changed:
                self.targets.remove(target)
                self.changed.notify_all()


class CanvasRuntime:
    def __init__(self, hass):
        self.hass = hass
        self.repository = CanvasRepository(persistence_service(hass))
        self.lock = asyncio.Lock()
        self.effect_lock = CanvasEffects()
        self.asset_lock = asyncio.Lock()
        self.cadence = Cadence()
        self.jobs = {}
        self.playback_wakeups = {}
        self.pending_playback = set()
        self.prepared = {}
        self.preparing = {}
        self.refreshes = {}
        self.screen_setting_revisions = {}
        self.replacements = {}
        self.awaiting_artwork_previews = {}
        self.states = {}
        self.leases = {}
        self.claims = {}
        self.revisions = {}
        self.generation_lock = asyncio.Lock()
        self.inflight_files = Counter()
        self.next_probe = {}
        self.generation_attempts = deque()
        self.management_operations = set()
        self.stopped = False
        self.unsubscribe = lambda: None
        self.last_discovery = 0
        self.asset_root = Path(hass.config.path(".storage", "djconnect_music_canvas"))

    async def start(self):
        from homeassistant.helpers.event import async_track_time_interval
        from homeassistant.const import EVENT_HOMEASSISTANT_STOP
        self.unsubscribe = async_track_time_interval(self.hass, self.tick, timedelta(seconds=5))
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.stop)

    def stop(self, _event=None):
        self.stopped = True
        self.unsubscribe()
        for task in (*self.jobs.values(), *self.refreshes.values(), *self.playback_wakeups.values()):
            task.cancel()
        self.leases.clear()
        self.prepared.clear()
        self.awaiting_artwork_previews.clear()

    async def shutdown(self):
        """Drain work before its persistence owner is closed on final unload."""
        self.stop()
        await asyncio.gather(*self.jobs.values(), *self.refreshes.values(),
                             *self.playback_wakeups.values(), return_exceptions=True)
        async with self.lock, self.effect_lock:
            pass

    async def snapshot(self, owner, authorize):
        state = await self.repository.read(authorize)
        need(authorize(), "unauthorized", 401)
        result = profile(state, owner)
        selected = set(result["preferences"]["selected_targets"])
        devices = []
        manager = self.hass.data.get("djconnect", {}).get("session_runtime_manager")
        active = manager.current_active(owner) if manager else None
        samsung_targets = [key for key, device in state["devices"].items()
                           if key in selected and self.samsung_preview_ready(owner, key, device)]
        preview_checks = await asyncio.gather(
            *(self.samsung_preview_offer(owner, target, authorize) for target in samsung_targets))
        samsung_offers = dict(zip(samsung_targets, preview_checks, strict=True))
        need(authorize(), "unauthorized", 401)
        for key, device in state["devices"].items():
            observed = device["state"]
            if key in selected:
                if not result["preferences"]["enabled"]:
                    observed = "disabled"
                elif active is None:
                    observed = "waiting_music"
                elif self.claims.get(key, owner) != owner:
                    observed = "busy"
                else:
                    observed = self.states.get(key, device["state"])
            preview = (device.get("preview") if key in selected and device.get("preview_owner") == owner
                       and not device.get("forgetting") else None)
            last_confirmed_revision = None
            if device["adapter"] == "samsung":
                preview_available, artwork_revision, last_confirmed_revision = samsung_offers.get(key, (False, None, None))
            else:
                preview_available = bool(preview)
                artwork_revision = device.get("artwork_preview_revision") if preview else None
            devices.append({
                "id": key, "name": device["name"], "adapter": device["adapter"],
                "state": observed,
                "screen": device["screen"], "remote_cleanup": device["adapter"] == "samsung"
                    and device.get("cleanup_supported") is True,
                "artwork_request_pending": self.artwork_pending(owner, key),
                "artwork_preview_revision": artwork_revision,
                "can_request_artwork": self.artwork_request_allowed(owner, key, device, result["preferences"], active),
                "preview_available": preview_available,
                **({"last_confirmed_preview_revision": last_confirmed_revision} if last_confirmed_revision else {}),
                "preview_revision": digest([owner, key, preview]) if preview and device["adapter"] != "samsung" else None,
                "shared_profiles": sum(key in x["preferences"]["selected_targets"] for x in state["profiles"].values()),
                "forgetting": device.get("forgetting") is True,
            })
        return {**result, "targets": devices, "image_generation_available": render.generation_available(self.hass),
                "per_screen_composition_and_cadence": True, "manual_artwork_refresh": True,
                "per_screen_matte_size": True, "frame_matching_matte": True}

    async def update(self, owner, binding, data, authorize):
        async with self.lock, self.effect_lock:
            def apply(state):
                before = profile(state, owner)
                result = apply_update(state, owner, binding, data, time.time())
                changed = profile(state, owner)["revision"] != before["revision"]
                affected = set()
                if changed:
                    old, new = before["preferences"], result["preferences"]
                    for target in new["selected_targets"]:
                        if target not in old["selected_targets"] or not old["enabled"]:
                            affected.add(target)
                            device = state["devices"][target]
                            if (new["enabled"] and device["adapter"] == "samsung"
                                    and self.claims.get(target, owner) == owner):
                                # A fresh check explicitly takes control of this screen.
                                device.update(manual_takeover=False, last_selected_content=None)
                                device.pop("unconfirmed_upload", None)
                                device.pop("recovered_preview_owner", None)
                            continue
                        device = state["devices"][target]
                        old_style = screen_presentation(old, target, device)
                        new_style = screen_presentation(new, target, device)
                        if (old_style != new_style
                                or screen_matte_size(old, target, old_style[1]) != screen_matte_size(new, target, new_style[1])
                                or screen_cadence(old, target) != screen_cadence(new, target)):
                            affected.add(target)
                return result, changed, affected

            result, changed, affected = await self.repository.mutate(apply, authorize)
            if not changed:
                return result
            self.revisions[owner] = result["revision"]
            self.discard_prepared(owner)
            revisions = self.screen_setting_revisions.setdefault(owner, {})
            for target in revisions.keys() - set(result["preferences"]["selected_targets"]):
                revisions.pop(target)
            for target in affected:
                revisions[target] = result["revision"]
                # An in-progress manual request follows the newest settings.
                # Keep it locked until the replacement with those settings is read.
                key = (owner, target)
                waiting = self.awaiting_artwork_previews.pop(key, None)
                if waiting:
                    self.replacements[key] = waiting
                if self.claims.get(target, owner) == owner:
                    self.next_probe.pop(target, None)
            for target, claimant in tuple(self.claims.items()):
                if claimant == owner:
                    self.revoke(target)
            # Revisions fence in-flight work immediately; no execute retry.
            task = self.jobs.get(owner)
            if task and not task.done() and not task.cancelling():
                task.cancel()
            if affected and result["preferences"]["enabled"]:
                self.schedule_refresh(owner)
            return result

    def artwork_pending(self, owner, target):
        key = (owner, target)
        return key in self.replacements or key in self.awaiting_artwork_previews

    def artwork_request_allowed(self, owner, target, device, preferences, active):
        sample = active.broadcast.passive_observation if active else None
        return bool(not self.stopped and sample and time.monotonic() - sample[0] <= 30
                    and sample[2].state == "playing" and preferences["enabled"]
                    and target in preferences["selected_targets"] and device["state"] == "ready"
                    and not any(device.get(flag) for flag in ("forgetting", "manual_takeover", "upload_pending"))
                    and not self.artwork_pending(owner, target)
                    and self.claims.get(target, owner) == owner)

    async def request_artwork(self, owner, binding, data, authorize):
        target = data["target_id"]
        key = digest([owner, binding, data["operation_id"]])
        fingerprint = digest(["new_artwork", data])
        manager = self.hass.data.get("djconnect", {}).get("session_runtime_manager")
        async with self.lock, self.effect_lock:
            active = manager.current_active(owner) if manager else None

            def reserve(state):
                now = time.time()
                state["operations"] = {k: v for k, v in state["operations"].items() if v["expires"] > now}
                previous = state["operations"].get(key)
                if previous:
                    need(previous["digest"] == fingerprint, "canvas_operation_conflict", 409)
                    return previous["result"], None
                need(len(state["operations"]) < 256, "canvas_receipts_full", 503)
                current = profile(state, owner)
                need(current["revision"] == data["expected_revision"], "canvas_revision_conflict", 409)
                device = state["devices"].get(target)
                need(device and self.artwork_request_allowed(owner, target, device, current["preferences"], active)
                     and self.registry_art_current(device), "canvas_target_unavailable", 409)
                need(render.generation_available(self.hass), "canvas_image_provider_required", 503)
                owns_preview = device.get("preview_owner") == owner
                replacement = ArtworkReplacement(data["operation_id"], active.session_id, device["epoch"],
                    device.get("preview") if owns_preview else None, device.get("source_image") if owns_preview else None)
                receipt = {"state": "confirmed", "operation_id": data["operation_id"], "revision": current["revision"]}
                state["operations"][key] = dict(owner=owner, digest=fingerprint, result=receipt, expires=now+86400)
                return receipt, replacement

            result, replacement = await self.repository.mutate(reserve, authorize)
            if replacement is not None:
                self.replacements[owner, target] = replacement
                self.leases = {k: v for k, v in self.leases.items() if v["target"] != target or v["owner"] != owner}
                self.next_probe.pop(target, None)
                self.states[target] = "preparing"
                self.schedule_refresh(owner)
            return result

    async def operation(self, owner, binding, operation, authorize):
        state = await self.repository.read(authorize)
        row = state["operations"].get(digest([owner, binding, operation]))
        need(row is not None and row["expires"] > time.time(), "canvas_operation_not_found", 404)
        result = deepcopy(row["result"])
        if result.get("state") == "pending" and digest([owner, binding, operation]) not in self.management_operations:
            result["state"] = "unknown"
        return result

    async def manage(self, kind, owner, binding, data, authorize, *, switchbot_metadata_only=False):
        """Reserve durably before a physical effect; unknown is never replayed."""
        key = digest([owner, binding, data["operation_id"]])
        fingerprint = digest([kind, data])
        target = data["target_id"]
        # The native SwitchBot form changes this frame's metadata only. It
        # must not wait behind an unrelated TV network effect.
        guard = self.effect_lock.for_target(
            target, wait=False, busy_reason="canvas_ha_switchbot_setup_busy"
        ) if switchbot_metadata_only else self.effect_lock
        async with guard:
            def reserve(state):
                state["operations"] = {k: v for k, v in state["operations"].items() if v["expires"] > time.time()}
                prior = state["operations"].get(key)
                if prior:
                    need(prior["digest"] == fingerprint, "canvas_operation_conflict", 409)
                    return (False, prior["result"], None)
                need(len(state["operations"]) < 256, "canvas_receipts_full", 503)
                device = state["devices"].get(data["target_id"])
                need(device is not None, "canvas_target_unavailable", 404)
                if switchbot_metadata_only:
                    need(kind == "setup" and device["adapter"] == "switchbot"
                         and not data.get("recover_pending_upload"), "canvas_target_unavailable", 404)
                need(not device.get("forgetting") or (
                    kind == "forget" and data["allow_remaining_art"]), "canvas_target_forgetting", 409)
                if kind == "forget":
                    reserve_forget(state, data["target_id"])
                else:
                    device["epoch"] += 1
                receipt = {"state": "pending", "operation_id": data["operation_id"]}
                state["operations"][key] = dict(owner=owner, digest=fingerprint, result=receipt, expires=time.time()+86400)
                return (True, receipt, deepcopy(device))
            reserved, receipt, device = await self.repository.mutate(reserve, authorize)
            if not reserved:
                return receipt
            self.management_operations.add(key)
            try:
                self.revoke(target)
                outcome = {"state": "confirmed", "operation_id": data["operation_id"]}
                updates = {}
                try:
                    need(authorize(), "unauthorized", 401)
                    if kind == "setup" and data.get("recover_pending_upload") is True:
                        need(device["state"] == "ready" and device.get("upload_pending")
                             and not device.get("manual_takeover"), "canvas_ha_samsung_setup_incomplete", 409)
                        pairing = {**device, "art_registry_entry_id": data["art_registry_entry_id"]}
                        need(self.registry_art_current(pairing), "canvas_target_unavailable", 404)
                        import functools
                        async with asyncio.timeout(20):
                            observation = await self.protocol(
                                functools.partial(adapters.samsung_action, pairing, "observe"))
                        need(isinstance(observation["current"], dict), "canvas_ha_samsung_setup_incomplete", 409)
                        updates["upload_pending"] = False
                        outcome["previous_upload_unverified"] = True
                    elif kind == "setup":
                        screen = data["screen"]
                        # The setup only supplies unknown fields, never overwrites observed hardware.
                        need(not (set(screen) & set(device["screen"])), "canvas_screen_already_known", 409)
                        updates["screen"] = {**device["screen"], **screen}
                        need({"width", "height", "orientation"} <= set(updates["screen"]),
                             "canvas_screen_setup_required", 409)
                        updates["screen"]["provenance"] = "explicit_setup"
                        width, height = updates["screen"]["width"], updates["screen"]["height"]
                        need(width*height <= 34_000_000, "canvas_screen_invalid", 409)
                        if ((updates["screen"]["orientation"] == "portrait") != (height >= width)):
                            updates["screen"]["width"], updates["screen"]["height"] = height, width
                        if device["adapter"] == "samsung" and not device.get("token"):
                            pairing = {**device}
                            if entry_id := data.get("art_registry_entry_id"):
                                pairing["art_registry_entry_id"] = entry_id
                            need(self.registry_art_current(pairing), "canvas_target_unavailable", 404)
                            async with asyncio.timeout(20):
                                import functools
                                updates.update(await self.protocol(functools.partial(adapters.samsung_action, pairing, "pair")))
                        updates["state"] = "ready"
                        updates["manual_takeover"] = False
                        updates["last_selected_content"] = None
                        updates["unconfirmed_upload"] = None
                        updates["recovered_preview_owner"] = None
                        if device["adapter"] == "switchbot" and "switchbot_replace_oldest" in data:
                            updates["switchbot_replace_oldest"] = data["switchbot_replace_oldest"]
                    else:
                        remaining = False
                        if data["cleanup_remote"]:
                            need(device["adapter"] == "samsung" and device.get("cleanup_supported") is True,
                                 "canvas_cleanup_unsupported", 409)
                            for content_id in device["owned_content"]:
                                need(authorize(), "unauthorized", 401)
                                need(self.registry_art_current(device), "canvas_target_unavailable", 404)
                                import functools
                                try:
                                    async with asyncio.timeout(20):
                                        result = await self.protocol(functools.partial(
                                            adapters.samsung_action, device, "cleanup", content_id=content_id))
                                    remaining |= not result["deleted"]
                                except Exception:
                                    remaining = True
                        if remaining and not data["allow_remaining_art"]:
                            outcome = {**outcome, "state": "cleanup_failed", "remaining_art": True}
                        else:
                            outcome["remaining_art"] = (remaining or bool(device.get("upload_pending"))
                                or bool(device["owned_content"]) and not data["cleanup_remote"])
                            outcome["tv_authorization_revoked"] = False
                except Exception as exc:
                    outcome = {**outcome, "state": "unknown" if not isinstance(exc, CanvasError) else "rejected",
                               "error": exc.code if isinstance(exc, CanvasError) else "canvas_device_unavailable"}

                def commit(state):
                    current = state["devices"].get(target)
                    if not current or current["epoch"] != device["epoch"]:
                        raise CanvasError("canvas_context_changed", 409)
                    if kind == "forget" and outcome["state"] == "confirmed":
                        finish_forget(state, target)
                    elif kind == "forget":
                        current["forgetting"] = False
                    elif outcome["state"] == "confirmed":
                        if switchbot_metadata_only and "asset_origin" in data:
                            try:
                                ensure_asset_origin(state, data["asset_origin"])
                            except CanvasError as error:
                                receipt = {**outcome, "state": "rejected", "error": error.code}
                                state["operations"][key]["result"] = receipt
                                return receipt
                        current.update(updates)
                    state["operations"][key]["result"] = outcome
                    return outcome
                result = await self.repository.mutate(commit, authorize)
                if not switchbot_metadata_only:
                    await self.cleanup_assets()
                return result
            finally:
                self.management_operations.discard(key)

    def revoke(self, target):
        self.states.pop(target, None)
        self.claims.pop(target, None)
        self.leases = {k: v for k, v in self.leases.items() if v["target"] != target}

    def registry_art_current(self, device):
        entry_id = device.get("art_registry_entry_id")
        if not entry_id:
            return True
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != "samsungtv":
            return False
        target = adapters.samsung_entry_target(entry)
        return target is not None and all(target[key] == device.get(key) for key in ("id", "host", "stable_identity"))

    async def purge_owner(self, owner):
        async with self.lock, self.effect_lock:
            self.revisions[owner] = -1
            self.discard_prepared(owner)
            self.pending_playback.discard(owner)
            self.screen_setting_revisions.pop(owner, None)
            self.replacements = {key: item for key, item in self.replacements.items() if key[0] != owner}
            self.awaiting_artwork_previews = {key: item for key, item in self.awaiting_artwork_previews.items()
                                              if key[0] != owner}
            task = self.jobs.get(owner)
            if task:
                task.cancel()
            self.jobs.pop(owner, None)
            for target, claimant in tuple(self.claims.items()):
                if claimant == owner:
                    self.revoke(target)
            def purge(state):
                state["profiles"].pop(owner, None)
                state["operations"] = {k: v for k, v in state["operations"].items() if v.get("owner") != owner}
                for device in state["devices"].values():
                    if device.get("preview_owner") == owner:
                        for key in ("preview", "preview_owner", "preview_content_id", "artwork_preview_revision", "source_image", "source_context", "preview_matte_size", "presentation", "provenance"):
                            device.pop(key, None)
            await self.repository.mutate(purge, lambda: not self.stopped)
            await self.cleanup_assets()

    def samsung_preview_ready(self, owner, target, device):
        return (not self.stopped and device["adapter"] == "samsung" and device["state"] == "ready"
                and not device.get("forgetting") and not device.get("upload_pending")
                and bool(device.get("token") or (device.get("art_registry_entry_id") and device.get("art_tls_peer_sha256")))
                and self.claims.get(target, owner) == owner and self.registry_art_current(device))

    async def samsung_preview_offer(self, owner, target, authorize):
        """Offer only artwork the preview route can read for this owner."""
        try:
            return await self.samsung_preview(owner, target, authorize, probe=True)
        except CanvasError:
            return False, None, None

    async def samsung_preview(self, owner, target, authorize, *, revision=None, last_confirmed_revision=None, probe=False):
        from functools import partial

        # Yield to upload/setup/forget rather than queuing a background TV read.
        async with self.effect_lock.for_target(target, wait=False):
            state = await self.repository.read(authorize)
            device = state["devices"].get(target)
            need(device and target in profile(state, owner)["preferences"]["selected_targets"]
                 and self.samsung_preview_ready(owner, target, device), "canvas_preview_unavailable", 404)
            need(authorize(), "unauthorized", 401)
            waiting = self.awaiting_artwork_previews.get((owner, target))
            expected_revision = self.require_artwork_preview(device, owner, waiting, revision)
            preview_id, preview_file = None, None
            confirmed = device.get("last_selected_content")
            recovered_owner = device.get("recovered_preview_owner")
            if not expected_revision and recovered_owner == owner and confirmed in device["owned_content"]:
                # The TV confirmed this upload without a matching cached file.
                preview_id = confirmed
            elif device.get("preview_owner") == owner:
                preview_id = device.get("preview_content_id")
                if preview_id and device.get("preview"):
                    preview_file = self.asset_root / device["preview"]
                elif recovered_owner is None and device["owned_content"] == [confirmed]:
                    # Legacy confirmed upload without a local file bound to its ID.
                    preview_id = confirmed
            last_confirmed_id = None
            if (not expected_revision and (probe or last_confirmed_revision is not None)
                    and confirmed and preview_id == confirmed and confirmed in device["owned_content"]):
                last_confirmed_id = confirmed
            offer_revision = (digest([owner, target, device["epoch"], last_confirmed_id])
                              if last_confirmed_id is not None else None)
            if last_confirmed_revision is not None:
                need(last_confirmed_revision == offer_revision, "canvas_preview_unavailable", 404)
            fallback = {"last_confirmed_id": last_confirmed_id} if last_confirmed_id is not None else {}
            try:
                async with asyncio.timeout(15):
                    action = "preview_available" if probe else "preview"
                    result = await self.protocol(partial(adapters.samsung_action, device, action,
                                                 content_id=preview_id, preview_file=preview_file,
                                                 require_current=expected_revision is not None, **fallback))
            except Exception as exc:
                if isinstance(exc, CanvasError):
                    raise
                raise CanvasError("canvas_preview_unavailable", 404) from None
            need(authorize() and self.samsung_preview_ready(owner, target, device),
                 "canvas_preview_unavailable", 404)
            if probe:
                if result.get("last_confirmed"):
                    return True, None, offer_revision
                # Manual art stays available without carrying a revision for an
                # unrelated cached upload. Use this same locked observation for both fields.
                revision = (device.get("artwork_preview_revision")
                            if preview_file is not None and result["matches_owned_preview"] else None)
                return True, revision, None
            if last_confirmed_revision is not None:
                need(result.get("last_confirmed") is True, "canvas_preview_unavailable", 404)
            if waiting and expected_revision:
                if device.get("last_selected_content") != preview_id:
                    def confirm(state):
                        row = state["devices"].get(target)
                        need(row and row["epoch"] == device["epoch"]
                             and row.get("artwork_preview_revision") == expected_revision,
                             "canvas_preview_unavailable", 404)
                        row["last_selected_content"] = preview_id
                        row.pop("unconfirmed_upload", None)
                        row.pop("recovered_preview_owner", None)

                    await self.repository.mutate(confirm, authorize)
                self.states[target] = "displayed"
                self.complete_artwork_preview(owner, target, waiting)
            return result["image"]

    @staticmethod
    def require_artwork_preview(device, owner, waiting, revision):
        expected = revision or (device.get("artwork_preview_revision") if waiting else None)
        if waiting or expected:
            need(expected and device.get("preview_owner") == owner
                 and device.get("artwork_preview_revision") == expected
                 and (device["adapter"] != "samsung" or device.get("preview_content_id")),
                 "canvas_preview_unavailable", 404)
        return expected

    def complete_artwork_preview(self, owner, target, waiting):
        key = (owner, target)
        if waiting and self.awaiting_artwork_previews.get(key) is waiting:
            self.awaiting_artwork_previews.pop(key)

    async def preview(self, owner, target, authorize, *, revision=None, last_confirmed_revision=None):
        state = await self.repository.read(authorize)
        need(target in profile(state, owner)["preferences"]["selected_targets"], "canvas_preview_unavailable", 404)
        device = state["devices"].get(target)
        if device and device["adapter"] == "samsung":
            return await self.samsung_preview(owner, target, authorize, revision=revision,
                                              last_confirmed_revision=last_confirmed_revision)
        need(last_confirmed_revision is None, "canvas_preview_unavailable", 404)
        need(device and device.get("preview") and device.get("preview_owner") == owner
             and not device.get("forgetting"), "canvas_preview_unavailable", 404)
        waiting = self.awaiting_artwork_previews.get((owner, target))
        expected_revision = self.require_artwork_preview(device, owner, waiting, revision)
        data = await self.hass.async_add_executor_job((self.asset_root/device["preview"]).read_bytes)
        current = await self.repository.read(authorize)
        after = current["devices"].get(target)
        need(after and not after.get("forgetting") and after["epoch"] == device["epoch"]
             and after.get("preview") == device["preview"] and after.get("preview_owner") == owner
             and target in profile(current, owner)["preferences"]["selected_targets"],
             "canvas_preview_unavailable", 404)
        need(authorize(), "unauthorized", 401)
        if expected_revision:
            self.require_artwork_preview(after, owner, waiting, expected_revision)
            self.complete_artwork_preview(owner, target, waiting)
        return data

    async def cleanup_assets(self):
        async with self.asset_lock:
            state = await self.repository.read()
            live = {x["preview"] for x in state["devices"].values() if x.get("preview")}
            live |= {x["source_image"] for x in state["devices"].values() if x.get("source_image")}
            now = time.time()
            self.leases = {k: v for k, v in self.leases.items() if v["expires"] > now}
            live |= {v["file"] for v in self.leases.values()}
            live.update(self.inflight_files)
            live |= {item.preview for item in self.replacements.values() if item.preview}
            def clean():
                if self.asset_root.is_dir():
                    for path in self.asset_root.glob("*.jpg"):
                        if path.name not in live:
                            path.unlink(missing_ok=True)
            await self.protocol(clean)

    def playback_changed(self, owner, playback=None):
        if self.stopped or owner in self.refreshes:
            return
        job = self.jobs.get(owner)
        if job is not None and not job.done():
            self.pending_playback.add(owner)
            upcoming = self.preparing.get(owner)
            if upcoming and playback is not None and (
                    playback.state != "playing" or not upcoming.matches(playback)):
                job.cancel()
        elif owner not in self.playback_wakeups:
            self.playback_wakeups[owner] = self.hass.async_create_task(
                self.wake_playback(owner), eager_start=False)

    async def wake_playback(self, owner):
        try:
            await self.tick(refresh_owner=owner)
        finally:
            self.playback_wakeups.pop(owner, None)

    def discard_prepared(self, owner):
        self.prepared = {key: work for key, work in self.prepared.items() if key[0] != owner}

    def session_mood_changed(self, owner):
        if self.stopped:
            return
        self.discard_prepared(owner)
        # A cloud frame that has not fetched the superseded image must use the new one.
        self.leases = {key: lease for key, lease in self.leases.items() if lease["owner"] != owner}
        self.schedule_refresh(owner)

    def schedule_refresh(self, owner):
        if not self.stopped and owner not in self.refreshes:
            self.refreshes[owner] = self.hass.async_create_task(
                self.refresh_owner(owner), eager_start=False)

    async def refresh_owner(self, owner):
        try:
            job = self.jobs.get(owner)
            if job is not None and not job.done():
                if not job.cancelling():
                    job.cancel()
                await asyncio.gather(job, return_exceptions=True)
            await self.tick(refresh_owner=owner)
        finally:
            self.refreshes.pop(owner, None)

    async def tick(self, _now=None, *, refresh_owner=None):
        if self.stopped or (refresh_owner is None and self.lock.locked()):
            return
        async with self.lock:
            if self.stopped:
                return
            self.prepared = {key: work for key, work in self.prepared.items()
                             if work.expires > time.monotonic()}
            state = await self.repository.read()
            if refresh_owner is None and time.monotonic()-self.last_discovery >= 60:
                self.last_discovery = time.monotonic()
                try:
                    discovered = await adapters.discover(self.hass)
                    def merge(current):
                        changed = []
                        for key, item in discovered.items():
                            if key in current["devices"]:
                                if any(item.get(k) != current["devices"][key].get(k)
                                       for k in ("host", "ha_device_id") if k in item):
                                    current["devices"][key]["epoch"] += 1
                                    changed.append(key)
                                current["devices"][key].update({k: item[k] for k in ("host", "ha_device_id", "name") if k in item})
                            elif len(current["devices"]) < 64:
                                current["devices"][key] = item
                        return changed
                    async with self.effect_lock:
                        changed = await self.repository.mutate(merge, lambda: not self.stopped)
                        for target in changed:
                            self.revoke(target)
                except Exception:
                    pass  # No device contact or false ready state on registry failure.
            from .domain.profile.models import ProfileState
            from .profile_context import profile_storage
            manager = self.hass.data.get("djconnect", {}).get("session_runtime_manager")
            storage = profile_storage(self.hass)
            for owner, config in state["profiles"].items():
                if refresh_owner is not None:
                    if owner != refresh_owner:
                        continue
                elif owner in self.refreshes:
                    continue
                self.revisions[owner] = config["revision"]
                active = manager.current_active(owner) if manager else None
                person = storage.household.profiles.get(owner)
                from .profile_privacy import resolve_profile_privacy_policy
                enabled = (config["preferences"]["enabled"] and person is not None
                    and person.state == ProfileState.ACTIVE
                    and not resolve_profile_privacy_policy(person).suppresses_personal_persistence)
                task = self.jobs.get(owner)
                for requests in (self.replacements, self.awaiting_artwork_previews):
                    for key, replacement in tuple(requests.items()):
                        if key[0] != owner:
                            continue
                        target = state["devices"].get(key[1])
                        if (not enabled or active is None or active.session_id != replacement.session_id
                                or not target or target["epoch"] != replacement.epoch
                                or target.get("forgetting") or target.get("manual_takeover")
                                or key[1] not in config["preferences"]["selected_targets"]):
                            requests.pop(key)
                if not enabled or active is None:
                    self.discard_prepared(owner)
                    if task:
                        task.cancel()
                    self.claims = {k: v for k, v in self.claims.items() if v != owner}
                    self.leases = {k: v for k, v in self.leases.items() if v.get("owner") != owner}
                    for target in config["preferences"]["selected_targets"]:
                        if self.claims.get(target, owner) == owner:
                            self.states[target] = "waiting_music" if enabled else "disabled"
                    continue
                if not task or task.done():
                    self.jobs[owner] = self.hass.async_create_task(self.safe_run(owner, active, config, state))
            if refresh_owner is None:
                await self.cleanup_assets()

    async def safe_run(self, owner, active, config, state):
        try:
            async with self.generation_lock:
                await self.run(owner, active, config, state)
                upcoming = self.upcoming_artwork(active)
                if upcoming is not None:
                    self.preparing[owner] = upcoming
                    await self.run(owner, active, config, state, upcoming=upcoming)
        except asyncio.CancelledError:
            raise
        except Exception:
            for target in config["preferences"]["selected_targets"]:
                self.states[target] = "unavailable"
        finally:
            self.preparing.pop(owner, None)
            if owner in self.pending_playback:
                self.pending_playback.discard(owner)
                self.jobs.pop(owner, None)
                self.playback_changed(owner)

    @staticmethod
    def upcoming_artwork(active, *, require_near_end=True):
        sample = active.broadcast.passive_observation
        if not sample:
            return None
        now = time.monotonic()
        _, _, playback = sample
        projected = active.broadcast.state.playback
        if (now - sample[0] > 30 or playback.state != "playing"
                or projected.item_id != playback.item_id or projected.target_name != playback.target_name):
            return None
        if require_near_end:
            if playback.duration_ms is None or playback.position_ms is None:
                return None
            remaining = playback.duration_ms - playback.position_ms - (now - sample[0]) * 1000
            if not 0 < remaining <= PREPARE_AHEAD_SECONDS * 1000:
                return None
        queued = dict(projected.up_next)
        source = re.fullmatch(r"https://open\.spotify\.com/track/([A-Za-z0-9]{22})", queued.get("source_url", ""))
        if not source or not queued.get("title") or queued.get("current_item_id") != playback.item_id:
            return None
        try:
            deadline = datetime.fromisoformat(queued.get("expires_at", ""))
            if deadline.tzinfo is None or deadline.timestamp() <= time.time():
                return None
        except ValueError:
            return None
        item_id = hashlib.sha256(f"spotify:track:{source[1]}".encode()).hexdigest()[:24]
        if item_id == playback.item_id:
            return None
        return UpcomingArtwork(item_id, queued["title"], playback.target_name, playback.item_id)

    async def protocol(self, action):
        task = asyncio.ensure_future(self.hass.async_add_executor_job(action))
        return await self.await_effect_completion(task)

    @staticmethod
    async def await_effect_completion(task):
        """Cancellation cannot release an effect slot while its effect is unresolved."""
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Every cancellation (including repeated tick cancellation) must leave
            # the executor future shielded until the physical action has ended.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def run(self, owner, active, config, state, *, upcoming=None):
        """Use accepted, fresh playing samples; keep last good work on any error."""
        from .profile_context import profile_storage
        manager = self.hass.data["djconnect"].get("session_runtime_manager")
        storage = profile_storage(self.hass)
        authority_revision = storage.authority_revision
        if manager.current_active(owner) is not active:
            return
        prefs = config["preferences"]
        mood_revision = active.mood_revision
        mood = active.selected_mood
        sample = active.broadcast.passive_observation
        if not sample or time.monotonic()-sample[0] > 30 or sample[2].state != "playing":
            return
        playback = sample[2]
        announcements = getattr(active.broadcast, "track_announcements", None)
        started = getattr(announcements, "current_occurrence", None)
        if started is not None and started.item_id != playback.item_id:
            started = None
        occurrence = digest([active.session_id,
            started.occurrence_id if started is not None else playback.item_id])
        source_track = digest([occurrence, playback.title])
        source_context = deepcopy(manager._history_source_contexts.get(active.session_id))
        def scope_current(per_track=False):
            latest = active.broadcast.passive_observation
            if upcoming and latest and not upcoming.matches(latest[2]):
                if self.upcoming_artwork(active, require_near_end=False) != upcoming:
                    return False
            return (not self.stopped and storage.authority_revision == authority_revision
                    and self.revisions.get(owner) == config["revision"]
                    and active.mood_revision == mood_revision
                    and str(active.runtime_state) == "active"
                    and (owner, active.session_id) not in manager._visual_ending
                    and manager._history_source_contexts.get(active.session_id) == source_context
                    and (upcoming or not per_track or started is None or announcements.current_occurrence is started)
                    and manager.current_active(owner) is active and active.broadcast.passive_observation
                    and active.broadcast.passive_observation[2].state == "playing"
                    and (upcoming or not per_track or active.broadcast.passive_observation[2].item_id == playback.item_id)
                    and time.monotonic()-active.broadcast.passive_observation[0] <= 30)
        inspiration_title = upcoming.title if upcoming else playback.title

        async def prepare_target(target):
            device = state["devices"].get(target)
            if not device or device.get("forgetting"):
                return None
            if device.get("manual_takeover"):
                self.claims[target] = owner
                self.states[target] = "canvas_manual_takeover"
                return None
            if device.get("upload_pending"):
                self.states[target] = "canvas_upload_unknown"
                return None
            if self.claims.get(target, owner) != owner:
                self.states[target] = "busy"
                return None
            screen = device["screen"]
            if device["state"] != "ready" or not {"width", "height", "orientation"} <= screen.keys():
                self.states[target] = "needs_setup"
                return None
            if device["adapter"] == "switchbot":
                if not state.get("asset_origin"):
                    self.states[target] = "canvas_public_asset_required"
                    return None
                if not self.hass.services.has_service("switchbot_cloud", "upload_art_frame_image"):
                    self.states[target] = "canvas_switchbot_setup_required"
                    return None
                if sum(v["target"] == target for v in self.leases.values()) >= 2 or len(self.leases) >= 32:
                    self.states[target] = "canvas_asset_lease_busy"
                    return None
            key = (owner, active.session_id, target)
            presentation = screen_presentation(prefs, target, device)
            matte_size = screen_matte_size(prefs, target, presentation[1])
            cadence = screen_cadence(prefs, target)
            settings_revision = self.screen_setting_revisions.get(owner, {}).get(target, 0)
            replacement = self.replacements.get((owner, target))
            if upcoming:
                if cadence != "track" or replacement:
                    return None
            elif not replacement and not self.cadence.due(key, occurrence, cadence, time.monotonic(),
                                                          mood_revision, settings_revision):
                return None
            spectra6 = device["adapter"] == "switchbot"
            if device["adapter"] == "samsung" and not upcoming:
                if self.next_probe.get(target, 0) > time.monotonic():
                    return None
                try:
                    async with self.effect_lock.for_target(target):
                        current = await self.repository.read()
                        row = current["devices"].get(target)
                        need(scope_current(cadence == "track") and row and row["epoch"] == device["epoch"]
                             and not row.get("forgetting"), "canvas_context_changed", 409)
                        def authorized():
                            return scope_current(cadence == "track") and self.registry_art_current(row)

                        current_content = await self.observe_samsung(owner, row, authorized)
                        if len(row["owned_content"]) == 2:
                            device = await self.reconcile_samsung_uploads(
                                row, authorized, current_content=current_content)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.next_probe[target] = time.monotonic()+30
                    self.states[target] = exc.code if isinstance(exc, CanvasError) else "unavailable"
                    return None
            if not upcoming:
                self.claims[target] = owner
            return ((screen["width"], screen["height"], cadence == "track", presentation,
                     replacement, matte_size, spectra6), (device, key, settings_revision))

        pending_attempts = {}
        replacement_attempts = {}
        generation_tasks = {}
        render_tasks = {}
        consumed_prepared = set()
        generation_slots = asyncio.Semaphore(MAX_PARALLEL_GENERATIONS)

        async def generate(width, height, composition, replacement, spectra6, current_scope):
            async with generation_slots:
                need(current_scope(), "canvas_context_changed", 409)
                alternative = None
                if replacement:
                    rejected = self.asset_root / replacement.preview if replacement.preview else None
                    alternative = await self.hass.async_add_executor_job(
                        render.alternative_direction, replacement.operation_id, rejected)
                    need(current_scope(), "canvas_context_changed", 409)
                now = time.monotonic()
                while self.generation_attempts and now-self.generation_attempts[0] >= 3600:
                    self.generation_attempts.popleft()
                need(len(self.generation_attempts) < 48, "canvas_generation_budget_wait", 429)
                self.generation_attempts.append(now)
                prompt = render.art_prompt(inspiration_title, mood, composition,
                    width, height, latitude=getattr(self.hass.config, "latitude", None),
                    month=datetime.now().month, alternative=alternative, spectra6=spectra6)
                from .ai_costs import cost_scope
                with cost_scope(owner, "music_canvas"):
                    return await render.generate(self.hass, prompt)

        async def render_group(group):
            width, height, per_track, presentation, replacement, matte_size, spectra6 = group
            composition, matte, show_title = presentation

            def current_scope():
                return scope_current(per_track)

            if not current_scope():
                return CanvasError("canvas_context_changed", 409)
            prepared_key = (owner, active.session_id, authority_revision, config["revision"], mood_revision,
                            upcoming.target_name if upcoming else getattr(playback, "target_name", ""),
                            upcoming.item_id if upcoming else playback.item_id,
                            inspiration_title, width, height, presentation, matte_size, spectra6)
            prepared = self.prepared.get(prepared_key) if per_track and not replacement else None
            if upcoming:
                if prepared or len(self.prepared) >= MAX_PREPARED_ENTRIES:
                    return None
                # A failed speculative attempt must not spin on each observation.
                self.prepared[prepared_key] = PreparedArtwork(time.monotonic() + PREPARED_LIFETIME_SECONDS)
            elif prepared and prepared.expires > time.monotonic() and prepared.image:
                consumed_prepared.add(prepared_key)
                return prepared.raw, prepared.image
            try:
                need(render.generation_available(self.hass), "image_provider_required", 503)
                generation_key = (width, height, per_track, composition, replacement, spectra6)
                task = generation_tasks.get(generation_key)
                if task is None:
                    task = asyncio.create_task(generate(width, height, composition, replacement, spectra6, current_scope))
                    generation_tasks[generation_key] = task
                raw = await task
                need(current_scope(), "canvas_context_changed", 409)
                art = await self.hass.async_add_executor_job(render.compose, raw, width, height, composition, matte,
                                                             inspiration_title if show_title else None, matte_size)
            except Exception as exc:
                return exc
            if upcoming:
                total = sum(len(work.raw) + len(work.image) for work in self.prepared.values())
                if current_scope() and total + len(raw) + len(art) <= MAX_PREPARED_BYTES:
                    self.prepared[prepared_key] = PreparedArtwork(time.monotonic() + PREPARED_LIFETIME_SECONDS, raw, art)
                return None
            return raw, art

        async def process_target(target, artwork):
            try:
                candidate = await prepare_target(target)
                if candidate is None:
                    return
                group, (device, key, settings_revision) = candidate
                _, _, per_track, _, replacement, _, spectra6 = group

                def current_scope():
                    return scope_current(per_track) and self.replacements.get((owner, target)) is replacement

                need(current_scope(), "canvas_context_changed", 409)
                task = render_tasks.get(group)
                if task is None:
                    task = artwork.create_task(render_group(group))
                    render_tasks[group] = task
                if not upcoming:
                    self.states[target] = "preparing"
                    # Each screen owns its own attempt, including an unknown delivery outcome.
                    attempt = (occurrence, time.monotonic(), mood_revision, settings_revision)
                    pending_attempts[key] = attempt
                    self.cadence.mark(key, *attempt)
                    if replacement:
                        replacement_attempts[owner, target] = (replacement, per_track)
                result = await task
                if isinstance(result, Exception):
                    if isinstance(result, CanvasError) and result.code == "image_provider_required" and not upcoming:
                        # An unavailable provider should not consume this screen's next opportunity.
                        self.cadence.release(key, pending_attempts.pop(key))
                        replacement_attempts.pop((owner, target), None)
                    raise result
                if result is None:
                    return
                need(current_scope(), "canvas_context_changed", 409)
                raw, art = result
                filename = hashlib.sha256(art).hexdigest()+".jpg"
                source_file = hashlib.sha256(raw).hexdigest()+".jpg"
                if replacement:
                    need(filename != replacement.preview and source_file != replacement.source_image,
                         "canvas_alternative_unchanged", 409)
                artwork_source = {"session_id": active.session_id, "mood_revision": mood_revision,
                                  "track_title": inspiration_title, "spectra6": spectra6}
                files = (filename, source_file)
                self.inflight_files.update(files)

                def save():
                    self.asset_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                    for name, content in ((filename, art), (source_file, raw)):
                        path = self.asset_root/name
                        if not path.exists():
                            path.write_bytes(content)
                            path.chmod(0o600)

                try:
                    async with self.asset_lock:
                        await self.protocol(save)
                    # Once delivery starts it may have had a physical effect.
                    pending_attempts.pop(key, None)
                    await self.deliver(owner, config, active, target, device, filename, art, current_scope,
                                       source_file, artwork_source=artwork_source, replacement=replacement,
                                       source_track=source_track)
                finally:
                    for path in files:
                        self.inflight_files[path] -= 1
                        if not self.inflight_files[path]:
                            del self.inflight_files[path]
            except Exception as exc:
                if not upcoming:
                    self.states[target] = exc.code if isinstance(exc, CanvasError) else "unavailable"

        try:
            async with asyncio.TaskGroup() as artwork:
                for target in prefs["selected_targets"]:
                    artwork.create_task(process_target(target, artwork))
        finally:
            for key in consumed_prepared:
                self.prepared.pop(key, None)
            for key, (replacement, per_track) in replacement_attempts.items():
                if self.replacements.get(key) is replacement and scope_current(per_track):
                    self.replacements.pop(key)
            if self.revisions.get(owner) != config["revision"]:
                for key, attempt in pending_attempts.items():
                    self.cadence.release(key, attempt)

    async def observe_samsung(self, owner, device, authorize):
        """Uncheck this screen after a confirmed external artwork selection."""
        import functools
        need(authorize() and self.registry_art_current(device), "canvas_context_changed", 409)
        observed = await self.protocol(functools.partial(adapters.samsung_action, device, "observe"))
        need(authorize() and self.registry_art_current(device), "canvas_context_changed", 409)
        current = observed.get("current")
        content_id = current.get("content_id") if isinstance(current, dict) else None
        expected = device.get("last_selected_content")
        if not isinstance(content_id, str) or not content_id:
            need(not expected, "canvas_target_unavailable", 503)
            return None
        upload = {"content_id": content_id, "owner": owner}
        if device.get("unconfirmed_upload") == upload and content_id in device["owned_content"]:
            # The upload or select may have changed the TV before the session
            # fence allowed us to finish publishing the new preview.
            def confirm_upload(state):
                row = state["devices"].get(device["id"])
                need(row and row["epoch"] == device["epoch"] and not row.get("forgetting")
                     and row.get("unconfirmed_upload") == upload
                     and content_id in row["owned_content"], "canvas_context_changed", 409)
                row["last_selected_content"] = content_id
                row.pop("unconfirmed_upload", None)
                if row.get("preview_content_id") != content_id:
                    row.pop("artwork_preview_revision", None)
                    row["recovered_preview_owner"] = owner

            await self.repository.mutate(confirm_upload, authorize)
            device["last_selected_content"] = content_id
            device.pop("unconfirmed_upload", None)
            return content_id
        if expected and content_id != expected:
            target = device["id"]

            def pause(state):
                row = state["devices"].get(target)
                need(row and row["epoch"] == device["epoch"] and row.get("last_selected_content") == expected,
                     "canvas_context_changed", 409)
                row["manual_takeover"] = True
                config = profile(state, owner)
                prefs = config["preferences"]
                if target in prefs["selected_targets"]:
                    prefs["selected_targets"].remove(target)
                    if cadence := prefs["cadence_overrides"].pop(target, None):
                        style = prefs["presentation_overrides"].setdefault(
                            target, {"matte": prefs["matte"], "show_track_title": prefs["show_track_title"]})
                        style.setdefault("cadence", cadence)
                    prefs["enabled"] = bool(prefs["selected_targets"])
                    config["revision"] += 1
                    state["profiles"][owner] = config
                return config["revision"]

            self.revisions[owner] = await self.repository.mutate(pause, authorize)
            self.revoke(target)
            self.pending_playback.add(owner)
            raise CanvasError("canvas_manual_takeover", 409)
        return content_id

    async def reconcile_samsung_uploads(self, device, authorize, *, current_content=None):
        """Free one upload slot while preserving the artwork confirmed on the TV."""
        import functools
        owned = device["owned_content"]
        confirmed = device.get("last_selected_content")
        shown = current_content or confirmed
        need(shown and (not confirmed or shown == confirmed), "canvas_cleanup_required", 409)
        previous = next(item for item in owned if item != shown)
        if shown in owned:
            cleanup_scope = {"displayed_content_id": shown}
        else:
            # A freshly re-enabled screen may still be showing the user's own art.
            cleanup_scope = {"preserve_current_content_id": shown}
        need(authorize(), "canvas_context_changed", 409)

        async def cleanup_and_record():
            need(authorize(), "canvas_context_changed", 409)
            result = await self.protocol(functools.partial(
                adapters.samsung_action, device, "cleanup", content_id=previous, **cleanup_scope))
            need(result["deleted"], "canvas_cleanup_required", 409)

            def record(state):
                row = state["devices"].get(device["id"])
                need(row and row["epoch"] == device["epoch"] and row["owned_content"] == owned
                     and row.get("last_selected_content") == confirmed and not row.get("forgetting"),
                     "canvas_context_changed", 409)
                row["owned_content"].remove(previous)
                if (row.get("unconfirmed_upload") or {}).get("content_id") == previous:
                    row.pop("unconfirmed_upload", None)
                row["cleanup_supported"] = True
                return deepcopy(row)

            return await self.repository.mutate(record, self.effect_lock.locked)

        return await self.await_effect_completion(asyncio.create_task(cleanup_and_record()))

    async def deliver(self, owner, config, active, target, device, filename, art, scope_current, source_file,
                      *, artwork_source=None, source_track=None, replacement=None):
        async with self.effect_lock.for_target(target):
            current = await self.repository.read()
            def authorized():
                row = current["devices"].get(target)
                return (scope_current() and profile(current, owner)["revision"] == config["revision"]
                        and row and row["epoch"] == device["epoch"] and not row.get("forgetting")
                        and self.registry_art_current(device))
            need(authorized(), "canvas_context_changed", 409)
            self.states[target] = "delivering"
            if device["adapter"] == "samsung":
                import functools
                await self.observe_samsung(owner, device, authorized)
                need(len(device["owned_content"]) < 2, "canvas_cleanup_required", 409)
                def reserve_upload(state):
                    state["devices"][target]["upload_pending"] = True
                await self.repository.mutate(reserve_upload, authorized)
                def reserved_upload(state):
                    row = state["devices"].get(target)
                    need(row and row["epoch"] == device["epoch"] and row.get("upload_pending") is True
                         and not row.get("forgetting")
                         and all(row.get(field) == device.get(field) for field in
                                 ("stable_identity", "host", "art_registry_entry_id", "art_tls_peer_sha256")),
                         "canvas_context_changed", 409)
                    return row

                async def upload_and_record():
                    from threading import Event

                    sent = Event()
                    try:
                        result = await self.protocol(functools.partial(
                            adapters.samsung_action, device, "upload", content=art, on_upload_start=sent.set))
                    except Exception:
                        if not sent.is_set():
                            # The executor has finished and the adapter never called upload.
                            def release(state):
                                reserved_upload(state)["upload_pending"] = False

                            await self.repository.mutate(release, self.effect_lock.locked)
                        raise
                    uploaded = result["content_id"]

                    def own(state):
                        row = reserved_upload(state)
                        if uploaded not in row["owned_content"]:
                            row["owned_content"].append(uploaded)
                        row["unconfirmed_upload"] = {"content_id": uploaded, "owner": owner}
                        row["upload_pending"] = False

                    # Attribute the acknowledged effect to its original target even
                    # if the Session withdrew. Only a current Session may select it.
                    await self.repository.mutate(own, self.effect_lock.locked)
                    return uploaded

                content_id = await self.await_effect_completion(asyncio.create_task(upload_and_record()))
                need(authorized(), "canvas_context_changed", 409)
                result = await self.protocol(
                    functools.partial(adapters.samsung_action, device, "select", content_id=content_id))
                need(authorized(), "canvas_context_changed", 409)
                observed = "displayed" if result["displayed"] else "delivered_unknown"
            else:
                origin = current.get("asset_origin")
                need(type(origin) is str and origin.startswith("https://"), "canvas_public_asset_required", 503)
                need(sum(value["target"] == target for value in self.leases.values()) < 2 and len(self.leases) < 32,
                     "canvas_asset_lease_busy", 409)
                lease = secrets.token_urlsafe(32)
                self.leases[lease] = dict(target=target, file=filename, origin=origin, expires=time.time()+900,
                    epoch=device["epoch"], owner=owner, revision=config["revision"], session_id=active.session_id)
                delivery = adapters.deliver_switchbot(self.hass, current["devices"][target],
                    origin.rstrip("/")+"/api/djconnect/music_canvas/asset/"+lease, authorized)
                correlation_id = secrets.token_hex(12)
                started = time.monotonic()
                self.states[target] = "canvas_switchbot_uploading"
                try:
                    result = await self.await_effect_completion(asyncio.create_task(delivery))
                except CanvasError as exc:
                    rejected = isinstance(exc, adapters.SwitchBotDeliveryError) and exc.rejected
                    if rejected:
                        self.leases.pop(lease, None)
                    upstream_code = exc.upstream_code if isinstance(exc, adapters.SwitchBotDeliveryError) else None
                    _LOGGER.warning(
                        "Music Canvas SwitchBot upload: operation=%s target=%s state=%s upstream=%s lease_released=%s duration_ms=%d",
                        correlation_id, target, exc.code, upstream_code, rejected,
                        (time.monotonic() - started) * 1000,
                    )
                    raise
                observed = result["state"]
                _LOGGER.debug(
                    "Music Canvas SwitchBot upload: operation=%s target=%s state=%s duration_ms=%d",
                    correlation_id, target, observed, (time.monotonic() - started) * 1000,
                )
            def commit(state):
                need(authorized(), "canvas_context_changed", 409)
                row = state["devices"][target]
                if device["adapter"] == "samsung":
                    row["preview_content_id"] = content_id
                    row.pop("recovered_preview_owner", None)
                    if observed == "displayed":
                        row["last_selected_content"] = content_id
                        row.pop("unconfirmed_upload", None)
                row["preview"] = filename
                row["preview_owner"] = owner
                if replacement:
                    row["artwork_preview_revision"] = digest([owner, target, replacement.operation_id, filename])
                else:
                    row.pop("artwork_preview_revision", None)
                row["source_image"] = source_file
                row["source_context"] = artwork_source
                presentation = screen_presentation(config["preferences"], target, device)
                row["presentation"] = list(presentation)
                row["preview_matte_size"] = screen_matte_size(config["preferences"], target, presentation[1])
                row["provenance"] = {
                    "input": "bounded_confirmed_title_only", "external_attachments": False,
                    "generated": True, "native_model_resolution_qualified": False,
                    "source_track": source_track}
                return row
            async with self.asset_lock:
                saved = await self.repository.mutate(commit, authorized)
            if replacement:
                self.awaiting_artwork_previews[owner, target] = replacement
            else:
                # A newer automatic delivery supersedes the manual preview.
                self.awaiting_artwork_previews.pop((owner, target), None)
            self.states[target] = observed
            if (device["adapter"] == "samsung" and observed == "displayed"
                    and len(saved["owned_content"]) == 2 and authorized()):
                try:
                    await self.reconcile_samsung_uploads(saved, authorized)
                except Exception:
                    # Keep the verified selection. The next eligible run
                    # reconciles these two owned uploads before adding another.
                    self.next_probe[target] = time.monotonic() + 30


async def setup(hass):
    domain = hass.data.setdefault("djconnect", {})
    lock = domain.setdefault("music_canvas_setup_lock", asyncio.Lock())
    async with lock:
        existing = domain.get(KEY)
        if existing is not None and (existing.stopped or
                existing.repository._persistence is not persistence_service(hass)):
            await existing.shutdown()
            domain.pop(KEY, None)
        if KEY not in domain:
            runtime = CanvasRuntime(hass)
            await runtime.start()
            domain[KEY] = runtime
        return domain[KEY]
