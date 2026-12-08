"""Additive producer metadata; discovery never grants transport authority."""

import json

from .hybrid_local_policy import transport_security_policy

FRAME_LIMIT = 65_536


APPLE_ACTION_CLIENTS = ("ios", "macos", "watchos")
MOMENTS_READ_OPERATIONS = frozenset({"ask_dj/moments", "ask_dj/moments/status"})
MOMENTS_ACTION_OPERATIONS = frozenset({"ask_dj/moments/request", "ask_dj/moments/cancel"})
ACTION_OPERATIONS = frozenset(
    {
        "command",
        "ask_dj/message",
        "track_insight",
        "session/mood",
        "session/presence",
        "session/persona",
        "session/speech/play",
        "speech/preview",
        "session/persona/reaction",
        "session/persona/reaction/cancel",
    }
) | MOMENTS_ACTION_OPERATIONS
READ_OPERATIONS = frozenset(
    {
        "session/active",
        "session/broadcast/snapshot",
        "session/broadcast/recover",
        "session/forecast",
        "profile/settings",
        "profile/settings/operation",
    }
) | MOMENTS_READ_OPERATIONS
PI_READ_OPERATIONS = READ_OPERATIONS | {"command"}

# No arbitrary HA service, device firmware, administrative or retired-client action.
COMMANDS = frozenset(
    {
        "devices",
        "set_output",
        "queue",
        "playlists",
        "search_playlists",
        "search_tracks",
        "search_albums",
        "search_media",
        "status",
        "play",
        "play_uris",
        "pause",
        "next",
        "previous",
        "set_volume",
        "volume_delta",
        "save_current_track",
        "set_current_track_favorite",
        "toggle_current_track_favorite",
        "recently_played",
        "artist_recommendations",
        "listening_profile",
        "set_shuffle",
        "set_repeat",
        "seek_relative",
        "ask_dj_play_recommendation",
        "ask_dj_play_recommendation_on_output",
        "ask_dj_play_request_on_output",
        "ask_dj_followup_response",
        "ask_dj_message",
    }
)

PI_WSS_ACTION_COMMANDS = COMMANDS | {"start_playlist", "play_context_at"}

# Pi additionally supports a read envelope for this subset of the shared commands.
PI_READ_COMMANDS = frozenset({
    "status", "devices", "queue", "playlists", "search_tracks", "search_albums",
    "search_playlists", "search_media",
})
SOCKET_COMMANDS = (
    "djconnect/read",
    "djconnect/operation/execute",
    "djconnect/operation/status",
    "djconnect/profile/settings/update",
    "djconnect/profile/settings/subscribe",
    "djconnect/persona/reaction/observe",
)


def pi_wss_policy():
    return {
        "requires_authenticated_tls": True,
        "commands": list(SOCKET_COMMANDS),
        "read_operations": sorted(PI_READ_OPERATIONS),
        "action_operations": sorted(ACTION_OPERATIONS),
        "read_commands": sorted(PI_READ_COMMANDS),
        "action_commands": sorted(PI_WSS_ACTION_COMMANDS),
        "after_send_retry": "reconcile_original_operation_only",
    }


