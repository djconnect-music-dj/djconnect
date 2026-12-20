"""Real paired Raspberry Pi identities on the existing isolated HA TLS fixture."""

import asyncio
import json
import time
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import WSCloseCode, WSMsgType

from custom_components.djconnect.domain.profile.dj_settings import DJSettings
from custom_components.djconnect.persistence import persistence_service
from custom_components.djconnect.persistence.dj_settings import ProfileDJSettingsRepository
from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, pi_wss_policy
from custom_components.djconnect.paired_live_contract import PAIRED_LIVE_PATH, PI_BROADCAST_FRAME_LIMIT


async def probe_large_broadcast(client, actions, broadcast, authenticate, session_id, engine):
    """Keep actual pairing and snapshot ownership, with synthetic large contribution rows."""
    snapshot = engine.as_dict()
    moment_ids = [f"synthetic-large-{index}" for index in range(12)]
    current = moment_ids[4]
    snapshot["dj_moments"] = [
        {"moment_id": moment, "content": "é" * 14000} for moment in moment_ids
    ]
    snapshot["presentations"] = [{"source_moment_id": moment} for moment in moment_ids]
    snapshot["session_flow"]["items"] = [{"moment_id": moment} for moment in moment_ids]
    snapshot["native_delivery"].update(
        current_moment_id=current,
        active_flow_moment_ids=moment_ids,
        admissions=[{"moment_id": moment, "active_flow_display_allowed": True} for moment in moment_ids],
    )
    assert len(json.dumps(snapshot, ensure_ascii=False).encode()) > PI_BROADCAST_FRAME_LIMIT

    measured = {}
    with patch.object(engine, "as_dict", return_value=snapshot):
        for route, path, command, limit in (
            ("actions_snapshot", actions, "djconnect/read", FRAME_LIMIT),
            ("live_subscribe", broadcast, "djconnect/session/broadcast/subscribe", PI_BROADCAST_FRAME_LIMIT),
            ("live_recover", broadcast, "djconnect/session/broadcast/recover", PI_BROADCAST_FRAME_LIMIT),
        ):
            async with client.ws_connect(path) as socket:
                accepted = await authenticate(socket, command=route == "actions_snapshot")
                assert accepted["type"] == "auth_ok"
                frame = {"id": 1, "type": command, "session_id": session_id}
                if route == "actions_snapshot":
                    frame = {"id": 1, "type": command, "operation": "session/broadcast/snapshot",
                             "payload": {"session_id": session_id}}
                elif route == "live_recover":
                    frame["recovery_cursor"] = "unused-synthetic-cursor-".ljust(40, "x")
                await socket.send_json(frame)
                text = await socket.receive_str(timeout=5)
                measured[route] = len(text.encode())
                reply = json.loads(text)
                assert reply["id"] == 1 and reply["success"] is True, reply.get("error")
                assert measured[route] <= limit
                result = reply["result"]
                assert result["session_id"] == session_id
                if route != "actions_snapshot":
                    assert result["subscription_id"] and result["recovery_cursor"] is not None
                if route == "live_recover":
                    assert result["recovery"] == "snapshot_required"
                compact = result["snapshot"]
                for key in ("session", "playback", "broadcast"):
                    assert compact[key] == snapshot[key]
                ids = [row["moment_id"] for row in compact["dj_moments"]]
                assert current in ids and len(ids) < len(moment_ids)
                assert [row["moment_id"] for row in compact["session_flow"]["items"]] == ids
                assert compact["native_delivery"]["active_flow_moment_ids"] == ids
                assert compact["native_delivery"]["current_moment_id"] == current
                if route == "actions_snapshot":
                    await socket.send_json({
                        **frame, "id": 2, "payload": {"session_id": "unbound-session"},
                    })
                    denied = await socket.receive_json(timeout=4)
                    assert denied["id"] == 2 and denied["status"] == 404 and not denied["success"]
                if route == "live_recover":
                    callback, _ = engine._subscribers[result["subscription_id"]]
                    callback({
                        "event_type": "session_flow_updated",
                        "session_id": session_id,
                        "payload": {"session_flow": {"items": snapshot["dj_moments"]}},
                    })
                    closed = await socket.receive(timeout=5)
                    assert (closed.type, closed.data) == (WSMsgType.CLOSE, WSCloseCode.MESSAGE_TOO_BIG)
    return measured


