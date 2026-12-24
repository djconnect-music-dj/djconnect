"""Scoped refresh of one explicitly opted-in, existing local Activity."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import logging
import math
import uuid
from datetime import datetime

from .direct_rich_wire import RichError, require, safe_integer
from .live_activity_target_wire import (
    PLAYBACK_MOODS,
    PLAYBACK_UPDATE_SCOPE,
    UPDATE_SCOPE,
    UPDATE_SCOPES,
    activity_effect_receipt,
    playback_update_request,
    playback_update_signing_transcript,
    update_request,
    update_signing_transcript,
    validate_playback_update,
)
from .native_live_activity_consent import live_activity_consent_generation
from .native_paired_transport import _sign
from .push_evidence import PushChannel, PushOutcome, PushRoute, log_push_evidence
from .surface_issuer_transport import ACTIVITY_CHALLENGE_DEFERRED
from .surface_push_contract import SurfacePushError
from .surface_push_events import ENDED, playback_seeked

_LOGGER = logging.getLogger(__name__)
_ERROR = "native_live_activity_update_unavailable"
_CHANGES = frozenset({"playback_changed", "track_changed"})


@dataclass(frozen=True, repr=False)
class _Update:
    operation_id: str
    observed_ms: int
    semantic: tuple
    revision: int
    captured_ms: int
    stale_ms: int
    deadline_ms: int
    deadline: float
    playback: dict | None = None

_CHALLENGE_COOLDOWN_SECONDS = 15


class _Superseded(Exception):
    """The original semantic observation no longer owns this update."""


class _FrameBusy(SurfacePushError):
    """Preserve the local frame suspension through the guarded HTTPS client."""


class _ChallengeDeferred(Exception):
    """The challenge did not establish dispatch authority; no send was attempted."""


class _RelayBackpressure(Exception):
    """Relay confirmed it did not attempt an APNs effect."""

    def __init__(self, milliseconds):
        self.delay = milliseconds / 1000


class _RelaySuperseded(Exception):
    """Relay already reserved an equal or newer delivery."""


def _check_relay_disposition(reply):
    body = reply.body
    if reply.status != 409 or type(body) is not dict:
        return
    if body == {"error": "live_activity_update_superseded"}:
        raise _RelaySuperseded
    if (body.keys() == {"error", "retry_after_ms"} and body["error"] == "live_activity_update_backpressure"
            and safe_integer(body["retry_after_ms"], 1) and body["retry_after_ms"] <= 5000):
        raise _RelayBackpressure(body["retry_after_ms"])


class ExistingActivityUpdates:
    """One subscriber and one pending latest semantic change per original target."""

    def __init__(self, target, locator, purpose, *, registered_ms):
        self.target, self.locator, self.purpose = target, locator, purpose
        self.registered_ms = registered_ms
        self.controller = target.controller
        self.broadcast = target.broadcast
        self.neutral = self.controller.neutral
        self.epoch = self.neutral._epoch
        self.update_scope = target.original.get("update_scope")
        self.last = self._playback() if self.update_scope == UPDATE_SCOPE else None
        self.last_playback_sample = None
        self.pending = self.task = None
        self.accepted_playback = self.dispatching_playback = None
        self.last_revision, self.last_second = 0, 0
        self.challenge_after = 0
        self.unconfirmed_source_ms = 0
        self.phase = "idle"
        self.closed = False
        self.subscription = self.broadcast.register_subscription(self.changed, fresh_playback=True)

    def _mood(self):
        value = self.broadcast.state.selected_mood
        return value if type(value) is str and value in PLAYBACK_MOODS else None

    def _playback(self):
        playback = self.broadcast.state.playback
        # The local equality comparison only suppresses repeat playback ticks.
        # Neither the values nor their digest enter a request or receipt.
        identity = (playback.state, playback.item_id, playback.target_name)
        if self.update_scope == PLAYBACK_UPDATE_SCOPE:
            return (*identity, playback.title, playback.artist, playback.duration_ms, self._mood())
        return identity

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.broadcast.unsubscribe(self.subscription)
        task, self.task, self.pending = self.task, None, None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()
        self.accepted_playback = self.dispatching_playback = None
        self.last = self.last_playback_sample = self.purpose = None

    def _withheld(self, reason):
        log_push_evidence(_LOGGER, PushChannel.LIVE_ACTIVITY, PushRoute.ACTIVITYKIT_UPDATE, PushOutcome.WITHHELD)
        _LOGGER.debug("Live Activity update withheld phase=%s reason=%s", self.phase, reason)

    def changed(self, event):
        if self.closed or event.get("session_id") != self.target.display["session_id"]:
            return
        kind = event.get("event_type")
        if kind in ENDED:
            self.close()
            return
        if kind not in _CHANGES and not (
            kind == "mood_changed" and self.update_scope == PLAYBACK_UPDATE_SCOPE and self._mood() is not None
        ):
            return
        try:
            playback = self._playback()
            if playback == self.last and self.update_scope == UPDATE_SCOPE:
                return
            next_update = self._capture(event.get("delivery_sequence"), playback)
            if next_update is None:
                return
            if self.update_scope == PLAYBACK_UPDATE_SCOPE:
                if playback == self.last and not self._requires_playback_update(next_update):
                    return
            self.last, self.last_playback_sample = playback, next_update
            self.pending = next_update
            if self.task is None:
                work = self._run()
                try:
                    self.task = self.target.pair.hass.async_create_task(work)
                except RuntimeError:
                    work.close()
                    self.pending = None
                    self._recover_after(next_update)
                    self._withheld("task_unavailable")
                except BaseException:
                    work.close()
                    raise
        except Exception:
            _LOGGER.debug("Live Activity update retired phase=capture")
            self.close()

    def _requires_playback_update(self, update):
        previous = self.last_playback_sample
        if previous is None:
            return True
        # A long track can outlast the 120s source window. Only a genuinely
        # newer qualified observation may replace it, never a timer tick or
        # a target-expiry cap that cannot advance.
        if (update.observed_ms >= previous.observed_ms + 90_000
                and update.stale_ms > previous.stale_ms):
            return True
        value = previous.playback
        return playback_seeked(
            (previous.observed_ms, value["position_ms"], value["duration_ms"], value["is_playing"]),
            update.observed_ms, update.playback["position_ms"])

    def _admitted_playback(self, mono):
        from .passive_session import _music, _progress
        music, _ = _music(self.broadcast, mono)
        if music is None or (progress := _progress(self.broadcast, mono)) is None:
            return None, None
        try:
            mood = self._mood()
            allowed = validate_playback_update({
                "item_id": music["item_id"], "title": music["track"], "artist": music["artist"],
                "position_ms": progress["position_ms"], "duration_ms": progress["duration_ms"],
                "is_playing": progress["playback_state"] == "playing",
                **({"mood": mood} if mood is not None else {}),
            })
        except (ValueError, UnicodeError):
            return None, None
        return allowed, int(datetime.fromisoformat(progress["expires_at"]).timestamp() * 1000)

    def _capture(self, revision, semantic):
        target = self.target
        observed = self.broadcast.passive_observation
        mono, wall = self.controller.service.monotonic(), self.neutral._wall_ms()
        if (mono < self.challenge_after or type(observed) is not tuple or len(observed) != 3 or not safe_integer(revision, 1)
                or revision <= self.last_revision or revision != self.broadcast.delivery_sequence
                or not math.isfinite(observed[0]) or not math.isfinite(observed[1])
                or not 0 <= mono - observed[0] < 120):
            return None
        current = self.broadcast.state.playback
        # The broadcast retains its committed projection when a genuine new
        # provider sample has identical media and timing. Renderer progress
        # ticks never replace passive_observation or dispatch this event.
        if observed[2] is not current and (
            self.update_scope != PLAYBACK_UPDATE_SCOPE or not current.same_content(observed[2])
        ):
            return None
        observed_ms = int(observed[1] * 1000)
        # Neutral updates use the source's whole-second APNs timestamp.
        # Private updates keep that sample for progress and order dispatch separately.
        if (observed_ms <= self.unconfirmed_source_ms or not self.registered_ms <= observed_ms <= wall
                or self.update_scope == UPDATE_SCOPE and observed_ms // 1000 <= self.last_second):
            return None
        stale_ms = min(observed_ms + 120_000, target.original["original_activity_expires_at_ms"])
        playback = None
        if self.update_scope == PLAYBACK_UPDATE_SCOPE:
            playback, original_expiry = self._admitted_playback(mono)
            if playback is None:
                return None
            stale_ms = min(stale_ms, original_expiry)
        deadline_ms = min(wall + 15_000, stale_ms)
        deadline = min(mono + (deadline_ms - wall) / 1000, observed[0] + 120, target.clock_end)
        if not (wall < deadline_ms and mono < deadline):
            return None
        return _Update(str(uuid.uuid4()), observed_ms, semantic, revision, wall, stale_ms, deadline_ms, deadline, playback)

    def _owned(self):
        target = self.target
        require(not self.closed and target.updates is self and self.neutral._epoch is self.epoch
            and self.controller.confirmed.get(self.locator) is target
            and self.update_scope in UPDATE_SCOPES
            and target.original.get("update_scope") == self.update_scope, _ERROR, 403)
        target.current()

    def _event_current(self, update):
        return (self._playback() == update.semantic
                and (self.pending is None or self.pending.revision <= update.revision))

    def _guard(self, update, *, reading_receipt=False):
        target = self.target
        self._owned()
        if not reading_receipt and not self._event_current(update):
            raise _Superseded
        require(self.controller.service.monotonic() < update.deadline
            and update.captured_ms <= self.neutral._wall_ms() < update.deadline_ms, _ERROR, 403)
        try:
            purpose = self.controller._purpose(target.pair, target.display, update.operation_id)
        except RichError as error:
            if error.code == "rich_frame_unavailable" and error.status == 503:
                raise _FrameBusy(_ERROR, 503) from None
            raise
        require(purpose is self.purpose and purpose.context.broadcast is self.broadcast, _ERROR, 403)
        return True

    def _recover_after(self, update, cooldown=0):
        """Keep the live target eligible for new observations, never this effect."""
        try:
            self._owned()
        except (RichError, SurfacePushError):
            self.close()
            return
        self.unconfirmed_source_ms = max(self.unconfirmed_source_ms, update.observed_ms)
        if cooldown:
            self.challenge_after = self.controller.service.monotonic() + cooldown
            self.pending = None
        if self.pending is None:
            self.last_playback_sample = self.last = None

    async def _dispatch_current(self, update, *, recovering=False):
        if self.update_scope == PLAYBACK_UPDATE_SCOPE:
            remaining = (self.last_second + 1) * 1000 - self.neutral._wall_ms()
            if remaining > 0:
                await asyncio.sleep(remaining / 1000)
            wall = self.neutral._wall_ms()
            require(wall < update.deadline_ms, _ERROR, 503)
            if wall // 1000 <= self.last_second:
                raise TimeoutError
            update = replace(update, captured_ms=wall)
        if recovering:
            latest = self.broadcast.passive_observation
            if latest is None or int(latest[1] * 1000) != update.observed_ms:
                raise _RelaySuperseded
        self._guard(update)
        presentation_ms = update.captured_ms if update.playback else update.observed_ms
        self.last_revision, self.last_second = update.revision, presentation_ms // 1000
        await self._send(update)

    async def _dispatch_with_backpressure(self, update):
        try:
            await self._dispatch_current(update)
        except _RelayBackpressure as error:
            self._withheld("relay_backpressure")
            self.phase = "relay_backpressure"
            await asyncio.sleep(error.delay)
            if self.pending is not None:
                return
            # The Relay confirmed no dispatch. Revalidate the same original
            # sample without changing its revision or extending its expiry.
            await self._dispatch_current(replace(update, operation_id=str(uuid.uuid4())), recovering=True)

    async def _run(self):
        try:
            while self.pending is not None:
                self.phase = "session_lock"
                update, self.pending = self.pending, None
                try:
                    self._owned()
                    # Broadcast callbacks can run inside the Session lock.
                    async with asyncio.timeout(max(0, update.deadline - self.controller.service.monotonic())):
                        async with self.target.manager._lock:
                            pass
                        if not self._event_current(update):
                            continue
                        await self._dispatch_with_backpressure(update)
                except _Superseded:
                    continue
                except (_RelayBackpressure, _RelaySuperseded):
                    self._recover_after(update)
                except _ChallengeDeferred:
                    self._recover_after(update, _CHALLENGE_COOLDOWN_SECONDS)
                    self._withheld("challenge_deferred")
                except _FrameBusy:
                    self._recover_after(update)
                    if self.phase != "dispatch":
                        self._withheld("frame_busy")
                except TimeoutError:
                    self._recover_after(update)
                    if self.phase != "dispatch":
                        self._withheld("timeout")
                except (RichError, SurfacePushError, OSError):
                    self._recover_after(update)
                    if self.phase != "dispatch":
                        self._withheld("check_failed")
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("Live Activity update retired phase=%s", self.phase)
            self.close()
        finally:
            self.task = None

    async def _send(self, update):
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        target, neutral = self.target, self.neutral
        pair, original = target.pair, target.original
        deadline, wall_limit = update.deadline, update.deadline_ms

        def guard(*, reading_receipt=False):
            self._guard(update, reading_receipt=reading_receipt)
            require(self.controller.service.monotonic() < deadline and neutral._wall_ms() < wall_limit, _ERROR, 403)
            return True

        self.phase = "owner"
        guard()
        self.phase = "paired_evidence"
        attempt, evidence_expires, pair_current = await neutral.direct_activity_evidence(
            pair, original["transport_operation_id"], original["apns_environment"])
        require(attempt.original["owner_binding"] == original["owner_binding_sha256"]
            and attempt.original["device_binding"] == original["device_binding_sha256"], _ERROR, 403)

        async def verify():
            guard()
            await pair_current()
            require(neutral._wall_ms() < evidence_expires, _ERROR, 403)
            await live_activity_consent_generation(pair, service_current=guard, expected=target.consent)

        self.phase = "signing_key"
        key, _ = await neutral._key(pair, attempt.credentials, verify, existing_only=True,
            activity_pair_binding=attempt.original["pair_binding"])
        spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        require(hashlib.sha256(spki).hexdigest() == original["role_core_key_thumbprint"], _ERROR, 403)
        times = dict(captured_ms=update.captured_ms, deadline_ms=update.deadline_ms,
            revision=update.revision, observed_ms=update.observed_ms, stale_ms=update.stale_ms)
        if self.update_scope == PLAYBACK_UPDATE_SCOPE:
            request = playback_update_request(original, update.operation_id, **times, playback=update.playback)
            transcript_for = playback_update_signing_transcript
            post = neutral.transport.post_activity_playback_update
        else:
            request = update_request(original, update.operation_id, **times)
            transcript_for = update_signing_transcript
            post = neutral.transport.post_activity_update
        credential = attempt.credentials.original[1]
        self.phase = "challenge"
        try:
            reply = await post("challenge", request, credential, guard=guard, deadline=deadline)
        except SurfacePushError as error:
            if error.code == ACTIVITY_CHALLENGE_DEFERRED:
                guard()
                raise _ChallengeDeferred from None
            raise
        _check_relay_disposition(reply)
        require(reply.status == 200 and type(reply.body) is dict, _ERROR, 503)
        self.phase = "challenge_verify"
        await verify()
        transcript = transcript_for(request, reply.body, now_ms=neutral._wall_ms())
        wall_limit = reply.body["deadline_ms"]
        require(wall_limit <= evidence_expires, _ERROR, 403)
        deadline = min(deadline, self.controller.service.monotonic() + (wall_limit - neutral._wall_ms()) / 1000)
        guard()
        self.phase = "dispatch"
        private_playback = self.update_scope == PLAYBACK_UPDATE_SCOPE

        def receipt_guard():
            return guard(reading_receipt=private_playback)

        try:
            # An accepted receipt still belongs to this single operation if a
            # newer observation came in after the POST. Keep the owner fences.
            dispatch_options = {"receipt_guard": receipt_guard} if private_playback else {}
            if private_playback and update.playback:
                self.dispatching_playback = update
            result = await post("update", {"version": 1, "request": request,
                "challenge_id": reply.body["challenge_id"], "role_core_signature_b64url": _sign(key, transcript)},
                credential, guard=guard, deadline=deadline, **dispatch_options)
            receipt_guard()
            _check_relay_disposition(result)
            state, status = activity_effect_receipt(result, update.operation_id, _ERROR)
        except (_RelayBackpressure, _RelaySuperseded):
            raise
        except (Exception, asyncio.CancelledError) as error:
            log_push_evidence(_LOGGER, PushChannel.LIVE_ACTIVITY, PushRoute.ACTIVITYKIT_UPDATE, PushOutcome.UNKNOWN)
            if isinstance(error, _Superseded):
                require(False, _ERROR, 503)
            raise
        finally:
            self.dispatching_playback = None
        log_push_evidence(_LOGGER, PushChannel.LIVE_ACTIVITY, PushRoute.ACTIVITYKIT_UPDATE, state, status)
        if state is PushOutcome.PROVIDER_REJECTED:
            if status == 429 or status >= 500:
                self._recover_after(update, _CHALLENGE_COOLDOWN_SECONDS)
            else:
                self.close()
        elif self.update_scope == PLAYBACK_UPDATE_SCOPE:
            previous = self.accepted_playback
            self.accepted_playback = update if update.playback else None
            if (previous is not None and update.playback and previous.revision < update.revision
                    and previous.semantic == update.semantic):
                # New metadata and newly prepared assets already signal the
                # registered host. An unchanged renewal or seek does not.
                host = getattr(self.controller.service, "_ordinary_host_wake", None)
                registered = host.targets.get(target.display["purpose_id"]) if host is not None else None
                if registered is not None and registered.wake is not None:
                    try:
                        registered.wake.accepted_cover_revision(self)
                    except (SurfacePushError, RichError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                        _LOGGER.debug("Live Activity cover wake withheld after playback acceptance")
