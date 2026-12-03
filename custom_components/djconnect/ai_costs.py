"""Profile-scoped estimates from observed DJConnect provider work."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
import hashlib
import logging
from math import ceil
import re
import time

CHANNELS = ("ask_dj", "tts", "stt", "music_canvas", "dj_session", "other")
WINDOW_DAYS = 30
_WINDOW_SECONDS = WINDOW_DAYS * 86400
_STORAGE_KEY = "djconnect_ai_costs"
_MAX_ROWS_PER_PROFILE = 20000
_NANOS_PER_EUR = 1_000_000_000
# Reference rate checked on 2026-12-01. See AI_COST_OVERVIEW_V1.md.
_USD_PER_EUR = Decimal("1.0907")
_LUNA = "gpt-6-luna"
_LOGGER = logging.getLogger(__name__)
_NO_SCOPE_OVERRIDE = object()
_scope = ContextVar("djconnect_ai_cost_scope", default=_NO_SCOPE_OVERRIDE)


@contextmanager
def cost_scope(profile_id, channel):
    """Attribute only to an original server-resolved Profile."""
    token = _scope.set((profile_id, channel) if isinstance(profile_id, str) and profile_id else None)
    try:
        yield
    finally:
        _scope.reset(token)


def turn_cost_scope():
    from .ask_dj.dialogue import current_turn

    turn = current_turn.get()
    if turn is None or turn.participant_actor is not None or not turn.scope.startswith("profile:"):
        return None
    return (turn.scope.removeprefix("profile:"), "dj_session" if turn.startup_preparation else "ask_dj")


def current_cost_scope():
    override = _scope.get()
    return turn_cost_scope() if override is _NO_SCOPE_OVERRIDE else override


def paired_cost_profile(hass, headers):
    """Observe the committed Profile of this exact paired device."""
    from .ask_dj.help_observation import paired_runtime
    from .profile_observation import capture_committed

    pair = paired_runtime(hass, headers)
    _, device_id, client_type = pair
    snapshot = capture_committed(hass)
    if snapshot is None:
        raise ValueError("observation_unavailable")
    device = snapshot.household.devices.get(device_id)
    if (device is None or device.client_type != client_type
            or str(device.pairing_state) != "paired" or not device.binding_generation):
        raise PermissionError
    profile = snapshot.household.profiles.get(device.linked_profile_id)
    if profile is None or str(profile.state) != "active":
        raise PermissionError
    return pair, snapshot, device.linked_profile_id


def paired_cost_profile_current(hass, headers, pair, snapshot):
    from .ask_dj.help_observation import paired_runtime

    return snapshot.current() and paired_runtime(hass, headers) == pair


def _profile_key(profile_id):
    return hashlib.sha256(("DJCONNECT-AI-COST-V1\0" + profile_id).encode()).hexdigest()


class AiCostLedger:
    def __init__(self, store, clock=time.time):
        self._store = store
        self._clock = clock
        self._lock = asyncio.Lock()
        self._data = None

    async def _load(self):
        if self._data is None:
            value = await self._store.async_load()
            self._data = value if isinstance(value, dict) else {}
        return self._data

    @staticmethod
    def _trim(data, cutoff):
        for key, bucket in list(data.items()):
            bucket["rows"] = [row for row in bucket["rows"] if row[0] > cutoff]
            if not bucket["rows"] and bucket.get("dropped_until", 0) <= cutoff:
                del data[key]

    async def record(self, profile_id, channel, amount, *, partial=False):
        now = self._clock()
        async with self._lock:
            data = await self._load()
            self._trim(data, now - _WINDOW_SECONDS)
            bucket = data.setdefault(_profile_key(profile_id), {"rows": []})
            rows = bucket["rows"]
            rows.append([now, channel, amount, partial])
            if len(rows) > _MAX_ROWS_PER_PROFILE:
                overflow = len(rows) - _MAX_ROWS_PER_PROFILE
                bucket["dropped_until"] = rows[overflow - 1][0]
                del rows[:overflow]
            self._store.async_delay_save(lambda: self._data, 15)

    async def summary(self, profile_id):
        now = self._clock()
        async with self._lock:
            data = await self._load()
            bucket = data.get(_profile_key(profile_id), {})
            totals = defaultdict(int)
            partial = defaultdict(bool)
            for stamp, channel, amount, incomplete in bucket.get("rows", []):
                if not now - _WINDOW_SECONDS < stamp <= now:
                    continue
                if amount is not None:
                    totals[channel] += amount
                partial[channel] |= incomplete or amount is None
            dropped = bucket.get("dropped_until", 0) > now - _WINDOW_SECONDS
            channels = [
                {
                    "id": channel,
                    "estimated_cost_eur": totals[channel] / _NANOS_PER_EUR if channel in totals else None,
                    "partial": partial[channel] or dropped,
                } for channel in CHANNELS
            ]
        return {"currency": "EUR", "window_days": WINDOW_DAYS, "channels": channels}


def ledger(hass):
    from homeassistant.helpers.storage import Store
    from .const import DOMAIN

    domain = hass.data.setdefault(DOMAIN, {})
    if _STORAGE_KEY not in domain:
        domain[_STORAGE_KEY] = AiCostLedger(Store(hass, 1, _STORAGE_KEY, private=True))
    return domain[_STORAGE_KEY]


async def record_cost(hass, scope, cost, *, partial=False):
    if scope is None:
        return
    try:
        await ledger(hass).record(*scope, cost, partial=partial)
    except Exception:  # noqa: BLE001 - metering may never replace the real provider outcome.
        _LOGGER.debug("DJConnect could not record AI cost metadata")


def _eur_nanos(usd):
    return int(round(usd * _NANOS_PER_EUR / _USD_PER_EUR))


# OpenAI's image output calculator. Width and height describe the generated
# image, before Music Canvas crops or resizes it for a screen.
_IMAGE_QUALITY_GRID = {"low": 16, "medium": 24, "high": 48, "xhigh": 64, "max": 96}
_IMAGE_26_MULTIPLIER = {"low": Decimal("4.2"), "medium": Decimal("3.3")}


def openai_image_output_cost(model, size, quality):
    """Estimate the output portion from the provider's resolved size and quality."""
    if model == "gpt-image-2":
        grid = {"low": 16, "medium": 48, "high": 96}.get(quality)
    elif model in ("gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
                   "gpt-image-2.6-flare", "gpt-image-2.6-sunburst"):
        grid = _IMAGE_QUALITY_GRID.get(quality)
    else:
        return None
    match = re.fullmatch(r"([0-9]{1,4})x([0-9]{1,4})", size or "")
    if grid is None or match is None:
        return None
    small, large = sorted(map(int, match.groups()))
    pixels = small * large
    # Auto-sized responses can contain dimensions outside the request grid.
    if (large > 3840 or large > 3 * small
            or not 655_360 <= pixels <= 8_294_400):
        return None
    short_grid = round(Decimal(grid * small) / large)
    tokens = ceil(Decimal(grid * short_grid * (2_000_000 + pixels)) / 4_000_000)
    if model.startswith("gpt-image-2.6-"):
        tokens = ceil(tokens * _IMAGE_26_MULTIPLIER.get(quality, 1))
    return _eur_nanos(Decimal(tokens) * 30 / 1_000_000)


