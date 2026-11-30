"""Original Core deadline offsets. Native clock mapping belongs to the receiver."""
from __future__ import annotations

from fractions import Fraction
from math import floor

from .direct_rich_frame import _date_us, _original_asset
from .direct_rich_wire import PURPOSE_MS, digest, require
from .native_moment_delivery import MomentDeliveryBoundary


def _bound(purpose, monotonic_deadline, utc_deadline_us, ceiling):
    elapsed_ms = 1000 * (Fraction(monotonic_deadline) - Fraction(purpose.mono_start))
    wall_ms = Fraction(utc_deadline_us, 1000) - 1000 * Fraction(purpose.wall_start)
    return max(0, min(ceiling, floor(elapsed_ms), floor(wall_ms)))


def _contribution_bound(purpose, broadcast, field, frame_bound):
    original_id = field["moment_id"]
    boundary = broadcast._moment_delivery_boundaries.get(original_id)
    moments = [moment for moment in broadcast.state.dj_moments if moment.moment_id == original_id]
    require(type(boundary) is MomentDeliveryBoundary and len(moments) == 1
        and boundary.published_at == field["published_at"], "rich_frame_unavailable", 503)
    utc_deadline = _date_us(field["expires_at"])
    # The qualified v1 field already clips its publication/source authority.
    # Its original publication wall anchor maps that smaller cap back into
    # Core's own domain. datetime serialization can round up a microsecond.
    deadline = Fraction(boundary.published_monotonic) + Fraction(
        utc_deadline - _date_us(boundary.published_at) - 1, 1_000_000)
    duration = min(120, moments[0].presentation_intent.maximum_duration_seconds)
    deadline = min(deadline, Fraction(boundary.published_monotonic) + duration)
    return _bound(purpose, deadline, utc_deadline, frame_bound)


def _now_playing_bound(purpose, broadcast, field, frame_bound):
    mono, _, original = broadcast.passive_observation
    require(original.item_id == field["item_id"], "rich_frame_unavailable", 503)
    return _bound(purpose, Fraction(mono) + 120, _date_us(field["expires_at"]), frame_bound)


def _artwork_bounds(purpose, context, descriptors, fields):
    if not descriptors:
        return []
    registry = context.pair.domain.get("session_images")
    result = []
    for descriptor in descriptors:
        asset = _original_asset(registry, descriptor)
        deadline = min(Fraction(asset["captured_monotonic"]) + 120, Fraction(asset["deadline"]))
        field_bound = fields[descriptor["slot"]]
        require(type(field_bound) is int, "rich_frame_unavailable", 503)
        offset = _bound(purpose, deadline, _date_us(descriptor["expires_at"]), field_bound)
        require(offset > 0, "rich_frame_unavailable", 503)
        result.append({"asset_id": descriptor["asset_id"], "deadline_offset_ms": offset})
    return result


def original_offsets(purpose, attempt, frame):
    """Bind every field to the initial authorize capture, including later reads."""
    original = purpose.original
    require(original.surface == "live_activity" and frame["binding_id"] == original.purpose_id
        and frame["generation"] == purpose.generation, "rich_frame_unavailable", 503)
    purpose_bound = _bound(purpose, purpose.mono_end, original.expires_ms * 1000, PURPOSE_MS)
    require(purpose_bound > 0, "rich_frame_unavailable", 503)
    broadcast = attempt.active.broadcast
    mono, _ = broadcast.passive_state_observed
    frame_bound = _bound(purpose, Fraction(mono) + 120, frame["expires_at_ms"] * 1000, purpose_bound)
    require(frame_bound > 0, "rich_frame_unavailable", 503)
    text, music = frame["contribution"], frame["now_playing"]
    fields = {
        "contribution": _contribution_bound(purpose, broadcast, text, frame_bound) if text else None,
        "now_playing": _now_playing_bound(purpose, broadcast, music, frame_bound) if music else None,
    }
    require(all(offset is None or offset > 0 for offset in fields.values()), "rich_frame_unavailable", 503)
    return {
        "anchor_id": digest(["DJC-DIRECT-RICH-ACTIVITY-CLOCK-V1", original.purpose_id,
            original.operation_id, purpose.generation]),
        "purpose_deadline_offset_ms": purpose_bound,
        "frame_deadline_offset_ms": frame_bound,
        "contribution_deadline_offset_ms": fields["contribution"],
        "now_playing_deadline_offset_ms": fields["now_playing"],
        "artwork_deadline_offsets": _artwork_bounds(purpose, attempt.context, frame["artwork"], fields),
    }
