"""Bounded semantic widget signals from the ORIGINAL accepted Broadcast.

No progress timer, replay listener, source fetch, grant renewal or content body
is transported. One worker retains at most one later original change digest.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from datetime import datetime
from uuid import UUID

from .push_evidence import PushChannel
from .surface_push_contract import SurfacePushError
from .surface_push_wire import canonical

_LOGGER = logging.getLogger(__name__)

CHANGES = frozenset({'playback_changed','track_changed','mood_changed','presence_changed',
    'persona_changed','dj_moment_published','session_flow_updated','presentation_published'})
ENDED = frozenset({'runtime_ended','broadcast_stopped'})
_REFRESH_AFTER_FAILURE_MS = 15_000


def playback_seeked(previous, observed_ms, position_ms):
    """Compare qualified samples against a running or paused source clock."""
    if previous is None:
        return False
    earlier_ms, position, duration, playing = previous
    if observed_ms < earlier_ms:
        return False
    elapsed = observed_ms - earlier_ms if playing else 0
    return abs(min(duration, position + elapsed) - position_ms) >= 5000


def _widget_sample(frame):
    progress = (frame.get("now_playing") or {}).get("progress") or {}
    position, duration = progress.get("position_ms"), progress.get("duration_ms")
    state = progress.get("playback_state")
    if (type(position) is not int or type(duration) is not int or not 0 <= position <= duration
            or state not in ("playing", "paused")):
        return None
    try:
        date = datetime.fromisoformat(progress.get("observed_at"))
        if date.tzinfo is not None:
            return round(date.timestamp() * 1000), position, duration, state == "playing"
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return None


def _source_window(frame):
    """Use only the original accepted track observation, including schema 2."""
    music = frame.get("now_playing") or {}
    if frame.get("state") != "active" or not music.get("item_id"):
        return None
    try:
        observed = datetime.fromisoformat(music.get("observed_at"))
        expires = datetime.fromisoformat(music.get("expires_at"))
        if observed.tzinfo is not None and expires.tzinfo is not None and observed < expires:
            return round(observed.timestamp() * 1000), round(expires.timestamp() * 1000)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return None


def fingerprint(frame):
    """Only meaningful display values; observation ticks never create content."""
    music = frame.get('now_playing') or {}
    progress = music.get('progress') or {}
    contribution_key = 'latest_contribution' if frame.get('schema_version') == 4 else 'contribution'
    contribution = frame.get(contribution_key) or {}
    value = {'state':frame.get('state'),'playback_state':frame.get('playback_state') or progress.get('playback_state'),
        'duration_ms':progress.get('duration_ms'),
        'mood':frame.get('mood'),
        'presence':frame.get('presence'),'persona':frame.get('persona'),
        'music':{k:music.get(k) for k in ('item_id','track','artist','album')},
        'artwork':[{k: cover.get(k) for k in ('slot', 'asset_id', 'media_revision')}
            for cover in frame.get('artwork', ())],
        'contribution':{k:contribution.get(k) for k in ('moment_id','text','persona')}}
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def operation_id(now):
    # UUIDv7 is stamped at the original callback, never after an await/retry.
    return str(UUID(int=(now<<80)|(7<<76)|(secrets.randbits(12)<<64)|(2<<62)|secrets.randbits(62)))


class WidgetSignals:
    def __init__(self, service, row, broadcast):
        self.service,self.row,self.broadcast = service,row,broadcast
        self.coordinate = row.coordinate()
        self.closed,self.pending,self.task = False,None,None
        self.channel = (PushChannel.WATCH_SMART_STACK if row.metadata["platform"] == "watchos"
                        else PushChannel.WIDGETKIT)
        initial = service.widget_signal_frame(row)
        self.last, self.sample = fingerprint(initial), _widget_sample(initial)
        self.window = _source_window(initial)
        self.awaiting_new_sample = None
        self.subscription = broadcast.register_subscription(self.changed, fresh_playback=True)
        row.retire_callback = self.stop
        self._diagnostic("subscription_attached")

    def _diagnostic(self, phase):
        _LOGGER.debug("DJConnect widget signal: channel=%s phase=%s", self.channel, phase)

    def current(self):
        registry = self.service.registry
        return (not self.closed and not self.service.closed
            and registry._entries.get(self.row.registration_id) is self.row
            and self.row.coordinate()==self.coordinate
            and self.row.live(registry.journal.now_ms()))

    def stop(self):
        if self.closed:
            return
        self.closed,self.pending = True,None
        self.broadcast.unsubscribe(self.subscription)
        key = self.row.registration_id
        if self.row.retire_callback == self.stop:
            self.row.retire_callback = None
        if self.service._signals.get(key) is self:
            self.service._signals.pop(key,None)
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()
        # A retired watch must not keep the former owner/admission/Broadcast.
        self.row,self.broadcast,self.coordinate,self.last = None,None,{},""
        self.sample = self.window = self.awaiting_new_sample = None

    def changed(self, event):
        try:
            event_type = event.get("event_type")
            # Broadcast calls subscribers synchronously in the publisher's task.
            # Skip only this observation and let the next subscriber run.
            if not self.closed and self.row.widget_observer_cancelled():
                if event_type in ENDED:
                    self.stop()
                return
            if not self.current() or event_type in ENDED:
                self._diagnostic("session_ended" if event_type in ENDED else "registration_not_current")
                self.stop()
                return
            if event_type not in CHANGES:
                return
            # Build only an already accepted passive projection, synchronously.
            # Never retain the event payload or a new observation lease.
            frame = self.service.widget_signal_frame(self.row)
            signature, sample = fingerprint(frame), _widget_sample(frame)
            window = _source_window(frame)
            # Like Live Activity, refresh before the 120s cache limit only on
            # a new source sample. Reads and renderer ticks confer no rights.
            refresh = (event_type == "playback_changed" and window and self.window
                       and window[0] >= self.window[0] + 90_000 and window[1] > self.window[1])
            recover = False
            if (self.awaiting_new_sample is not None and window is not None
                    and event_type == "playback_changed"):
                previous_sample, retry_after = self.awaiting_new_sample
                recover = (window[0] > previous_sample
                           and self.service.registry.journal.now_ms() >= retry_after)
            if (signature == self.last and not refresh and not recover
                    and not (sample and playback_seeked(self.sample, *sample[:2]))):
                if self.sample is None:
                    self.sample = sample
                return
            previous = self.last, self.sample, self.window
            self.last, self.sample, self.window = signature, sample, window
            self.pending = (operation_id(self.service.registry.journal.now_ms()), window)
            self._diagnostic("semantic_change_queued")
            if self.task is None or self.task.done():
                self.task = self.service.spawn(self.work())
                if self.task is None:
                    # No task started. Only a later original change can try again.
                    self.last, self.sample, self.window = previous
                    self.pending = None
                    self._diagnostic("dispatch_capacity_unavailable")
        except SurfacePushError:
            self._diagnostic("projection_unavailable")
            if not self.current():
                self.stop()
        except Exception:
            self._diagnostic("change_processing_failed")
            self.stop()

    async def work(self):
        try:
            while self.pending is not None and self.current():
                (original, observed_window), self.pending = self.pending, None
                try:
                    result = await self.service.registry.signal_widget(
                        self.row.admission, self.coordinate, operation_id=original)
                    accepted = type(result) is dict and result.get("provider_accepted") is True
                except (SurfacePushError, OSError, TimeoutError):
                    accepted = False
                if not self.current():
                    self.stop()
                    return
                if accepted:
                    self.awaiting_new_sample = None
                else:
                    self._diagnostic("dispatch_unconfirmed")
                    # An unknown operation is never replayed. A later semantic
                    # change or fresh accepted sample can ask for current state.
                    original_sample = observed_window[0] if observed_window is not None else -1
                    self.awaiting_new_sample = (
                        original_sample, self.service.registry.journal.now_ms() + _REFRESH_AFTER_FAILURE_MS)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._diagnostic("dispatch_failed")
            self.stop()