def openai_model(entity, component):
    if type(entity).__module__ != f"homeassistant.components.openai_conversation.{component}":
        return None
    return getattr(getattr(entity, "subentry", None), "data", {}).get("chat_model")


def text_cost(model, statistics):
    """Estimate standard uncached list pricing from original provider token counts."""
    if model != _LUNA or not statistics:
        return None
    usd = Decimal(0)
    for count_in, count_out in statistics:
        if count_in <= 272_000:
            rate_in, rate_out = Decimal("0.10"), Decimal("0.50")
        else:
            rate_in, rate_out = Decimal("0.20"), Decimal("0.75")
        usd += (count_in * rate_in + count_out * rate_out) / 1_000_000
    return _eur_nanos(usd)


def conversation_pricing(entity):
    """Capture only pricing-relevant options from an actual OpenAI HA entity."""
    model = openai_model(entity, "conversation")
    if model is None:
        return None
    options = entity.subentry.data
    tier = options.get("service_tier") or "auto"
    if not isinstance(tier, str):
        tier = "unknown"
    optional_fees = bool(options.get("web_search") or options.get("code_interpreter"))
    return model, tier, optional_fees


def conversation_cost(pricing, statistics):
    """Return a standard-list estimate plus any outstanding billing uncertainty."""
    if pricing is None:
        return None, False
    model, tier, optional_fees = pricing
    if tier not in {"auto", "default"}:
        # The HA trace does not say which tier actually served this call.
        return None, False
    return text_cost(model, statistics), tier == "auto" or optional_fees


def duration_cost(model, seconds):
    usd_per_minute = {
        "gpt-transcribe": Decimal("0.0045"),
        "gpt-4o-transcribe": Decimal("0.006"),
        "gpt-4o-mini-transcribe": Decimal("0.003"),
    }.get(model)
    if seconds is None or seconds <= 0 or usd_per_minute is None:
        return None
    return _eur_nanos(Decimal(str(seconds)) * usd_per_minute / 60)


def conversation_token_usage(context_id):
    """Read only the ephemeral HA trace from our own service context."""
    try:
        from homeassistant.components.conversation.trace import async_get_traces
        traces = async_get_traces()
    except (AttributeError, ImportError):
        return []
    for trace in reversed(traces):
        try:
            events = trace.as_dict()["events"]
            if not events or events[0]["event_type"] != "async_process":
                continue
            context = events[0]["data"]["context"]
            trace_context_id = context.get("id") if isinstance(context, dict) else getattr(context, "id", None)
            if trace_context_id != context_id:
                continue
            stats = []
            for event in events:
                if event["event_type"] != "agent_detail":
                    continue
                values = event["data"].get("stats") or {}
                pair = (values.get("input_tokens"), values.get("output_tokens"))
                if all(type(count) is int and 0 <= count <= 2_000_000 for count in pair):
                    stats.append(pair)
            return stats
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return []
