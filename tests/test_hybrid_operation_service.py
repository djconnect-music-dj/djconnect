"""Operation service state/race units; domain and Store boundaries are explicit fixtures."""

import asyncio
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_ask_dj_contextual_dialogue as fixtures
from tests.test_transport_operation_journal import Store, identifier


def pi_broadcast_result():
    moment_ids = [f"moment-{index}" for index in range(12)]
    current = moment_ids[4]
    allowed = moment_ids[:-1]
    return {
        "success": True,
        "session_id": "session-1",
        "snapshot": {
            "session": {"session_id": "session-1", "runtime_state": "active"},
            "playback": {"item_id": "track-1", "state": "playing"},
            "broadcast": {"snapshot_watermark": 46},
            "session_flow": {
                "flow_id": "flow-1",
                "items": [{"kind": "playback"}] + [{"moment_id": moment} for moment in moment_ids],
            },
            "dj_moments": [{"moment_id": moment, "content": "é" * 14000} for moment in moment_ids],
            "presentations": [{"source_moment_id": moment} for moment in moment_ids],
            "native_delivery": {
                "session_id": "session-1",
                "revision": "source-revision",
                "current_moment_id": current,
                "current_silence_moment_id": allowed[-1],
                "active_flow_moment_ids": allowed,
                "admissions": [
                    {
                        "moment_id": moment,
                        "active_flow_display_allowed": moment in allowed,
                        "current_display_allowed": moment == current,
                    }
                    for moment in moment_ids
                ],
            },
            "session_speech": {"moments": [{"reference": {"moment_id": moment}} for moment in moment_ids]},
        },
    }


def pi_active_session_frame(moment_count=99, media_count=64):
    fixture = (Path(__file__).resolve().parents[1]
               / "examples/client_contracts/session_artwork_v1/transport-examples.json")
    cover = json.loads(fixture.read_text())["examples"]["album_story"]["projection"]
    session_id = cover["session_id"]
    playback = {"item_id": "track-1", "state": "playing", "position_ms": 12000}
    ids = [f"moment-{index}" for index in range(moment_count)]
    current = ids[-1]
    flow = {"items": [{"kind": "playback"}, *({"moment_id": moment} for moment in ids)]}
    broadcast = {
        "session": {"session_id": session_id, "runtime_state": "active"},
        "playback": playback,
        "broadcast": {"snapshot_watermark": 105},
        "session_flow": flow,
        "dj_moments": [{"moment_id": moment, "content": "é" * 1000} for moment in ids],
        "presentations": [{"source_moment_id": moment} for moment in ids],
        "native_delivery": {
            "session_id": session_id, "revision": "native-revision", "current_moment_id": current,
            "active_flow_moment_ids": ids,
            "admissions": [
                {"moment_id": moment, "current_display_allowed": moment == current,
                 "active_flow_display_allowed": True}
                for moment in ids
            ],
        },
        "session_speech": {"moments": [{"reference": {"moment_id": moment}} for moment in ids]},
        "session_media": [
            {**cover, "moment_id": moment,
             "artwork": {**cover["artwork"], "current_display_allowed": moment == current}}
            for moment in [*ids[:media_count - 1], current]
        ],
    }
    return {
        "id": 8, "connection_id": "pi-connection", "type": "result", "status": 200, "success": True,
        "result": {"success": True, "session": {
            "session_id": session_id, "owner_profile_id": "owner-profile", "runtime_state": "active",
            "planner": {"planning_horizon_minutes": 30, "output": {"session_flow": flow}},
            "broadcast": broadcast,
        }},
    }


class Authority:
    owner = "owner-fingerprint"
    device = "device-fingerprint"
    binding = "binding-fingerprint"
    revoked = False

    async def validate(self):
        if self.revoked:
            from custom_components.djconnect.transport_operations import OperationError

            raise OperationError("operation_context_changed", 403)

    def payload(self, value):
        return dict(value)


class OperationServiceTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.SharedDialogueTest.setUpClass()
        from custom_components.djconnect import hybrid_service

        cls.service = hybrid_service

    @classmethod
    def tearDownClass(cls):
        fixtures.SharedDialogueTest.tearDownClass()

    async def asyncSetUp(self):
        self.store = Store()
        self.manager = self.service.HybridOperations(object(), self.store)
        self.authority = Authority()
        self.request = {
            "contract_version": 1,
            "operation_id": identifier(int(time.time() * 1000)),
            "operation_epoch": self.manager.journal.epoch,
            "operation": "command",
            "payload": {"command": "next", "private_value": "fixture-private-body"},
        }

    async def asyncTearDown(self):
        await self.manager.close()

    def status_request(self):
        return {k: self.request[k] for k in ("contract_version", "operation_id", "operation_epoch")}

    async def test_http_ws_retry_dispatches_once_and_never_persists_body(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def domain(*args):
            entered.set()
            await release.wait()
            await self.service.guard_transport_effect()
            calls.append("next")
            return {"success": True, "text": "private accepted response"}, 200

        with patch.object(self.service, "invoke", domain):
            first = asyncio.create_task(
                self.manager.execute(self.authority, self.request, transport="websocket")
            )
            await entered.wait()
            duplicate, status = await self.manager.execute(
                self.authority, self.request, transport="http"
            )
            self.assertEqual(status, 202)
            self.assertEqual(duplicate["operation_receipt"]["phase"], "accepted")
            release.set()
            original, status = await first
            again, status = await self.manager.execute(
                self.authority, self.request, transport="http"
            )
        self.assertEqual(calls, ["next"])
        self.assertEqual(original["text"], "private accepted response")
        self.assertEqual(again["operation_receipt"]["phase"], "confirmed")
        self.assertFalse(again["result_available"])
        self.assertNotIn("fixture-private-body", json.dumps(self.store.data))
        self.assertNotIn("private accepted response", json.dumps(self.store.data))

    async def test_caller_cancel_after_admission_keeps_one_execution(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def domain(*args):
            entered.set()
            await release.wait()
            await self.service.guard_transport_effect()
            calls.append("next")
            return {"success": True}, 200

        with patch.object(self.service, "invoke", domain):
            first = asyncio.create_task(
                self.manager.execute(self.authority, self.request, transport="websocket")
            )
            await entered.wait()
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(len(self.manager.tasks), 1)
            release.set()
            await asyncio.gather(*tuple(self.manager.tasks.values()))
            result, status = await self.manager.execute(
                self.authority, self.request, transport="http"
            )
        self.assertEqual(calls, ["next"])
        self.assertEqual(result["operation_receipt"]["phase"], "confirmed")

    async def test_save_failure_prevents_domain_and_after_send_ack_loss_is_unknown(self):
        calls = []

        async def domain(*args):
            await self.service.guard_transport_effect()
            calls.append("sent")
            self.store.fail_after = True
            return {"success": True}, 200

        self.store.fail = True
        with patch.object(self.service, "invoke", domain):
            with self.assertRaises(self.service.OperationError):
                await self.manager.execute(self.authority, self.request, transport="http")
        self.assertEqual(calls, [])
        await self.manager.close()
        self.store = Store()
        self.manager = self.service.HybridOperations(object(), self.store)
        self.request["operation_epoch"] = self.manager.journal.epoch
        with patch.object(self.service, "invoke", domain):
            with self.assertRaises(self.service.OperationError):
                await self.manager.execute(self.authority, self.request, transport="http")
            self.store.fail_after = False
            with self.assertRaises(self.service.OperationError):
                await self.manager.execute(self.authority, self.request, transport="websocket")
        self.assertEqual(calls, ["sent"])
        # The atomic save itself succeeded before its acknowledgement was lost:
        # reloading sees the durable confirmed receipt, never re-executes.
        await self.manager.close()
        self.manager = self.service.HybridOperations(object(), self.store)
        status, code = await self.manager.status(self.authority, self.status_request())
        self.assertEqual(status["operation_receipt"]["phase"], "confirmed")
        self.assertFalse(status["result_available"])

    async def test_revocation_before_send_leaves_no_provider_effect(self):
        calls = []

        async def domain(*args):
            self.authority.revoked = True
            await self.service.guard_transport_effect()
            calls.append("forbidden")

        with patch.object(self.service, "invoke", domain):
            with self.assertRaises(self.service.OperationError):
                await self.manager.execute(self.authority, self.request, transport="http")
        self.assertEqual(calls, [])
        self.authority.revoked = False
        result, code = await self.manager.status(self.authority, self.status_request())
        self.assertEqual(result["operation_receipt"]["phase"], "unknown")
        self.assertEqual(code, 403)

    async def test_slow_save_cannot_extend_provider_dispatch_deadline(self):
        now = [int(time.time() * 1000)]
        self.manager.journal._wall = lambda: now[0]
        self.manager.journal._mono = lambda: self.manager.journal._anchor_mono
        save = self.store.async_save
        calls = []

        async def delayed_save(value):
            await save(value)
            if any(r["phase"] == "sent_unknown" for r in value["records"].values()):
                now[0] += 300_001

        async def domain(*args):
            await self.service.guard_transport_effect()
            calls.append("forbidden-expired-dispatch")
            return {"success": True}, 200

        with (
            patch.object(self.store, "async_save", delayed_save),
            patch.object(self.service, "invoke", domain),
        ):
            with self.assertRaises(self.service.OperationError) as failure:
                await self.manager.execute(self.authority, self.request, transport="http")
        self.assertEqual(failure.exception.code, "operation_expired")
        self.assertEqual(calls, [])

    async def test_malformed_read_is_a_typed_contract_rejection(self):
        with self.assertRaises(self.service.OperationError) as failure:
            await self.manager.read(self.authority, [], {})
        self.assertEqual(
            (failure.exception.code, failure.exception.status), ("unsupported_read", 400)
        )

    async def test_last_ask_dj_guard_await_cannot_extend_dispatch_lifetime(self):
        from custom_components.djconnect.ask_dj import dialogue

        now = [int(time.time() * 1000)]
        self.manager.journal._wall = lambda: now[0]
        self.manager.journal._mono = lambda: self.manager.journal._anchor_mono
        calls = []

        async def slow_owner():
            await asyncio.sleep(0)
            now[0] += 300_001

        async def domain(*args):
            turn = SimpleNamespace(
                guard=slow_owner, effect_started=True, require_effect=lambda *a, **k: None
            )
            tt = dialogue.current_turn.set(turn)
            et = dialogue.current_effect.set(SimpleNamespace(family="next", value=None))
            try:
                await dialogue.guard_effect_dispatch(method="POST", path="/me/player/next")
                calls.append("forbidden")
            finally:
                dialogue.current_effect.reset(et)
                dialogue.current_turn.reset(tt)

        with patch.object(self.service, "invoke", domain):
            with self.assertRaises(self.service.OperationError) as error:
                await self.manager.execute(self.authority, self.request, transport="http")
        self.assertEqual(error.exception.code, "operation_expired")
        self.assertEqual(calls, [])

    async def test_queued_rich_result_reuses_original_owner_admission(self):
        from custom_components.djconnect.transport_delivery import register_delivery_admission

        valid = [True]
        checked = []

        async def original_owner_guard():
            checked.append(True)
            if not valid[0]:
                raise PermissionError("source or Session expired")

        async def domain(*args):
            register_delivery_admission(original_owner_guard)
            return {"success": True, "text": "private-source-body"}, 200

        with patch.object(self.service, "invoke", domain):
            result, status = await self.manager.execute(
                self.authority, self.request, transport="websocket"
            )
        delivered = await result.admitted_body()
        self.assertEqual(delivered["text"], "private-source-body")
        self.assertTrue(delivered["result_available"])
        self.assertTrue(delivered["operation_receipt"]["result_available"])
        valid[0] = False
        withdrawn = await result.admitted_body()
        self.assertNotIn("text", withdrawn)
        self.assertEqual(withdrawn["operation_receipt"]["phase"], "confirmed")
        self.assertFalse(withdrawn["result_available"])
        self.assertEqual(len(checked), 2)
        self.assertNotIn("private-source-body", json.dumps(self.store.data))

    async def test_missing_rich_result_admission_returns_only_known_receipt(self):
        async def domain(*args):
            return {"success": True, "images": [{"url": "private-fixture-image"}]}, 200

        with patch.object(self.service, "invoke", domain):
            result, status = await self.manager.execute(
                self.authority, self.request, transport="http"
            )
        body = await result.admitted_body()
        self.assertNotIn("images", body)
        self.assertFalse(body["result_available"])
        self.assertEqual(body["operation_receipt"]["phase"], "confirmed")

    async def test_setting_cas_rejection_is_known_but_after_send_stays_unknown(self):
        self.request["operation"] = "session/mood"

        async def reject(*args):
            return {"success": False, "error": "mood_revision_conflict"}, 409

        with patch.object(self.service, "invoke", reject):
            result, code = await self.manager.execute(
                self.authority, self.request, transport="websocket"
            )
        body = await result.admitted_body()
        self.assertEqual(
            (code, body["operation_receipt"]["phase"], body["error"]),
            (409, "rejected", "mood_revision_conflict"),
        )
        stored, code = await self.manager.status(self.authority, self.status_request())
        self.assertEqual((code, stored["operation_receipt"]["phase"]), (409, "rejected"))
        self.request["operation_id"] = identifier(int(time.time() * 1000), sequence=2)

        async def sent_then_failed(*args):
            await self.service.guard_transport_effect()
            return await reject(*args)

        with patch.object(self.service, "invoke", sent_then_failed):
            result, code = await self.manager.execute(
                self.authority, self.request, transport="http"
            )
        self.assertEqual(result["operation_receipt"]["phase"], "unknown")

    async def test_outgoing_frame_limit_preserves_receipt_or_refuses_projection(self):
        from custom_components.djconnect.hybrid_contract import bounded_frame

        base = {"id": 1, "connection_id": "own-connection", "type": "result", "status": 200}
        oversized = {**base, "result": {"text": "private-source-content" * 4000}}
        refused = json.loads(bounded_frame(oversized))
        self.assertEqual(refused["error"]["code"], "projection_too_large")
        self.assertNotIn("result", refused)
        from custom_components.djconnect.transport_delivery import OwnerDeliveryResult

        oversized["result"]["operation_receipt"] = {"phase": "confirmed", "result_available": False}
        oversized["result"] = await OwnerDeliveryResult(
            oversized["result"], [lambda: None]
        ).admitted_body()
        self.assertTrue(oversized["result"]["operation_receipt"]["result_available"])
        compact = json.loads(bounded_frame(oversized))
        self.assertTrue(compact["success"])
        self.assertFalse(compact["result"]["result_available"])
        self.assertFalse(compact["result"]["operation_receipt"]["result_available"])
        self.assertNotIn("text", compact["result"])

    async def test_oversized_pi_playlists_keep_all_rows_and_distinct_metadata(self):
        from custom_components.djconnect.http import _with_playlist_aliases
        from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, bounded_frame
        from custom_components.djconnect.spotify_backend import _normalize_playlist

        playlists = [
            _normalize_playlist({
                "uri": f"spotify:playlist:{index:022d}",
                "name": f"Afspeellijst {index % 10}",
                "owner": {"display_name": "Testgebruiker"},
                "images": [{"url": f"https://example.org/album-art/{index:064d}"}],
            }) for index in range(100)
        ]
        playlists[0]["subtitle"] = "Distinct subtitle"
        frame = {"id": 1, "connection_id": "pi-connection", "type": "result", "success": True, "status": 200}
        small = {**frame, "result": _with_playlist_aliases({"playlists": playlists[:5]})}
        pi_playlist = {"client_type": "raspberry_pi", "read": ("command", {"command": "playlists"})}
        self.assertEqual(bounded_frame(small, **pi_playlist), bounded_frame(small))

        full = {**frame, "result": _with_playlist_aliases({"playlists": playlists, "data": {"more": False}})}
        original = json.dumps(full)
        self.assertEqual(json.loads(bounded_frame(full))["error"]["code"], "projection_too_large")
        wire = bounded_frame(full, **pi_playlist)
        self.assertLessEqual(len(wire.encode()), FRAME_LIMIT)
        self.assertEqual(json.dumps(full), original)
        response = json.loads(wire)
        self.assertEqual(response["status"], 200)
        result = response["result"]
        self.assertEqual(result["count"], 100)
        self.assertEqual(result["data"], {"more": False})
        self.assertNotIn("items", result)
        self.assertEqual(result["playlists"][0]["subtitle"], "Distinct subtitle")
        self.assertNotIn("title", result["playlists"][0])
        for field in ("id", "name", "uri", "owner", "image_url"):
            self.assertEqual([row[field] for row in result["playlists"]], [row[field] for row in playlists])

        full["result"]["other_metadata"] = "é" * FRAME_LIMIT
        refused = json.loads(bounded_frame(full, **pi_playlist))
        self.assertEqual(refused["error"]["code"], "projection_too_large")

    def test_oversized_pi_active_session_compacts_the_original_artwork_with_its_cards(self):
        from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, bounded_frame

        item = pi_active_session_frame()
        original = json.dumps(item)
        wire = bounded_frame(item, client_type="raspberry_pi", read=("session/active", {}))
        self.assertLessEqual(len(wire.encode()), FRAME_LIMIT)
        frame = json.loads(wire)
        self.assertEqual(frame["status"], 200)
        result = frame["result"]["session"]
        source = item["result"]["session"]
        self.assertEqual(result["owner_profile_id"], source["owner_profile_id"])
        self.assertEqual(result["session_id"], source["session_id"])
        projected, broadcast = result["broadcast"], source["broadcast"]
        for field in ("session", "playback", "broadcast"):
            self.assertEqual(projected[field], broadcast[field])
        current = broadcast["native_delivery"]["current_moment_id"]
        retained = {row["moment_id"] for row in projected["dj_moments"]}
        self.assertIn(current, retained)
        self.assertEqual(projected["native_delivery"]["current_moment_id"], current)
        self.assertEqual(projected["native_delivery"]["revision"], "native-revision")
        self.assertEqual(projected["native_delivery"]["admissions"], [
            row for row in broadcast["native_delivery"]["admissions"] if row["moment_id"] in retained
        ])
        self.assertEqual(projected["presentations"], [
            row for row in broadcast["presentations"] if row["source_moment_id"] in retained
        ])
        self.assertEqual(projected["session_speech"]["moments"], [
            row for row in broadcast["session_speech"]["moments"] if row["reference"]["moment_id"] in retained
        ])
        self.assertEqual(projected["session_media"], [
            row for row in broadcast["session_media"] if row["moment_id"] in retained
        ])
        self.assertIn(current, {row["moment_id"] for row in projected["session_media"]})
        self.assertEqual(result["planner"]["output"]["session_flow"], projected["session_flow"])
        self.assertEqual(json.dumps(item), original)

    def test_small_pi_active_session_preserves_the_original_wire(self):
        from custom_components.djconnect.hybrid_contract import bounded_frame

        item = pi_active_session_frame(moment_count=2, media_count=2)
        wire = bounded_frame(item, client_type="raspberry_pi", read=("session/active", {}))
        self.assertEqual(wire, json.dumps(item, separators=(",", ":"), ensure_ascii=False))

    def test_pi_compaction_drops_revoked_artwork_but_keeps_current_card(self):
        from custom_components.djconnect.hybrid_contract import bounded_frame

        item = pi_active_session_frame()
        source = item["result"]["session"]["broadcast"]
        current = source["native_delivery"]["current_moment_id"]
        revoked = source["session_media"][-1]
        admission = source["native_delivery"]["admissions"][-1]
        admission["active_flow_display_allowed"] = False
        frame = json.loads(bounded_frame(item, client_type="raspberry_pi", read=("session/active", {})))
        self.assertEqual(frame["status"], 200)
        result = frame["result"]["session"]["broadcast"]
        self.assertEqual(result["native_delivery"]["current_moment_id"], current)
        self.assertIn(admission, result["native_delivery"]["admissions"])
        self.assertNotIn(revoked, result["session_media"])
        self.assertIn(current, {row["moment_id"] for row in result["dj_moments"]})

    def test_pi_oversized_current_media_does_not_evict_a_current_card_that_fits(self):
        from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, bounded_frame

        item = pi_active_session_frame(moment_count=1, media_count=1)
        source = item["result"]["session"]["broadcast"]
        source["session_media"][0]["artwork"]["alt_text"]["nl"] = "é" * FRAME_LIMIT
        wire = bounded_frame(item, client_type="raspberry_pi", read=("session/active", {}))
        frame = json.loads(wire)
        self.assertEqual(frame["status"], 200)
        self.assertLessEqual(len(wire.encode()), FRAME_LIMIT)
        result = frame["result"]["session"]["broadcast"]
        self.assertEqual(result["dj_moments"], source["dj_moments"])
        self.assertEqual(result["native_delivery"], source["native_delivery"])
        self.assertEqual(result["playback"], source["playback"])
        self.assertEqual(result["session_media"], [])

    def test_pi_active_session_that_cannot_fit_without_media_returns_413(self):
        from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, bounded_frame

        item = pi_active_session_frame()
        item["result"]["session"]["broadcast"]["playback"]["title"] = "é" * FRAME_LIMIT
        frame = json.loads(bounded_frame(item, client_type="raspberry_pi", read=("session/active", {})))
        self.assertEqual(frame["status"], 413)
        self.assertEqual(frame["error"], {"code": "projection_too_large"})
        self.assertNotIn("result", frame)

    async def test_oversized_watch_session_retains_consistent_live_view(self):
        from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, bounded_frame

        moments = ["now", "recent", "older", "unlisted"]
        broadcast = {
            "session": {"session_id": "session", "selected_mood": "energy"},
            "planner": {"current_direction": "energy"},
            "playback": {"item_id": "track"},
            "presentations": [
                {"source_moment_id": moment, "payload": "presentation"} for moment in moments
            ] + [{"source_moment_id": "unlisted", "payload": "é" * FRAME_LIMIT}],
            "session_flow": {"items": [{"moment_id": moment} for moment in moments]},
            "dj_moments": [
                {"moment_id": moment, "content": "recent contribution", "artwork": "a" * 1000}
                for moment in moments
            ],
            "native_delivery": {
                "revision": "source-revision",
                "current_moment_id": "now",
                "active_flow_moment_ids": ["recent", "now", "older"],
                "admissions": [{"moment_id": moment, "qualification": "qualified"} for moment in moments],
            },
            "session_speech": {
                "schema_version": 1,
                "moments": [
                    {"reference": {"moment_id": moment}, "content": "é" * 14_000}
                    for moment in moments
                ],
            },
        }
        session = {
            "session_id": "session",
            "owner_profile_id": "profile",
            "mood_revision": 5,
            "planner": {"planning_horizon_minutes": 30, "output": {"session_flow": broadcast["session_flow"]}},
            "broadcast": broadcast,
        }
        item = {
            "id": 2, "connection_id": "own-connection", "type": "result", "status": 200,
            "success": True, "result": {"success": True, "session": session, "for_you": {"state": "available"}},
        }
        self.assertEqual(json.loads(bounded_frame(item))["status"], 413)
        encoded = bounded_frame(item, client_type="watchos", read=("session/active", {}))
        self.assertLessEqual(len(encoded.encode()), FRAME_LIMIT)
        frame = json.loads(encoded)
        self.assertEqual(frame["status"], 200)
        result = frame["result"]["session"]
        self.assertEqual(result["owner_profile_id"], "profile")
        self.assertEqual(result["mood_revision"], 5)
        self.assertEqual(result["planner"], {"planning_horizon_minutes": 30})
        projected = result["broadcast"]
        self.assertEqual(projected["session"], broadcast["session"])
        self.assertEqual(projected["playback"], broadcast["playback"])
        self.assertEqual([row["moment_id"] for row in projected["dj_moments"]], ["now", "recent"])
        self.assertEqual(projected["session_flow"]["items"], broadcast["session_flow"]["items"][:2])
        delivery = projected["native_delivery"]
        self.assertEqual(delivery["revision"], "source-revision")
        self.assertEqual(delivery["current_moment_id"], "now")
        self.assertEqual(delivery["active_flow_moment_ids"], ["recent", "now"])
        self.assertEqual(delivery["admissions"], broadcast["native_delivery"]["admissions"][:2])
        self.assertEqual(projected["session_speech"]["moments"], broadcast["session_speech"]["moments"][:2])
        self.assertEqual(len(broadcast["dj_moments"]), 4)

        phone_wire = bounded_frame(item, client_type="ios", read=("session/active", {}))
        self.assertLessEqual(len(phone_wire.encode()), FRAME_LIMIT)
        phone = json.loads(phone_wire)["result"]
        self.assertEqual(phone["for_you"], item["result"]["for_you"])
        self.assertEqual(phone["session"]["broadcast"]["dj_moments"], broadcast["dj_moments"][:2])
        self.assertEqual(phone["session"]["broadcast"]["presentations"], broadcast["presentations"][:2])
        self.assertEqual(phone["session"]["planner"]["output"]["session_flow"], projected["session_flow"])
        pi_wire = bounded_frame(item, client_type="raspberry_pi", read=("session/active", {}))
        self.assertLessEqual(len(pi_wire.encode()), FRAME_LIMIT)
        pi_frame = json.loads(pi_wire)
        self.assertEqual(pi_frame["status"], 200)
        self.assertEqual(pi_frame["result"], phone)

    def assert_bounded_pi_broadcast(self, original, compact):
        self.assertEqual(compact["session_id"], original["session_id"])
        source, projected = original["snapshot"], compact["snapshot"]
        for field in ("session", "playback", "broadcast"):
            self.assertEqual(projected[field], source[field])
        retained = {row["moment_id"] for row in projected["dj_moments"]}
        self.assertTrue(retained)
        self.assertLess(len(retained), len(source["dj_moments"]))
        self.assertNotIn("moment-11", retained)
        self.assertEqual(projected["session_flow"]["flow_id"], source["session_flow"]["flow_id"])
        self.assertEqual(projected["session_flow"]["items"], [
            row for row in source["session_flow"]["items"]
            if not row.get("moment_id") or row["moment_id"] in retained
        ])
        for field, key in (("dj_moments", "moment_id"), ("presentations", "source_moment_id")):
            self.assertEqual(projected[field], [row for row in source[field] if row[key] in retained])
        self.assertEqual(projected["session_speech"]["moments"], [
            row for row in source["session_speech"]["moments"] if row["reference"]["moment_id"] in retained
        ])
        delivery = projected["native_delivery"]
        original_delivery = source["native_delivery"]
        self.assertEqual(delivery["session_id"], original_delivery["session_id"])
        self.assertEqual(delivery["revision"], original_delivery["revision"])
        self.assertEqual(delivery["current_moment_id"], original_delivery["current_moment_id"])
        self.assertIn(delivery["current_moment_id"], delivery["active_flow_moment_ids"])
        self.assertIsNone(delivery["current_silence_moment_id"])
        self.assertEqual(delivery["active_flow_moment_ids"], [
            moment for moment in original_delivery["active_flow_moment_ids"] if moment in retained
        ])
        self.assertEqual(delivery["admissions"], [
            row for row in original_delivery["admissions"] if row["moment_id"] in retained
        ])

    def test_oversized_pi_actions_broadcast_snapshot_fits_the_action_frame(self):
        from custom_components.djconnect.hybrid_contract import FRAME_LIMIT, bounded_frame

        result = pi_broadcast_result()
        frame = {"type": "result", "id": 8, "connection_id": "pi", "status": 200, "success": True, "result": result}
        original = json.dumps(frame)
        payload = {"session_id": result["session_id"]}
        for operation in ("session/broadcast/snapshot", "session/broadcast/recover"):
            with self.subTest(operation=operation):
                read = (operation, payload)
                self.assertEqual(json.loads(bounded_frame(frame, client_type="ios", read=read))["status"], 413)
                wire = bounded_frame(frame, client_type="raspberry_pi", read=read)
                self.assertLessEqual(len(wire.encode()), FRAME_LIMIT)
                response = json.loads(wire)
                self.assertEqual((response["id"], response["connection_id"], response["status"]), (8, "pi", 200))
                self.assert_bounded_pi_broadcast(result, response["result"])
        self.assertEqual(json.dumps(frame), original)

    def test_oversized_pi_live_subscribe_and_snapshot_recovery_keep_the_subscription(self):
        from custom_components.djconnect.hybrid_contract import bounded_pi_broadcast_frame
        from custom_components.djconnect.paired_live_contract import PI_BROADCAST_FRAME_LIMIT

        result = {**pi_broadcast_result(), "subscription_id": "subscription-1", "recovery_cursor": "c" * 32}
        frame = {"type": "result", "id": 1, "success": True, "result": result}
        self.assertGreater(len(json.dumps(frame, ensure_ascii=False).encode()), PI_BROADCAST_FRAME_LIMIT)
        for mode in (None, "snapshot_required"):
            with self.subTest(mode=mode):
                snapshot_result = {**result, "recovery": mode} if mode else result
                wire = bounded_pi_broadcast_frame({**frame, "result": snapshot_result})
                self.assertLessEqual(len(wire.encode()), PI_BROADCAST_FRAME_LIMIT)
                response = json.loads(wire)
                self.assertTrue(response["success"])
                self.assertEqual(response["id"], 1)
                projected = response["result"]
                for field in ("subscription_id", "recovery_cursor", "recovery"):
                    self.assertEqual(projected.get(field), snapshot_result.get(field))
                self.assert_bounded_pi_broadcast(snapshot_result, projected)

        event = {"type": "event", "data": {"session_id": "session-1", "delivery_sequence": 47}}
        self.assertEqual(json.loads(bounded_pi_broadcast_frame(event)), event)
        event["data"]["payload"] = "é" * PI_BROADCAST_FRAME_LIMIT
        self.assertIsNone(bounded_pi_broadcast_frame(event))
        replay = {"recovery": "replayed", "events": [event]}
        self.assertIsNone(bounded_pi_broadcast_frame({**frame, "result": replay}))

    async def test_identity_and_flattened_compatibility_payload_cannot_override_owner(self):
        authority = self.service.PairedAuthority(
            object(),
            {"device_id": "own-device", "client_type": "ios"},
            {},
            object(),
            SimpleNamespace(profile_id="own-profile"),
            "binding",
        )
        for payload in (
            {"identity": []},
            {"identity": {"device_token": "forbidden"}},
            {"command": "ask_dj_message", "value": {"profile_id": "other-profile"}},
            {"command": "ask_dj_message", "value": {"device_id": "other-device"}},
        ):
            with self.assertRaises(self.service.OperationError):
                authority.payload(payload)
        with self.assertRaises(self.service.OperationError) as failure:
            await self.service.PairedAuthority.resolve(
                object(), {"device_id": "own-device", "client_type": []}, {}
            )
        self.assertEqual(failure.exception.status, 400)

    async def test_close_during_reservation_cannot_start_a_late_domain_task(self):
        entered, release = asyncio.Event(), asyncio.Event()
        save = self.store.async_save
        calls, unsubscribed = [], []
        self.manager._unsubscribe_stop = lambda: unsubscribed.append(True)

        async def delayed_save(value):
            entered.set()
            await release.wait()
            await save(value)

        async def domain(*args):
            calls.append("forbidden-after-close")
            return {"success": True}, 200

        with (
            patch.object(self.store, "async_save", delayed_save),
            patch.object(self.service, "invoke", domain),
        ):
            request = asyncio.create_task(
                self.manager.execute(self.authority, self.request, transport="http")
            )
            await entered.wait()
            await self.manager.close()
            release.set()
            with self.assertRaises(self.service.OperationError) as failure:
                await request
        self.assertEqual(failure.exception.code, "operation_unavailable")
        await self.manager.close()
        self.assertEqual((calls, unsubscribed), ([], [True]))
        self.assertFalse(self.manager.tasks)
        self.assertFalse(self.manager.journal._active)
        self.assertEqual(next(iter(self.store.data["records"].values()))["phase"], "rejected")

    async def test_detached_task_cannot_retain_live_operation_authority(self):
        release = asyncio.Event()
        children, effects = [], []

        async def late_effect():
            await release.wait()
            self.assertEqual(self.service._current_operation.get(), [])
            await self.service.guard_transport_effect()
            effects.append("forbidden-late-effect")

        async def domain(*args):
            children.append(asyncio.create_task(late_effect()))
            return {"success": True}, 200

        with patch.object(self.service, "invoke", domain):
            result, _status = await self.manager.execute(
                self.authority, self.request, transport="http"
            )
        self.assertEqual(result["operation_receipt"]["phase"], "confirmed")
        release.set()
        with self.assertRaises(self.service.OperationError) as failure:
            await children[0]
        self.assertEqual(failure.exception.code, "operation_context_changed")
        self.assertEqual(effects, [])

    async def test_inherited_delivery_scope_cannot_accumulate_private_callbacks(self):
        from custom_components.djconnect import transport_delivery as delivery

        release = asyncio.Event()
        observed = []

        def owner_guard():
            return None

        async def background():
            delivery.register_delivery_admission(lambda: None)
            await release.wait()
            observed.append(delivery._admissions.get()["admissions"])
            delivery.register_delivery_admission(lambda: None)

        with delivery.capture_delivery_admissions() as admissions:
            delivery.register_delivery_admission(owner_guard)
            child = asyncio.create_task(background())
            await asyncio.sleep(0)
            self.assertEqual(admissions, [owner_guard])
        release.set()
        await child
        self.assertEqual(observed, [None])
        self.assertEqual(admissions, [owner_guard])
