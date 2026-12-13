"""Bounded mutable active-session projection; no provider/Planner work on reads."""
from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .forecast_expression import realize

VERSION = 1
PATH = '/api/djconnect/v1/session/forecast/{session_id}'
FRESHNESS_SECONDS = 120
REFRESH_INTERVAL_SECONDS = 30


def capability() -> dict[str, Any]:
    return {'available': True, 'version': VERSION, 'path': PATH, 'method': 'GET',
            'authentication': 'paired_device_bearer', 'scope': 'active_device_bound_owner_session',
            'live_field': 'session_forecast', 'live_event': 'forecast_changed',
            'nominal_window_seconds': 900, 'history': False,
            'imagery_roles': ['current', 'contextual', 'qualified_upcoming'],
            'emitted_imagery_roles': ['current'], 'qualified_upcoming_media': False}


def timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def _copy_forecast(value: Any) -> Any:
    """Isolate a realized JSON tree, sharing only immutable scalar values."""
    if type(value) is str or type(value) is int or value is None:
        return value
    if type(value) is dict:
        return {key: _copy_forecast(item) for key, item in value.items()}
    if type(value) is list:
        return [_copy_forecast(item) for item in value]
    return copy.deepcopy(value)


@dataclass
class ForecastProjection:
    """Stored realized projection and original deadline; reads are pure."""

    session_id: str
    revision: int = 0
    value: dict[str, Any] = field(default_factory=dict)
    signature: str = ''
    context_item_id: str = ''
    deadline: float = 0
    refreshed_at: float = 0
    observation_deadline: float = 0
    observation_wall_deadline: float = 0
    expired: bool = False
    withdrawn: bool = False
    authority: Any = field(default=lambda: True, repr=False)
    clock: Any = field(default=time.monotonic, repr=False)
    wall_clock: Any = field(default=time.time, repr=False)
    _semantic: dict[str, Any] = field(default_factory=dict, repr=False)
    _persona: str = field(default='home_dj', repr=False)
    _locale: str = field(default='en', repr=False)
    _base_deadline: float = field(default=0, repr=False)
    _base_valid_until: str = field(default='', repr=False)
    _queue: dict = field(default_factory=dict, repr=False)
    _queue_item_id: str = field(default='', repr=False)
    _queue_authority: Any = field(default=lambda: False, repr=False)

    def accept_queue(self, value, item_id, authority) -> None:
        from .queue_forecast import valid_preview
        self._queue = ({k: copy.deepcopy(value[k]) for k in ('items', 'deadline', 'wall_deadline')}
                       if authority() and valid_preview(value, self.clock()) and value['wall_deadline'] > self.wall_clock() else {})
        self._queue_item_id = item_id
        self._queue_authority = authority

    def _current_queue(self, item_id: str) -> dict[str, Any] | None:
        from .queue_forecast import valid_preview
        if (item_id != self._queue_item_id or not self._queue_authority()
                or not valid_preview(self._queue, self.clock())
                or self._queue['wall_deadline'] <= self.wall_clock()):
            return None
        return self._queue

    def queue_context(self, item_id):
        queue = self._current_queue(item_id)
        return copy.deepcopy(queue) if queue is not None else {}

    def queue_head(self, item_id: str) -> tuple[str, str, float] | None:
        """Return the preview's immutable facts, not a copy of the full queue."""
        queue = self._current_queue(item_id)
        if queue is None:
            return None
        first = queue['items'][0]
        return first['title'], first['artist'], queue['wall_deadline']

    def accept_observation(self) -> None:
        """Only an accepted provider observation renews current-context authority."""
        self.observation_deadline = self.clock() + FRESHNESS_SECONDS
        self.observation_wall_deadline = self.wall_clock() + FRESHNESS_SECONDS

    def update(self, semantic: dict, *, locale: str, persona: str,
               imagery: tuple[dict, ...] = (), current_item_id: str = "", force: bool = False) -> bool:
        if not self.authority():
            return False
        now = self.clock()
        if now >= self.observation_deadline:
            return self.tick()
        was_withdrawn = self.withdrawn or self.value.get('state') == 'withdrawn'
        self.withdrawn = False
        signature = hashlib.sha256(json.dumps([semantic, locale, persona, imagery, current_item_id],
                                               sort_keys=True).encode()).hexdigest()
        if not force and signature == self.signature and not self.expired and not was_withdrawn and (self.observation_deadline <= self.deadline or now - self.refreshed_at < REFRESH_INTERVAL_SECONDS):
            return False
        summary, sections = realize(semantic, locale, persona)
        # A pure snapshot can expose both the optional-queue downgrade and
        # terminal projection before a progress tick; never reuse their revisions.
        self.revision += 3 if self._semantic.get('queue_preview') else 1
        self._semantic = copy.deepcopy(semantic)
        self._persona = persona
        self._locale = locale
        self.signature = signature
        self.context_item_id = current_item_id if semantic.get("has_current") else ""
        self.refreshed_at = now
        self._base_deadline = min(now + FRESHNESS_SECONDS, self.observation_deadline)
        self.deadline = self._base_deadline
        if semantic.get('queue_preview'):
            self.deadline = min(self.deadline, semantic['queue_preview']['deadline'])
        self.expired = False
        wall = self.wall_clock()
        self._base_valid_until = timestamp(min(wall + FRESHNESS_SECONDS, self.observation_wall_deadline))
        self.value = {'contract_version': VERSION, 'session_id': self.session_id,
                      'revision': self.revision, 'state': 'ready' if sections else 'limited',
                      'issued_at': timestamp(wall), 'valid_until': self._base_valid_until,
                      'nominal_window_seconds': 900,
                      'supported_window_seconds': 900 if semantic.get('supported') else 0,
                      'current_anchor': {'item_id': self.context_item_id, 'source_url': semantic.get('source_url', '')} if self.context_item_id else None,
                      'summary': summary, 'sections': sections[:3], 'imagery': copy.deepcopy(list(imagery[:2]))}
        if semantic.get('queue_preview'):
            self.value['valid_until'] = timestamp(min(wall + self.deadline - now,
                self.observation_wall_deadline, semantic['queue_preview']['wall_deadline']))
        return True

    def as_dict(self, *, locale: str | None = None, include_queue: bool = True) -> dict[str, Any]:
        """Expiry projection does not advance revisions/deadlines or do work."""
        result = _copy_forecast(self.value) if self.value else {
            'contract_version': VERSION, 'session_id': self.session_id, 'revision': self.revision,
            'state': 'empty', 'nominal_window_seconds': 900, 'supported_window_seconds': 0,
            'summary': '', 'sections': [], 'imagery': [], 'current_anchor': None,
        }
        queue = self._semantic.get('queue_preview')
        denied = not self.authority() or (queue and not self._queue_authority())
        queue_expired = bool(queue and self._optional_queue_expired(queue))
        deadline = self._base_deadline if queue else self.deadline
        if self.withdrawn or denied or (self.value and (self.expired or self.clock() >= deadline
                or (queue and not _valid_wall_deadline(self._base_valid_until, self.wall_clock())))):
            # A prior pure downgrade read may already have consumed revision+1.
            if queue:
                result['revision'] += 2
            result.update(state='withdrawn' if self.withdrawn or denied else 'expired', summary='',
                          supported_window_seconds=0, sections=[], imagery=[], current_anchor=None)
        else:
            render_locale = locale or self._locale
            omit_queue = bool(queue) and (not include_queue or queue_expired)
            if self._semantic and (render_locale != self._locale or omit_queue):
                # Re-render only the original accepted meanings, never replan.
                semantic = self._semantic
                if omit_queue:
                    semantic = dict(semantic)
                    del semantic['queue_preview']
                result['summary'], result['sections'] = realize(semantic, render_locale, self._persona)
            if queue_expired:
                result.update(revision=self.revision + 1, valid_until=self._base_valid_until)
            result['imagery'] = [a for a in result['imagery']
                                 if _valid_wall_deadline(a.get('expires_at'), self.wall_clock())]
        return result

    def _optional_queue_expired(self, queue) -> bool:
        return self.clock() >= self.deadline or self.wall_clock() >= queue['wall_deadline']

    def shared_text(self, playback, *, locale: str, persona: str, mood: str, include_queue: bool = False) -> dict | None:
        """Realize the current, authored forecast from display-safe inputs only."""
        valid_until = self.value.get("valid_until")
        if (self.value.get("state") != "ready" or self.withdrawn or self.expired
                or not self.authority() or self.clock() >= self.deadline
                or (self._semantic.get("queue_preview") and not self._queue_authority())
                or not _valid_wall_deadline(valid_until, self.wall_clock())
                or playback.state != "playing" or self.context_item_id != playback.item_id
                or not playback.title or not playback.artist):
            return None
        album = playback.album or playback.title
        if any(self._semantic.get(key) != value for key, value in (
            ("title", playback.title), ("artist", playback.artist), ("album", album),
        )):
            return None
        semantic = {
            "has_current": True, "title": playback.title, "artist": playback.artist, "album": album,
            "source_url": "", "guidance": self._semantic.get("guidance"),
            "aim": mood if self._semantic.get("aim") == mood else "",
        }
        if include_queue and (queue := self._semantic.get("queue_preview")):
            # Compare the entire live queue in place. Only the previously
            # accepted semantic snapshot is passed to the renderer.
            if queue != self._current_queue(playback.item_id):
                return None
            semantic["queue_preview"] = queue
        _, sections = realize(semantic, locale, persona)
        return {"valid_until": valid_until, "sections": [
            {"title": section["title"], "text": section["text"]} for section in sections
            if section.get("claim_type") != "current"
        ]}

    def invalidate_imagery(self, allowed_urls: set[str]) -> bool:
        """Withdraw pixels without renewing narrative or source deadlines."""
        if not self.value:
            return False
        admitted = [a for a in self.value["imagery"] if a["url"] in allowed_urls]
        if admitted == self.value["imagery"]:
            return False
        self.value["imagery"] = admitted
        self.revision += 1
        self.value["revision"] = self.revision
        return True

    def tick(self) -> bool:
        """Commit one expiry update on an existing observation tick."""
        queue = self._semantic.get('queue_preview')
        if (not self.authority() or (queue and not self._queue_authority())) and not self.withdrawn:
            return self.withdraw()
        if not self.value or self.expired or self.withdrawn:
            return False
        deadline = self._base_deadline if queue else self.deadline
        if self.clock() >= deadline or (queue and not _valid_wall_deadline(self._base_valid_until, self.wall_clock())):
            self.expired = True
            self._semantic = {}
            self._queue = {}
            self.revision += 2 if queue else 1
            self.value['revision'] = self.revision
            return True
        if not queue or not self._optional_queue_expired(queue):
            return False
        # Commit exactly the same safe fallback a concurrent pure read may
        # have observed. The existing tick will publish it; no extra polling.
        self.value = self.as_dict()
        self.revision = self.value['revision']
        self._semantic.pop('queue_preview')
        self._queue = {}
        self.deadline = self._base_deadline
        return True

    def withdraw(self) -> bool:
        if self.withdrawn:
            return False
        self.withdrawn = True
        next_revision = self.revision + (2 if self._semantic.get('queue_preview') else 1)
        self._semantic = {}
        self._queue = {}
        self.revision = next_revision
        self.value = {**self.as_dict(), 'revision': self.revision}
        return True


def _valid_wall_deadline(value: Any, now: float) -> bool:
    try:
        return type(value) is str and datetime.fromisoformat(value).timestamp() > now
    except (TypeError, ValueError, OverflowError):
        return False
