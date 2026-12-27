"""One exact iPhone or iPad playback cover, directly from the paired Core."""
from __future__ import annotations

import base64
import re

from .direct_rich_frame import _date_us, _qualified_rich_artwork
from .live_activity_target_wire import PLAYBACK_UPDATE_SCOPE
from .native_live_activity_consent import live_activity_consent_generation
from .passive_session import _music
from .surface_push_contract import require

FIELDS = {"activity_id", "presentation_id", "presentation_generation",
          "registration_operation_id", "revision", "item_id"}
_DENIED = "activity_cover_not_current"
_MISSING = "activity_cover_unavailable"


async def read_cover(controller, payload, headers):
    require(type(payload["revision"]) is int and 0 < payload["revision"] <= 2**53 - 1
            and all(type(payload[k]) is str and 0 < len(payload[k]) <= 128 for k in FIELDS - {"revision"})
            and re.fullmatch("[a-f0-9]{24}", payload["item_id"]), "invalid_request")
    pair = controller.neutral._activity_pair(headers)
    try:
        scope = controller.neutral._pair_key(pair)
        target = controller.confirmed.get((scope, payload["activity_id"]))
        require(pair.client_type == "ios" and target is not None
                and target.original["platform"] in ("ios", "ipados")
                and target.original.get("update_scope") == PLAYBACK_UPDATE_SCOPE
                and payload["registration_operation_id"] == target.original["operation_id"]
                and all(payload[k] == target.original[k] for k in ("presentation_id", "presentation_generation")),
                _DENIED, 403)
        updates = target.updates
        require(updates is not None, _DENIED, 403)

        def matches(update):
            return (update is not None and update.revision == payload["revision"]
                    and update.playback["item_id"] == payload["item_id"])

        update = updates.accepted_playback
        if not matches(update):
            update = updates.dispatching_playback
        require(matches(update), _DENIED, 403)
        pair.activity_cache_continuity = True

        def current():
            updates._owned()
            awaiting_receipt = (updates.dispatching_playback is update
                                and controller.neutral._wall_ms() < update.deadline_ms)
            require(pair.current() and (updates.accepted_playback is update or awaiting_receipt)
                    and updates._event_current(update) and controller.neutral._wall_ms() < update.stale_ms
                    and controller._purpose(pair, target.display, update.operation_id) is updates.purpose,
                    _DENIED, 403)
            return True

        current()
        await live_activity_consent_generation(pair, service_current=current, expected=target.consent)
        current()
        # ActivityKit can publish the frame before Relay's acceptance reaches Core.
        # The pending response contains no artwork and cannot authorize a download.
        require(updates.accepted_playback is update, "activity_cover_receipt_pending", 409)
        context = updates.purpose.context
        active = context.manager.current_active(context.owner)
        now = controller.service.monotonic()
        music, _ = _music(updates.broadcast, now)
        require(active is not None and active.broadcast is updates.broadcast and music is not None
                and music["item_id"] == payload["item_id"], _DENIED, 403)
        covers, assets, _ = _qualified_rich_artwork(context, active, None, music, now, update.stale_ms)
        cover = next((c for c in covers if c["slot"] == "now_playing"
                      and c["subject"]["uri"] == music["subject_uri"]), None)
        require(cover is not None, _MISSING, 404)
        body, mime = assets[cover["asset_id"]]
        end = min(update.stale_ms, _date_us(cover["expires_at"]) // 1000)
        require(0 < len(body) <= 256_000 and controller.neutral._wall_ms() < end, _MISSING, 404)
        current()
        return dict(payload, contract_version=1, expires_at_ms=end, mime_type=mime,
                    width=cover["width"], height=cover["height"], bytes_sha256=cover["bytes_sha256"],
                    image_b64=base64.b64encode(body).decode("ascii"))
    finally:
        pair.retire()