async def probe(hass, client, secure, session_id, entries, storage, state, new_id,
                apple_identity, apple_token):
    cases = []
    manager = hass.data["djconnect"]["session_runtime_manager"]
    manager._settings_repository = ProfileDJSettingsRepository(persistence_service(hass))
    actions = secure + "/api/djconnect/v1/actions/paired"
    broadcast = secure + PAIRED_LIVE_PATH

    async def paired(entry):
        identity = {"device_id": entry.data["device_id"], "client_type": "raspberry_pi"}
        # The existing completed-entry pairing endpoint uses the selected
        # integration runtime. Select the corresponding setup slot in the lab.
        registry = hass.data["djconnect"]
        selected = registry["runtime"]
        registry["runtime"] = registry[entry.entry_id]
        try:
            async with client.post(secure + "/api/djconnect/v1/pair", json={
                **identity, "pair_code": entry.data["pair_code"],
            }) as response:
                result = await response.json()
                if response.status != 200 or not result.get("success"):
                    print({"pair_status": response.status, "error": result.get("error")})
                    raise AssertionError("isolated Pi pairing failed")
        finally:
            registry["runtime"] = selected
        return identity, result["device_token"]

    async with client.get(secure + "/api/djconnect/v1/capabilities") as advertised:
        metadata = await advertised.json()
    assert metadata["hybrid_transport"]["client_policy"]["raspberry_pi"] == pi_wss_policy()
    assert "raspberry_pi" in metadata["session_broadcast"]["paired_owner_websocket"]["client_types"]
    cases.append("advertised_pi_policy_matches_socket")

    own, token = await paired(entries[0])
    other, other_token = await paired(entries[1])

    async def auth(socket, identity, secret, *, command=True, browser_identity=None):
        required = await socket.receive_json(timeout=4)
        assert required["type"] == "auth_required"
        await socket.send_json({
            "type": "auth", "protocol_version": 1, **(browser_identity or identity),
            "device_token": secret, **({"audience": "paired_owner_actions"} if command else {}),
        })
        return await socket.receive_json(timeout=4)

    async def request(socket, command, **fields):
        await socket.send_json({"id": fields.pop("id", 1), "type": command, **fields})
        return await socket.receive_json(timeout=5)

    for path, is_action in ((actions, True), (broadcast, False)):
        for mismatch in (other, {**own, "client_type": "ios"}):
            async with client.ws_connect(path) as socket:
                denied = await auth(socket, own, token, command=is_action, browser_identity=mismatch)
                assert denied["type"] == "auth_invalid", denied
    cases.append("wrong_device_and_client_type_rejected")

    async with client.ws_connect(broadcast) as socket:
        accepted = await auth(socket, own, token, command=False)
        assert accepted["type"] == "auth_ok", accepted
        subscribed = await request(socket, "djconnect/session/broadcast/subscribe", session_id=session_id)
        assert subscribed["success"], subscribed
        cursor = subscribed["result"]["recovery_cursor"]
        await manager.async_update_presence(
            owner_profile_id="profile-a", session_id=session_id, selected_presence="music_only",
        )
        for _ in range(4):
            update = await socket.receive_json(timeout=4)
            assert update["type"] == "event" and update["event_type"] == "djconnect/session/broadcast", update
            if update["data"].get("event_type") == "presence_changed":
                break
        assert update["data"]["event_type"] == "presence_changed", update
    async with client.ws_connect(broadcast) as socket:
        assert (await auth(socket, own, token, command=False))["type"] == "auth_ok"
        recovered = await request(socket, "djconnect/session/broadcast/recover",
                                  session_id=session_id, recovery_cursor=cursor)
        assert recovered["success"] and recovered["result"]["session_id"] == session_id, recovered
    cases.append("paired_broadcast_subscribe_and_reconnect_recovery")

    async with client.ws_connect(broadcast) as socket:
        assert (await auth(socket, other, other_token, command=False))["type"] == "auth_ok"
        denied = await request(socket, "djconnect/session/broadcast/recover",
                               session_id=session_id, recovery_cursor=cursor)
        assert not denied["success"], denied
    cases.append("other_profile_cannot_recover")

    broadcast_frame_bytes = await probe_large_broadcast(
        client, actions, broadcast, partial(auth, identity=own, secret=token),
        session_id, manager.current_active("profile-a").broadcast,
    )
    cases.append("oversized_pi_broadcast_actions_subscribe_and_recovery_fit")

    async with client.ws_connect(actions) as socket:
        context = await auth(socket, own, token)
        assert context["type"] == "auth_ok" and context["pi_wss"] == pi_wss_policy(), context
        assert context["commands"] == metadata["hybrid_transport"]["commands"]
        assert context["action_operations"] == pi_wss_policy()["action_operations"]
        assert context["read_operations"] == pi_wss_policy()["read_operations"]
        active = await request(socket, "djconnect/read", operation="session/active", payload={})
        assert active["success"] and active["result"]["session"]["session_id"] == session_id, active
        status = await request(socket, "djconnect/read", id=2, operation="command", payload={"command": "status"})
        assert status["success"], status
        for rid, (operation, payload, expected) in enumerate((
            ("session/active", {"profile_id": "profile-pi-b"}, "profile_device_mismatch"),
            ("command", {"command": "next"}, "unsupported_command"),
        ), start=3):
            denied = await request(socket, "djconnect/read", id=rid, operation=operation, payload=payload)
            assert denied["error"]["code"] == expected, denied

        playlist_uri = "spotify:playlist:" + "p" * 22
        track_uri = "spotify:track:" + "t" * 22
        media_start_baseline = state["mutations"]
        start_bodies_before = len(state["playback_start_bodies"])
        for index, (command, value) in enumerate((
            ("start_playlist", playlist_uri),
            ("play_context_at", {"context_uri": playlist_uri, "uri": track_uri}),
        )):
            rid = 20 + index * 4
            assert command in context["pi_wss"]["action_commands"]
            payload = {"command": command, "value": value, "session_id": session_id}
            intent = {
                "contract_version": 1, "operation_id": new_id(),
                "operation_epoch": context["operation_epoch"], "operation": "command",
            }
            denied = await request(socket, "djconnect/read", id=rid, operation="command", payload=payload)
            assert denied["error"]["code"] == "unsupported_command", denied
            denied = await request(socket, "djconnect/operation/execute", id=rid + 1,
                                   **intent, payload={**payload, "session_id": "wrong-session"})
            assert denied["error"]["code"] == "session_context_changed", denied
            assert state["mutations"] == media_start_baseline + index
            started = await request(socket, "djconnect/operation/execute", id=rid + 2,
                                    **intent, payload=payload)
            assert started["success"] and started["result"]["operation_receipt"]["phase"] == "confirmed", started
            recovered = await request(socket, "djconnect/operation/execute", id=rid + 3,
                                      **intent, payload=payload)
            assert recovered["result"]["operation_receipt"]["phase"] == "confirmed", recovered
            assert state["mutations"] == media_start_baseline + index + 1
        assert state["playback_start_bodies"][start_bodies_before:] == [
            {"context_uri": playlist_uri},
            {"context_uri": playlist_uri, "offset": {"uri": track_uri}},
        ]
        cases.append("pi_playlist_and_context_start_are_bound_wss_actions")

        settings = await request(socket, "djconnect/read", id=5, operation="profile/settings",
                                 payload={"contract_version": 3})
        assert settings["success"], settings
        subscribed = await request(socket, "djconnect/profile/settings/subscribe", id=6,
                                   contract_version=3, enabled=True)
        assert subscribed["success"] and subscribed["result"]["subscribed"], subscribed

        envelope = {"contract_version": 1, "operation_id": new_id(), "operation_epoch": context["operation_epoch"]}
        denied = await request(socket, "djconnect/operation/execute", id=7, **envelope,
                               operation="command", payload={"command": "reboot", "session_id": session_id})
        assert denied["error"]["code"] == "unsupported_command", denied

        mood_envelope = {**envelope, "operation_id": new_id()}
        mood_payload = {
            "contract_version": 1, "session_id": session_id, "selected_mood": "energy",
            "expected_mood_revision": manager.current_active("profile-a").mood_revision,
            "write_scope": "session_only",
        }
        mood = await request(socket, "djconnect/operation/execute", id=10, **mood_envelope,
                             operation="session/mood", payload=mood_payload)
        assert mood["success"] and mood["result"]["selected_mood"] == "energy", mood
        assert mood["result"]["operation_receipt"]["phase"] == "confirmed", mood
        assert manager.current_active("profile-a").selected_mood == "energy"
        stale = await request(socket, "djconnect/operation/execute", id=11, **{
            **mood_envelope, "operation_id": new_id(),
        }, operation="session/mood", payload={**mood_payload, "selected_mood": "party"})
        assert stale["status"] == 409 and stale["result"]["operation_receipt"]["phase"] == "rejected", stale

        async with client.post(secure + "/api/djconnect/v1/transport/operation", json={
            "identity": own, **mood_envelope, "operation": "session/mood", "payload": mood_payload,
        }, headers={"Authorization": "Bearer " + token, "X-DJConnect-Device-ID": own["device_id"]}) as rejected:
            assert rejected.status == 400
            assert (await rejected.json())["error"] == "unsupported_operation"
        settings = await request(socket, "djconnect/read", id=12, operation="profile/settings",
                                 payload={"contract_version": 3})
        before = settings["result"]["snapshot"]
        session = before["session"]
        settings_intent = {
            "contract_version": 3, "binding": settings["result"]["binding"], "operation_id": new_id(),
            "patch": {**DJSettings().as_dict(), "mood": "party"},
            "expected_defaults_revision": before["defaults_revision"],
            "expected_session": {key: session[key] for key in ("session_id", "generation", "revision")} if session else None,
        }
        await socket.send_json({"id": 13, "type": "djconnect/profile/settings/update", "payload": settings_intent})
        settings_frames = [await socket.receive_json(timeout=4), await socket.receive_json(timeout=4)]
        saved = next(frame for frame in settings_frames if frame["id"] == 13)
        assert saved["success"] and saved["result"]["snapshot"]["defaults"]["mood"] == "party", saved
        assert any(frame.get("event") == "profile/settings/changed" for frame in settings_frames)
        receipt = await request(socket, "djconnect/read", id=14, operation="profile/settings/operation",
                                payload={k: settings_intent[k] for k in ("contract_version", "binding", "operation_id")})
        assert receipt["success"], receipt

        observed = await request(socket, "djconnect/persona/reaction/observe", id=15, **mood_envelope,
                                 session_id=session_id)
        assert observed["error"]["code"] == "persona_reaction_unavailable", observed
        cases.append("shared_mood_and_settings_over_wss_only")

        status = await request(socket, "djconnect/operation/execute", id=16, **{
            **envelope, "operation_id": new_id(),
        }, operation="command", payload={"command": "status", "session_id": session_id})
        assert status["success"] and status["result"]["operation_receipt"]["phase"] == "confirmed", status

        wrong_session = await request(socket, "djconnect/operation/execute", id=9, **envelope,
                                      operation="command", payload={"command": "next", "session_id": "wrong-session"})
        assert wrong_session["error"]["code"] == "session_context_changed", wrong_session
        baseline = state["mutations"]
        state["token_gate"], state["token_entered"] = asyncio.Event(), asyncio.Event()
        await socket.send_json({"id": 8, "type": "djconnect/operation/execute", **envelope,
                                "operation": "command", "payload": {"command": "next", "session_id": session_id}})
        await asyncio.wait_for(state["token_entered"].wait(), 5)
    cases.append("bounded_command_and_session_scope")

    async with client.ws_connect(actions) as replacement:
        second = await auth(replacement, own, token)
        assert second["type"] == "auth_ok" and second["connection_id"] != context["connection_id"]
        original = await request(replacement, "djconnect/operation/status", **envelope)
        assert original["result"]["operation_receipt"]["phase"] == "accepted", original
        # The provider applies one effect but drops its acknowledgement.
        state["fail_after_effect"] = True
        state["token_gate"].set()
        for rid in range(2, 30):
            original = await request(replacement, "djconnect/operation/status", id=rid, **envelope)
            if original["result"]["operation_receipt"]["phase"] in {"confirmed", "unknown"}:
                break
            await asyncio.sleep(.05)
        assert original["result"]["operation_receipt"]["phase"] in {"confirmed", "unknown"}, original
        assert state["mutations"] == baseline + 1
        async with client.post(secure + "/api/djconnect/v1/transport/operation", json={
            "identity": own, **envelope, "operation": "command", "payload": {"command": "next", "session_id": session_id},
        }, headers={"Authorization": "Bearer " + token, "X-DJConnect-Device-ID": own["device_id"]}) as rejected:
            assert rejected.status == 400
        assert state["mutations"] == baseline + 1
    cases.append("disconnect_after_send_reconciles_original_without_https_retry")

    async with client.ws_connect(actions) as socket:
        context = await auth(socket, other, other_token)
        denied = await request(socket, "djconnect/operation/execute", contract_version=1,
                               operation_id=new_id(), operation_epoch=context["operation_epoch"],
                               operation="session/mood", payload={**mood_payload,
                                   "selected_mood": "chill",
                                   "expected_mood_revision": manager.current_active("profile-a").mood_revision})
        assert not denied["success"], denied
        assert manager.current_active("profile-a").selected_mood == "party"
    cases.append("other_profile_cannot_change_active_mood")

    from custom_components.djconnect import pipeline
    from custom_components.djconnect.playback_observation import PlaybackObservationManager
    from custom_components.djconnect.spotify_backend import SpotifyBackend

    artist_id, other_id = "a" * 22, "b" * 22
    media = "spotify:track:" + "c" * 22
    artists = [{"id": artist_id, "name": "Qualified artist"}, {"id": other_id, "name": "Other artist"}]
    requests = []

    async def genre_source(backend, method, path):
        requests.append((method, path))
        if path == "/me/player":
            return {"is_playing": True, "item": {"name": "Fixture recording", "uri": media, "artists": artists}}
        assert path == f"/artists/{artist_id}"
        return {"id": artist_id, "genres": ["synth-pop"]}

    async def fallback_text(hass, *, fallback_text, **kwargs):
        return fallback_text

    await manager.async_update_playback_projection(owner_profile_id="profile-a", session_id=session_id,
        state="playing", media_identity=media, title="Fixture recording", artist="Qualified artist, Other artist")
    observer = PlaybackObservationManager(hass)
    observed = SimpleNamespace(session_id=session_id, moment_catalog_observed_at=time.monotonic(), moment_catalog={
        "uri": media, "title": "Fixture recording", "artist": "Qualified artist, Other artist",
        "artist_credits": artists, "artist_ids": [artist_id, other_id],
    })
    observer._spotify_sessions["profile-a"] = observed
    with (patch.dict(hass.data["djconnect"], playback_observation_manager=observer),
          patch.object(SpotifyBackend, "_request", genre_source),
          patch.object(pipeline, "_assist_context", return_value={"agent_id": "fixture_only"}),
          patch.object(pipeline, "realize_session_narration", fallback_text)):
        async with client.ws_connect(actions) as socket:
            context = await auth(socket, own, token)
            payload = {"contract_version": 1, "session_id": session_id}
            menu = await request(socket, "djconnect/read", operation="ask_dj/moments", payload=payload)
            genre = next(row for row in menu["result"]["types"] if row["type_id"] == "genre_context")
            assert genre["available"] and requests == [], genre
            operation_id = new_id()
            result = await request(socket, "djconnect/operation/execute", id=2, contract_version=1,
                operation="ask_dj/moments/request", operation_epoch=context["operation_epoch"], operation_id=operation_id,
                payload={**payload, "subject_ref": genre["subject"]["subject_ref"], "type_id": "genre_context"})
            assert result["success"] and result["result"]["state"] == "accepted", result
            moment = result["result"]["result"]["moment"]
            assert moment["source_attribution"]["url"] == f"https://open.spotify.com/artist/{artist_id}"
            assert "synth-pop" in moment["content"] and "Other artist" not in moment["content"]
            status = await request(socket, "djconnect/read", id=3, operation="ask_dj/moments/status",
                payload={**payload, "operation_id": operation_id})
            assert status["result"]["state"] == "accepted" and status["result"]["moment_id"] == moment["moment_id"], status
            assert requests == [("GET", "/me/player"), ("GET", f"/artists/{artist_id}")]
    cases.append("genre_context_qualified_credited_artist_request_and_status")

    await probe_profile_operations(
        hass, manager, client, secure, actions, auth, request, new_id, session_id,
        own, token, other, other_token, apple_identity, apple_token, entries[0],
    )
    cases.extend(("pi_history_matches_https_direction_and_cursor", "pi_ask_dj_revision_and_clear_scope",
                  "pi_discovery_feedback_reconciles_original_receipt",
                  "new_pi_operations_are_disjoint_from_apple_and_paired_https"))

    async with client.ws_connect(actions) as action_socket, client.ws_connect(broadcast) as live_socket:
        assert (await auth(action_socket, own, token))["type"] == "auth_ok"
        assert (await auth(live_socket, own, token, command=False))["type"] == "auth_ok"
        await storage.async_upsert_device(own["device_id"], "raspberry_pi", linked_profile_id="profile-pi-b")
        for socket in (action_socket, live_socket):
            assert (await socket.receive_json(timeout=5))["type"] == "auth_invalid"
    cases.append("profile_rebinding_withdraws_both_sockets")

    hass.data["djconnect"].pop(entries[0].entry_id)
    for path, is_action in ((actions, True), (broadcast, False)):
        async with client.ws_connect(path) as socket:
            assert (await auth(socket, own, token, command=is_action))["type"] == "auth_invalid"
    cases.append("revoked_pairing_cannot_reconnect")
    return {"result": "PASS", "cases": cases, "broadcast_frame_bytes": broadcast_frame_bytes,
            "fixture_mutations": state["mutations"] - baseline,
            "client_type": "raspberry_pi", "transport": "real_local_ha_tls",
            "cloudflare_and_physical_pi": "NOT_RUN"}