def _encode_frame(item):
    return json.dumps(item, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _active_session_frames(item, *, watch):
    """Preserve the live session and original authority for retained contributions."""
    session = (item.get("result") or {}).get("session")
    if not session or not item.get("success"):
        return
    broadcast = session["broadcast"]
    delivery = broadcast.get("native_delivery") or {}
    flow = broadcast["session_flow"]
    speech = broadcast.get("session_speech") or {}
    current = delivery.get("current_moment_id")
    flow_ids = [
        moment_id for moment_id in dict.fromkeys(delivery.get("active_flow_moment_ids", []))
        if moment_id != current
    ][:8 if watch else 24]
    preferred = ([current] if current else []) + flow_ids

    # Drop whole contributions with their admission and speech data as the frame
    # fills up. Preserve the published order and source fields of retained rows.
    for count in range(len(preferred), -1, -1):
        kept = set(preferred[:count])
        compact = dict(broadcast)
        if watch:
            compact = {
                key: broadcast[key]
                for key in ("session", "planner", "playback", "broadcast")
                if key in broadcast
            }
        else:
            compact["presentations"] = [
                row for row in broadcast.get("presentations", [])
                if row.get("source_moment_id") in kept
            ]
        compact["session_flow"] = {
            **flow,
            "items": [
                row for row in flow["items"]
                if row.get("moment_id") in kept or (not watch and not row.get("moment_id"))
            ],
        }
        compact["dj_moments"] = [
            {key: value for key, value in row.items() if key not in {"artwork", "actions"}}
            if watch else row
            for row in broadcast.get("dj_moments", [])
            if row["moment_id"] in kept
        ]
        if delivery:
            compact["native_delivery"] = {
                **delivery,
                "current_moment_id": current if current in kept else None,
                "active_flow_moment_ids": [moment_id for moment_id in flow_ids if moment_id in kept],
                "admissions": [
                    row for row in delivery["admissions"] if row["moment_id"] in kept
                ],
            }
        if speech:
            compact["session_speech"] = {
                **speech,
                "moments": [
                    row for row in speech["moments"]
                    if row["reference"].get("moment_id") in kept
                ],
            }
        planner = session["planner"]
        if watch:
            planner = {"planning_horizon_minutes": planner["planning_horizon_minutes"]}
        elif "output" in planner:
            planner = {**planner, "output": {**planner["output"], "session_flow": compact["session_flow"]}}
        result = {"success": True} if watch else item["result"]
        yield {
            **item,
            "result": {**result, "session": {**session, "planner": planner, "broadcast": compact}},
        }


_PLAYLIST_ROW_ALIASES = {
    "title": "name",
    "display_title": "name",
    "subtitle": "owner",
    "value": "uri",
    "playlist_uri": "uri",
    "imageUrl": "image_url",
    "album_image_url": "image_url",
    "albumImageUrl": "image_url",
    "album_art_url": "image_url",
    "media_image_url": "image_url",
    "entity_picture": "image_url",
    "thumbnail_url": "image_url",
}


def _pi_playlist_frame(item):
    """Keep distinct metadata and every row while removing redundant aliases."""
    result = item.get("result") or {}
    playlists = result.get("playlists")
    if not item.get("success") or not isinstance(playlists, list):
        return None

    compact = dict(result)
    if compact.get("items") == playlists:
        compact.pop("items")
    for alias in ("data", "result"):
        container = compact.get(alias)
        if not isinstance(container, dict):
            continue
        remaining = {
            key: value for key, value in container.items()
            if key not in {"items", "playlists"} or value != playlists
        }
        if remaining:
            compact[alias] = remaining
        else:
            compact.pop(alias)

    compact["playlists"] = [
        {
            key: value for key, value in row.items()
            if (primary := _PLAYLIST_ROW_ALIASES.get(key)) not in row or row[primary] != value
        } if isinstance(row, dict) else row
        for row in playlists
    ]
    return {**item, "result": compact}


def bounded_frame(item, *, active_session_client=None, pi_playlist_read=False):
    """Bound the wire response, keeping the original payload when it fits."""
    encoded = _encode_frame(item)
    if len(encoded.encode()) <= FRAME_LIMIT:
        return encoded
    if active_session_client in {"ios", "watchos", "raspberry_pi"}:
        for compact in _active_session_frames(item, watch=active_session_client == "watchos"):
            encoded = _encode_frame(compact)
            if len(encoded.encode()) <= FRAME_LIMIT:
                return encoded
    if pi_playlist_read and (compact := _pi_playlist_frame(item)) is not None:
        encoded = _encode_frame(compact)
        if len(encoded.encode()) <= FRAME_LIMIT:
            return encoded
    receipt = (item.get("result") or {}).get("operation_receipt")
    minimal = {k: item[k] for k in ("id", "connection_id", "type")}
    if receipt is not None:
        minimal.update(
            success=receipt["phase"] == "confirmed",
            status=item["status"],
            result={
                "operation_receipt": {**receipt, "result_available": False},
                "result_available": False,
            },
        )
    else:
        minimal.update(success=False, status=413, error={"code": "projection_too_large"})
    return json.dumps(minimal, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def hybrid_transport_capability():
    return {
        "available": True,
        "version": 1,
        "requires_authenticated_tls": True,
        "transport_security": transport_security_policy(),
        "client_types": [*APPLE_ACTION_CLIENTS, "raspberry_pi"],
        "client_policy": {"raspberry_pi": pi_wss_policy()},
        "audience": "paired_owner_actions",
        "path": "/api/djconnect/v1/actions/paired",
        "auth": "paired_device_first_frame",
        "ha_credentials_issued": False,
        "commands": list(SOCKET_COMMANDS),
        "read_path": "/api/djconnect/v1/transport/read",
        "context_path": "/api/djconnect/v1/transport/context",
        "operation_path": "/api/djconnect/v1/transport/operation",
        "status_path": "/api/djconnect/v1/transport/operation/status",
        "recovery_path": "/api/djconnect/v1/session/broadcast/recovery",
        "lease_seconds": 300,
        "auth_timeout_seconds": 5,
        "revocation_check_seconds": 1,
        "heartbeat_seconds": 15,
        "frame_bytes": FRAME_LIMIT,
        "pending_limit": 8,
        "outgoing_queue_limit": 64,
        "connection_request_limit": 256,
        "connection_limit": 16,
        "paired_device_connection_limit": 2,
        "operation_identity": "uuidv7",
        "operation_lifetime_ms": 300000,
        "after_send_retry": "reconcile_original_operation_only",
        "cross_origin_redirects": "forbidden",
        "browser_origin": "same_https_origin_only",
        "native_adoption": "separate_consumer_qualification",
    }
