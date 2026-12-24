"""Send a content-free UIKit wake for the original registered Activity scope."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid

from . import host_wake_target_wire as wire
from .direct_rich_wire import RichError, canonical, safe_integer
from .host_wake_ordinary_wire import WAKE_PATH
from .host_wake_ordinary_witness import ERROR
from .native_paired_transport import _sign
from .surface_push_contract import SurfacePushError, require
from .surface_push_events import ENDED

_LOGGER = logging.getLogger(__name__)
_RECOVERY_SECONDS = 15


class OrdinaryLiveActivityWake:
    """Borrow the registered pairing and its current Broadcast until expiry."""

    def __init__(self, owner, role, target):
        self.owner, self.role, self.target = owner, role, target
        self.witness = role.successor
        self.context = self.witness.purpose.context
        self.broadcast = self.context.broadcast
        self.original = target.binding.challenge_request()["native_original"]
        lease = target.receipt["transport_expires_at_ms"]
        self.retained_session = lease is not None
        self.wall_end = (lease if self.retained_session else min(self.original["original_wake_expires_at_ms"],
                            role.origin_receipt["expires_at_ms"], self.witness.wall_end))
        remaining = max(0, self.wall_end - owner.neutral._wall_ms()) / 1000
        self.deadline = owner.service.monotonic() + remaining
        if not self.retained_session:
            self.deadline = min(self.witness.deadline, self.deadline)
        self.playback = self._playback()
        self.contribution_id = self._contribution_id()
        self.pending = self.task = None
        self.pending_source = self.recover_after = None
        self.closed = False
        self.dispatch_uncertain = False
        self.subscription = self.broadcast.register_subscription(self.changed, fresh_playback=True)
        remaining = max(0, self.deadline - owner.service.monotonic())
        self.expiry = asyncio.get_running_loop().call_later(remaining,
            self.expire_transport if self.retained_session else self.close)

    def expire_transport(self, *, recheck=True):
        if self.closed:
            return
        try:
            # The loop may run a timer a fraction early. Keep the original
            # send fences and allow one bounded recheck, never an extension.
            self.owner._selected()
            require(self.role.target is self.target and self.target.wake is self
                    and self.role.successor is self.witness
                    and self.witness._retained_display_current() is self.witness.purpose, ERROR, 403)
            remaining = max(self.deadline - self.owner.service.monotonic(),
                (self.wall_end - self.owner.neutral._wall_ms()) / 1000)
            if recheck and 0 < remaining <= 1:
                self.expiry.cancel()
                self.expiry = asyncio.get_running_loop().call_later(
                    max(0.01, remaining), lambda: self.expire_transport(recheck=False))
                return
            if remaining <= 0 and not self.dispatch_uncertain:
                self.owner._expire_transport(self.role.witness.operation, self)
        except Exception:
            _LOGGER.debug("Live Activity wake expiry authority unavailable")
        self.close()

    def _playback(self):
        from .passive_session import _covers, _music

        playback = self.broadcast.state.playback
        now = self.owner.service.monotonic()
        music, _ = _music(self.broadcast, now)
        covers, _ = _covers(self.context.pair.domain.get("session_images"), self.context.owner,
                            self.context.session_id, None, music, now)
        # Cover preparation can finish later than the metadata, with no URL change.
        prepared = [[c["asset_id"], c["media_revision"]] for c in covers if c["slot"] == "now_playing"]
        # Do not keep artwork URLs or send metadata in the wake command.
        # Position and observation time are clock samples, not display changes.
        return hashlib.sha256(canonical([
            playback.state, playback.item_id, playback.target_name, playback.title,
            playback.artist, playback.album, playback.artwork_url, playback.duration_ms,
            self.broadcast.state.selected_mood, prepared,
        ])).digest()

    def _contribution_id(self):
        # Resolve only the same eligible copy as the registered rich read.
        # An event payload cannot authorize a private or stale contribution.
        from .direct_rich_frame import _qualified_rich_fields
        text, _, _, _ = _qualified_rich_fields(
            self.broadcast, self.owner.service.monotonic(), self.wall_end)
        return text["moment_id"] if text is not None else None

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.expiry.cancel()
        self.broadcast.unsubscribe(self.subscription)
        task, self.task, self.pending = self.task, None, None
        self.pending_source = self.recover_after = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _current(self):
        require(not self.closed and self.role.target is self.target
                and self.target.wake is self and self.target.state == "registered"
                and self.role.successor is self.witness
                and self.owner.service.monotonic() < self.deadline
                and self.owner.neutral._wall_ms() < self.wall_end, ERROR, 403)
        purpose = self.witness._retained_display_current() if self.retained_session else self.witness._display_current()
        require(purpose is self.witness.purpose and purpose.context is self.context, ERROR, 403)

    def changed(self, event):
        if self.closed or event.get("session_id") != self.context.session_id:
            return
        kind = event.get("event_type")
        if kind in ENDED:
            self.close()
            return
        if kind not in {"playback_changed", "track_changed", "dj_moment_published",
                        "presence_changed", "presentation_published", "mood_changed", "session_flow_updated"}:
            return
        try:
            current = self._playback()
            publication = self._contribution_id()
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return
        source_serial = self.broadcast.passive_observation_serial
        if current == self.playback and publication == self.contribution_id:
            if self.recover_after is None or self.pending is not None or self.task is not None:
                return
            previous_source, not_before = self.recover_after
            if (kind != "playback_changed" or source_serial <= previous_source
                    or self.owner.service.monotonic() < not_before):
                return
        self.playback, self.contribution_id = current, publication
        self._queue(source_serial)

    def accepted_cover_revision(self, updates):
        """An exact same-track Activity revision invalidates the old host image."""
        from .direct_rich_frame import _qualified_rich_artwork
        from .passive_session import _music

        update = updates.accepted_playback
        if (self.closed or self.pending is not None or update is None
                or self.witness.purpose is not updates.purpose or updates.broadcast is not self.broadcast
                or not updates._event_current(update) or self.owner.neutral._wall_ms() >= update.stale_ms):
            return
        self._current()
        updates._owned()
        now = self.owner.service.monotonic()
        active = self.context.manager.current_active(self.context.owner)
        music, _ = _music(self.broadcast, now)
        if (active is None or active.broadcast is not self.broadcast or music is None
                or music["item_id"] != update.playback["item_id"]):
            return
        covers, _, _ = _qualified_rich_artwork(self.context, active, None, music, now, update.stale_ms)
        if any(c["slot"] == "now_playing" and c["subject"]["uri"] == music["subject_uri"] for c in covers):
            self._queue(self.broadcast.passive_observation_serial)

    def _queue(self, source_serial):
        self.pending_source = source_serial
        self.pending = wire.request("wake", {
            "version": wire.VERSION,
            "purpose_id": self.original["core_purpose_id"],
            "operation_id": str(uuid.uuid4()),
            "generation": self.original["generation"],
            "revision": self.original["revision"],
            "event": "direct_rich_refresh",
        })
        if self.task is None:
            work = self._run()
            try:
                self.task = self.owner.service.hass.async_create_background_task(
                    work, "djconnect-ordinary-live-activity-wake")
            except RuntimeError:
                work.close()
                self.pending = self.pending_source = None
                self.recover_after = (source_serial, self.owner.service.monotonic() + _RECOVERY_SECONDS)

    async def _run(self):
        try:
            while self.pending is not None:
                # The Broadcast publishes under the Session manager lock.
                async with asyncio.timeout(max(0, self.deadline - self.owner.service.monotonic())):
                    async with self.context.manager._lock:
                        command, self.pending = self.pending, None
                        source, self.pending_source = self.pending_source, None
                    self._current()
                    try:
                        await self._send(command)
                    except (SurfacePushError, RichError, OSError, TimeoutError):
                        self._current()
                        # Never reissue this operation. A new accepted source
                        # observation or semantic change can refresh current state.
                        self.recover_after = (source, self.owner.service.monotonic() + _RECOVERY_SECONDS)
                        _LOGGER.debug("Live Activity wake unconfirmed; awaiting current observation")
                    else:
                        self.recover_after = None
        except Exception:
            self.close()
        finally:
            self.task = None

    async def _send(self, command):
        self._current()
        authority = await self.owner._origin_authority(
            self.role, self.witness.pair, deadline=self.deadline, wall_end=self.wall_end,
            registered_wake=self if self.retained_session else None)
        await self.owner._recheck_origin(self.witness.pair, authority)
        require(authority.claims["selected_ha_origin_sha256"] == self.original["selected_ha_origin_sha256"]
                and authority.claims["role_operation_id"] == self.target.binding.role_operation_id
                and authority.claims["session_binding_sha256"] == self.witness.original["session_binding_sha256"],
                ERROR, 403)

        def guard():
            self._current()
            return authority.guard()

        request = {
            "version": 1,
            "role_operation_id": self.target.binding.role_operation_id,
            "wake_operation_id": command["operation_id"],
            "session_binding_sha256": authority.claims["session_binding_sha256"],
            "wake_request_sha256": wire.request_hash("wake", command),
        }
        post = self.owner.neutral.transport.post_host_wake_dispatch
        reply = await post("challenge", request, authority.token, guard=guard, deadline=self.deadline)
        await self.owner._recheck_origin(self.witness.pair, authority)
        guard()
        challenge = reply.body
        require(reply.status == 200 and type(challenge) is dict
                and challenge.keys() == request.keys() | {"nonce", "deadline_ms"}
                and all(type(challenge[key]) is type(value) and challenge[key] == value for key, value in request.items())
                and type(challenge["nonce"]) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge["nonce"])
                and safe_integer(challenge["deadline_ms"]), ERROR, 503)
        wall = self.owner.neutral._wall_ms()
        deadline_ms = min(challenge["deadline_ms"], self.wall_end)
        require(wall < deadline_ms <= wall + 5000, ERROR, 503)
        deadline = min(self.deadline, self.owner.service.monotonic() + (deadline_ms - wall) / 1000)

        def dispatch_current():
            require(self.owner.service.monotonic() < deadline
                    and self.owner.neutral._wall_ms() < deadline_ms, ERROR, 403)
            return guard()

        transcript = canonical(["DJC-HOST-WAKE-ORDINARY-OUTBOUND-DISPATCH-V1",
                                "POST", WAKE_PATH + "dispatch", challenge, command])
        dispatch_current()
        # A later event can deliver independently, but cannot resolve a lost
        # acknowledgement for an earlier operation or release its target.
        prior_uncertain = self.dispatch_uncertain
        self.dispatch_uncertain = True
        reply = await post("dispatch", {
            **challenge, "command": command, "role_core_signature_b64url": _sign(authority.role_key, transcript),
        }, authority.token, guard=dispatch_current, deadline=deadline)
        require(reply.target_request_sha256 == request["wake_request_sha256"], ERROR, 503)
        result = wire.reply("wake", reply.status, reply.body, command, self.original, command["purpose_id"])
        if result.get("operation_state") != "unknown":
            self.dispatch_uncertain = prior_uncertain
        if result.get("state") in {"withdrawn", "unregistered", "expired"}:
            self.close()
            return
        require(result.get("operation_state") == "provider_accepted" and result.get("provider_status") == 200,
                ERROR, 503)