async def probe_profile_operations(hass, manager, client, secure, actions, auth, request,
                                   new_id, session_id, own, token, other, other_token,
                                   apple_identity, apple_token, entry):
    from custom_components.djconnect import music_discovery
    from custom_components.djconnect.music_dna import MusicDNAManager
    from custom_components.djconnect.profile_context import async_apply_profile_context

    runtime = hass.data["djconnect"][entry.entry_id]
    headers = {"Authorization": "Bearer " + token, "X-DJConnect-Device-ID": own["device_id"]}
    for index in range(4):
        await manager.async_update_playback_projection(
            owner_profile_id="profile-a", session_id=session_id, state="playing",
            media_identity="spotify:track:" + str(index) * 22, title=f"Fixture track {index}",
            artist="Fixture artist", duration_ms=120000, position_ms=0,
        )
    tail_payload = {"session_id": session_id, "window": "tail", "limit": 1,
                    "history_contract_version": 2}
    history = hass.data["djconnect"]["ask_dj_history_manager"]
    await history.async_clear("profile:profile-a")
    await history.async_append_exchange("profile:profile-a", {
        "client_message_id": "pi-profile-history-fixture", "text": "Private fixture question",
    }, {"text": "Private fixture reply"})

    owner_payload = dict(own)
    await async_apply_profile_context(hass, runtime, owner_payload, request_source="pi_wss_fixture")
    runtime.memory = MusicDNAManager(hass)
    await runtime.memory.async_set_enabled(runtime, True, owner_payload)
    cache_context = await music_discovery._music_dna_context(runtime, owner_payload, user_id=None)
    cache_key = music_discovery._cache_key(cache_context)
    item = {"id": "disc-fixture", "kind": "track", "title": "Fixture discovery track",
            "subtitle": "Fixture artist", "uri": "spotify:track:" + "x" * 22}
    runtime.music_discovery_cache = {cache_key: {"response": {"sections": [
        {"id": "new_for_you", "items": [item]},
    ]}}}
    feedback = {"feedback": "hide_artist", "discovery_item_id": item["id"], "section_id": "new_for_you"}
    async with client.ws_connect(actions) as socket:
        context = await auth(socket, own, token)
        assert {"session/history", "ask_dj/history"} <= set(context["read_operations"])
        assert "music_discovery/feedback" in context["action_operations"]

        async def read(rid, operation, payload):
            return await request(socket, "djconnect/read", id=rid, operation=operation, payload=payload)

        tail = (await read(1, "session/history", tail_payload))["result"]
        older = {**tail_payload, "window": "before", "anchor_entry_id": tail["entries"][0]["entry_id"],
                 "revision": tail["revision"]}
        first = (await read(2, "session/history", older))["result"]
        assert first["has_earlier"] and first["window_limit"] == 1, first
        second_request = {**older, "cursor": first["previous_cursor"]}
        second = (await read(3, "session/history", second_request))["result"]
        assert second["entries"][-1]["order"] < first["entries"][0]["order"]
        https_params = {**own, **{key: str(value) for key, value in second_request.items() if key != "session_id"}}
        async with client.get(secure + f"/api/djconnect/v1/session/history/{session_id}",
                              headers=headers, params=https_params) as response:
            https_page = await response.json()
            assert response.status == 200, (response.status, https_page.get("error"))
            for key in ("entries", "revision", "window", "anchor_entry_id", "window_limit",
                        "has_earlier", "scanned_order_min", "scanned_order_max"):
                assert https_page[key] == second[key], key
        wrong_direction = await read(4, "session/history", {**second_request, "window": "after"})
        assert wrong_direction["status"] == 409, wrong_direction
        wrong_owner = await read(5, "session/history", {**older, "profile_id": "profile-pi-b"})
        assert wrong_owner["status"] == 403, wrong_owner

        page = (await read(6, "ask_dj/history", {"clear_revision": 0}))["result"]
        assert page["owner_profile_id"] == "profile-a" and page["ask_dj_clear_required"] is True
        assert page["history_scope"] == "profile" and len(page["messages"]) == 2, page
        current = (await read(7, "ask_dj/history", {"since_revision": page["history_revision"],
                                                   "clear_revision": page["clear_revision"]}))["result"]
        assert not current["messages"] and current["ask_dj_clear_required"] is False, current
        private = await read(8, "ask_dj/history", {"privacy_mode": "shared"})
        assert private["status"] == 403 and "messages" not in private.get("result", {}), private

        intent = {"contract_version": 1, "operation_epoch": context["operation_epoch"], "operation_id": new_id()}
        response = await request(socket, "djconnect/operation/execute", id=9,
                                 operation="music_discovery/feedback", payload=feedback, **intent)
        assert response.get("result", {}).get("music_dna_feedback_recorded") is True, response
        receipt = response["result"]["operation_receipt"]
        assert receipt["phase"] == "confirmed" and receipt["operation_id"] == intent["operation_id"]
        memory = runtime.memory.data["memories"][cache_context["music_dna_key"]]
        blocked = list(memory["blocked_artists"])
        assert blocked[0]["name"] == item["subtitle"]
        assert not runtime.music_discovery_cache[cache_key]["response"]["sections"]

    async with client.ws_connect(actions) as socket:
        assert (await auth(socket, own, token))["type"] == "auth_ok"
        status = await request(socket, "djconnect/operation/status", **intent)
        assert status["result"]["operation_receipt"]["phase"] == "confirmed", status
        duplicate = await request(socket, "djconnect/operation/execute", id=2,
                                  operation="music_discovery/feedback", payload=feedback, **intent)
        assert duplicate["result"]["result_available"] is False and memory["blocked_artists"] == blocked
        assert duplicate["result"]["operation_receipt"]["operation_id"] == receipt["operation_id"]

    async with client.ws_connect(actions) as socket:
        assert (await auth(socket, other, other_token))["type"] == "auth_ok"
        denied = await request(socket, "djconnect/read", operation="session/history", payload=older)
        assert denied["status"] == 404, denied
        own_history = await request(socket, "djconnect/read", id=2, operation="ask_dj/history", payload={})
        assert own_history["result"]["owner_profile_id"] == "profile-pi-b"
        assert not own_history["result"]["messages"]
        status = await request(socket, "djconnect/operation/status", id=3, **intent)
        assert status["error"]["code"] == "operation_context_changed" and "result" not in status, status

    async with client.ws_connect(actions) as socket:
        apple = await auth(socket, apple_identity, apple_token)
        for rid, operation in enumerate(("session/history", "ask_dj/history"), 1):
            assert operation not in apple["read_operations"]
            result = await request(socket, "djconnect/read", id=rid, operation=operation, payload={})
            assert result["error"]["code"] == "unsupported_read", result
        assert "music_discovery/feedback" not in apple["action_operations"]
        result = await request(socket, "djconnect/operation/execute", id=3, **intent,
                               operation="music_discovery/feedback", payload=feedback)
        assert result["error"]["code"] == "unsupported_operation", result

    for path, body in (
        ("read", {"contract_version": 1, "operation": "ask_dj/history", "payload": {}}),
        ("operation", {**intent, "operation": "music_discovery/feedback", "payload": feedback}),
    ):
        async with client.post(secure + "/api/djconnect/v1/transport/" + path,
                               headers=headers, json={**body, "identity": own}) as response:
            assert response.status == 400 and (await response.json())["error"] == "unsupported_operation"
