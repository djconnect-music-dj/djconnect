"""Causal native-admission/service regressions; HA registry/model boundary is synthetic here."""
from __future__ import annotations

from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, patch

from tests import test_ask_dj_contextual_dialogue as fixtures


class NativeVoiceTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.SharedDialogueTest.setUpClass()

    @classmethod
    def tearDownClass(cls):
        fixtures.SharedDialogueTest.tearDownClass()

    async def asyncSetUp(self):
        self.app = fixtures.SharedDialogueTest()
        await self.app.asyncSetUp()
        self.entry, self.storage = await self.app.native_service_fixture()
        self.hass, self.runtime = self.app.hass, self.app.runtime
        import importlib
        self.native = importlib.import_module("custom_components.djconnect.native_voice")
        self.devices = {key: SimpleNamespace(id=key) for key in ('kitchen', 'study')}
        self.registry = SimpleNamespace(async_get=self.devices.get)
        self.patches = [patch.dict(sys.modules, {
            'custom_components.djconnect.conversation': SimpleNamespace(DJConnectConversationAgent=type('NativeAgentFixture', (), {})),
            'homeassistant.helpers.device_registry': SimpleNamespace(async_get=lambda _: self.registry),
            'homeassistant.components.conversation': SimpleNamespace(ConversationEntity=object,
                async_get_agent=lambda *a: object()),
        }), patch.object(self.app.pipeline, '_get_default_assist_pipeline', return_value=SimpleNamespace(id='fixture-pipeline', conversation_engine='conversation.fixture', language='en')),
            patch.object(self.app.pipeline, '_get_assist_pipeline', return_value=SimpleNamespace(id='fixture-pipeline', conversation_engine='conversation.fixture', language='en'))]
        # Import-from-package can retain an earlier registry module even when
        # sys.modules is patched; isolate both Python import routes causally.
        self.patches.append(patch.object(sys.modules['homeassistant.helpers'], 'device_registry',
            SimpleNamespace(async_get=lambda _: self.registry), create=True))
        self.patches.append(patch.object(sys.modules['homeassistant.components'], 'conversation',
            SimpleNamespace(ConversationEntity=object, async_get_agent=lambda *a: object()), create=True))
        for value in self.patches:
            value.start()
        await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'kitchen', 'profile-a')
        await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'study', 'profile-a')
        await self.storage.async_set_profile_mapping('ha_user', 'ha-owner', 'profile-a')

    async def asyncTearDown(self):
        for value in reversed(self.patches):
            value.stop()
        await self.app.asyncTearDown()

    def input(self, text='What is an ostinato?', device='kitchen', conversation='conversation-1', request='request-1'):
        return SimpleNamespace(text=text, language='en', device_id=device,
            conversation_id=conversation, agent_id='conversation.djconnect',
            context=SimpleNamespace(id=request, user_id='ha-owner'))

    async def test_native_and_app_use_same_service_no_session_or_playback_for_question(self):
        import importlib
        service = importlib.import_module("custom_components.djconnect.ask_dj.service")
        with patch.object(service, 'async_exchange', wraps=service.async_exchange) as common:
            answer, conversation, pending = await self.native.exchange(self.hass, self.runtime, self.input())
        self.assertEqual(common.await_count, 1)
        self.assertTrue(answer['success'], answer)
        self.assertEqual(conversation, 'conversation-1')
        self.assertFalse(pending)
        self.assertIsNone(await self.app.fixture.manager.async_get_active('profile-a'))
        self.assertEqual(self.app.effects, [])
        payload = common.call_args.args[2]
        self.assertNotIn('session_id', payload['conversation_context'])
        self.assertNotIn('assist_pipeline_id', payload)
        self.assertEqual(payload['audio_response'], 'never')
        self.assertIsNone(self.native.current_admission.get())

    async def test_ha_retry_reuses_original_turn_without_new_model_call(self):
        first = await self.native.exchange(self.hass, self.runtime, self.input())
        count = len(self.app.prompts)
        second = await self.native.exchange(self.hass, self.runtime, self.input())
        self.assertEqual(len(self.app.prompts), count)
        self.assertEqual(first[0]['text'], second[0]['text'])
        self.assertEqual(self.app.effects, [])

    async def test_music_origin_voice_exchange_is_saved_in_active_session_flow(self):
        import importlib
        import json

        from custom_components.djconnect.session_conversation import query_service

        music_origin = importlib.import_module("custom_components.djconnect.music_origin")
        public_research = importlib.import_module("custom_components.djconnect.ask_dj.public_research")
        manager = self.app.fixture.manager
        session = await manager.async_start(owner_profile_id="profile-a", locale="nl")
        await manager.async_update_playback_projection(
            owner_profile_id="profile-a", session_id=session.session_id, state="paused",
            media_identity="spotify:track:" + "X" * 22, title="Hazel Light", artist="Current Artist",
        )
        repository = manager._historical_projections
        self.assertTrue(session.broadcast.state.playback.item_id)
        self.assertIsNone(await repository.async_current_playback_entry(
            "profile-a", session.session_id, session.broadcast.state.playback.item_id))

        story = "De melodie doet denken aan Original Light. De bron laat de precieze relatie open."

        async def narration(_hass, *, narration, admission, **_):
            self.assertEqual((narration.title, narration.artist), ("Hazel Light", "Current Artist"))

            async def answer(_prompt):
                return json.dumps({
                    "found": True, "title": "Een mogelijke link", "summary": "Een bekende melodie", "text": story,
                    "relation": {"kind": "cover", "direction": "current_to_related", "uncertainty": "possible",
                                 "target": {"kind": "recording", "title": "Original Light", "artist": "Source Artist"}},
                    "source_indices": [0],
                })

            return await music_origin.realize(narration, ask=answer, admission=admission)

        source = SimpleNamespace(model_data=lambda: {"title": "Fixture evidence"}, metadata=lambda: {
            "url": "https://example.org/music", "title": "Fixture evidence", "consultation": "page_read",
        })
        spoken = self.input(text="Waar ken ik dit nummer van?", request="origin-first")
        spoken.language = "nl"
        with patch.object(public_research, "music_origin_sources", AsyncMock(return_value=[source])), \
                patch.object(self.app.pipeline, "realize_session_narration", side_effect=narration) as model:
            response, _, _ = await self.native.exchange(self.hass, self.runtime, spoken)
            self.assertEqual(response["text"], story)
            self.assertEqual(len(response["conversation"]["entry_ids"]), 2)
            replay, _, _ = await self.native.exchange(self.hass, self.runtime, spoken)
            self.assertEqual(replay["conversation"]["entry_ids"], response["conversation"]["entry_ids"])
            model.assert_awaited_once()

        flow = await query_service(self.hass, self.app.history).async_timeline_window(
            "profile-a", session.session_id, window="tail")
        turns = [row for row in flow["entries"] if row["kind"] in {"conversation_user", "conversation_dj"}]
        self.assertEqual([(row["kind"], row["text"], row["input_type"]) for row in turns], [
            ("conversation_user", spoken.text, "voice"), ("conversation_dj", story, "voice"),
        ])

        async def change_track(*args, **kwargs):
            rendered = await narration(*args, **kwargs)
            await manager.async_update_playback_projection(
                owner_profile_id="profile-a", session_id=session.session_id, state="playing",
                media_identity="spotify:track:" + "Y" * 22, title="Other song", artist="Other Artist",
            )
            return rendered

        spoken.context.id = "origin-after-track-change"
        with patch.object(public_research, "music_origin_sources", AsyncMock(return_value=[source])), \
                patch.object(self.app.pipeline, "realize_session_narration", side_effect=change_track):
            with self.assertRaisesRegex(self.native.SessionConversationError, "session_context_changed"):
                await self.native.exchange(self.hass, self.runtime, spoken)
        after = await query_service(self.hass, self.app.history).async_timeline_window(
            "profile-a", session.session_id, window="tail")
        self.assertEqual([row["entry_id"] for row in after["entries"] if row["kind"].startswith("conversation_")],
                         response["conversation"]["entry_ids"])

    async def test_native_help_recall_and_stop_follow_session_history_setting(self):
        from custom_components.djconnect.session_conversation import query_service

        manager = self.app.fixture.manager
        for enabled in (True, False):
            session = await manager.async_start(owner_profile_id="profile-a", history_enabled=enabled)
            expected = []
            for index, text in enumerate(("Help", "Repeat that", "Stop talking")):
                response, _, pending = await self.native.exchange(self.hass, self.runtime, self.input(
                    text=text, request=f"history-{enabled}-{index}"))
                self.assertTrue(response["success"])
                self.assertFalse(pending)
                self.assertEqual(len(response["conversation"]["entry_ids"]), 2 if enabled else 0)
                expected.extend([text, response["text"]])
            if enabled:
                flow = await query_service(self.hass, self.app.history).async_timeline_window(
                    "profile-a", session.session_id, window="tail")
                rows = [row for row in flow["entries"] if row["kind"].startswith("conversation_")]
                self.assertEqual([row["text"] for row in rows], expected)
                self.assertTrue(all(row["input_type"] == "voice" for row in rows))
            else:
                self.assertFalse(response["history_persisted"])
            await manager.async_end(owner_profile_id="profile-a", session_id=session.session_id)

    async def test_native_current_speaker_question_reads_active_output_instead_of_music_research(self):
        spoken = self.input(text="Op welke speaker speelt nu de muziek?", request="speaker-now")
        spoken.language = "nl"
        with patch.object(self.app.core, "run_music_command", AsyncMock(return_value={
            "success": True, "playback": {"is_playing": True, "device": {"name": "Woonkamer"}},
        })) as backend:
            response, _, pending = await self.native.exchange(self.hass, self.runtime, spoken)
        self.assertEqual(response["intent"]["intent"], "current_output")
        self.assertEqual(response["text"], "Muziek speelt nu op Woonkamer.")
        self.assertFalse(pending)
        self.assertEqual(response["playback_actions"], [])
        self.assertEqual([call.args[2] for call in backend.await_args_list], ["status"])
        self.assertEqual(self.app.prompts, [])
        self.assertEqual(self.app.effects, [])

    async def test_native_implicit_favorite_command_saves_current_recording_only(self):
        spoken = self.input(text="Voeg toe aan mijn favorieten.", request="favorite-current")
        spoken.language = "nl"
        track_id = "A" * 22
        writes = []
        session = await self.app.fixture.manager.async_start(owner_profile_id="profile-a", locale="nl")

        async def command(hass, runtime, name, value=None, **_):
            self.assertEqual((name, value), ("set_current_track_favorite", True))

            async def dispatch():
                path = f"/me/tracks?ids={track_id}"
                await self.app.dialogue.guard_effect_dispatch(method="PUT", path=path, body=None)
                writes.append(path)

            return {**await self.app.external_effect_probe(name, value, dispatch), "playback": {
                "uri": f"spotify:track:{track_id}", "track_name": "Deep", "artist": "Pearl Jam",
                "is_liked": True,
            }}

        with patch.object(self.app.core, "run_music_command", side_effect=command):
            response, _, pending = await self.native.exchange(self.hass, self.runtime, spoken)
            self.assertTrue(response["success"], response)
            self.assertEqual(response["text"], "Ik heb Pearl Jam - Deep toegevoegd aan je favorieten.")
            self.assertFalse(pending)
            replay, _, _ = await self.native.exchange(self.hass, self.runtime, spoken)
        self.assertEqual(response["conversation"]["context"]["session_id"], session.session_id)
        self.assertEqual(response["conversation"]["input_type"], "voice")
        self.assertEqual(len(response["conversation"]["entry_ids"]), 2)
        self.assertEqual(replay["conversation"]["entry_ids"], response["conversation"]["entry_ids"])
        self.assertEqual(writes, [f"/me/tracks?ids={track_id}"])
        self.assertEqual(response["playback_actions"], [])
        self.assertEqual(self.app.prompts, [])
        for text in ("Voeg niet toe aan mijn favorieten", "Wat kan ik toevoegen aan mijn favorieten?",
                     "Voeg Pearl Jam toe aan mijn favorieten", "Voeg toe aan mijn afspeellijst"):
            with self.subTest(text=text):
                self.assertNotEqual(self.app.core.classify_ask_dj(text).category, "action")

    async def test_native_start_music_resolves_named_speaker_and_binds_the_transfer(self):
        import importlib

        recording_output = importlib.import_module("custom_components.djconnect.ask_dj.recording_output")
        bedroom = {"id": "speaker-bedroom", "name": "Slaapkamer"}
        living_room = {"id": "speaker-living-room", "name": "Woonkamer", "is_active": True}
        writes = []

        async def command(_hass, _runtime, name, value=None, *, play=None):
            self.assertEqual((name, value, play), ("set_output", bedroom["id"], True))

            async def dispatch():
                body = {"device_ids": [value], "play": play}
                await self.app.dialogue.guard_effect_dispatch(method="PUT", path="/me/player", body=body)
                writes.append(body)

            return {**await self.app.external_effect_probe(name, value, dispatch),
                    "playback": {"is_playing": True, "device": bedroom}}

        with patch.object(recording_output, "current_inventory", AsyncMock(
            return_value=[living_room, bedroom]
        )) as inventory, patch.object(self.app.core, "run_music_command", side_effect=command):
            for index, phrase in enumerate(("Start muziek op Slaapkamer.", "Zet muziek op de speaker Slaapkamer")):
                voice = self.input(text=phrase, request=f"start-bedroom-{index}")
                voice.language = "nl"
                answer, _, pending = await self.native.exchange(self.hass, self.runtime, voice)
                self.assertTrue(answer["success"], answer)
                self.assertEqual(answer["text"], "Muziek speelt nu op Slaapkamer.")
                self.assertFalse(pending)
                self.assertTrue(answer["action_outcome"]["readback_confirmed"])
            self.assertEqual(inventory.await_count, 2)
        self.assertEqual(writes, [{"device_ids": [bedroom["id"]], "play": True}] * 2)
        self.assertEqual(self.app.prompts, [])

    async def test_native_named_speaker_never_uses_another_or_unconfirmed_output(self):
        import importlib

        recording_output = importlib.import_module("custom_components.djconnect.ask_dj.recording_output")
        bedroom = {"id": "speaker-bedroom", "name": "Slaapkamer"}
        living_room = {"id": "speaker-living-room", "name": "Woonkamer", "is_active": True}
        observations = [
            [living_room],
            [living_room, {**bedroom, "cached": True}, {**bedroom, "is_restricted": True}],
            [bedroom, {**bedroom, "id": "speaker-second-bedroom"}],
            [living_room, bedroom],
        ]
        with patch.object(recording_output, "current_inventory", AsyncMock(side_effect=observations)), \
                patch.object(self.app.core, "run_music_command", AsyncMock(return_value={
                    "success": True, "playback": {"is_playing": True, "device": living_room},
                })) as command:
            for index in range(len(observations)):
                voice = self.input(text="Zet muziek op Slaapkamer.", request=f"bedroom-safety-{index}")
                voice.language = "nl"
                answer, _, _ = await self.native.exchange(self.hass, self.runtime, voice)
                self.assertFalse(answer["action_outcome"].get("readback_confirmed"))
                if index < 3:
                    self.assertEqual(answer["error"], "output_unavailable")
                    self.assertIn("speaker", answer["text"])
                    command.assert_not_awaited()
                else:
                    self.assertEqual(answer["text"], "Afspelen aangevraagd op Slaapkamer.")
                    self.assertEqual(command.await_args.args[2:], ("set_output", bedroom["id"]))
                    self.assertTrue(command.await_args.kwargs["play"])
        command.assert_awaited_once()
        self.assertEqual(self.app.prompts, [])

    async def test_native_spoken_mood_changes_only_the_active_session(self):
        manager = self.app.fixture.manager
        initial = await manager.async_start(owner_profile_id="profile-a", selected_mood="chill", locale="nl")
        original_playback = initial.broadcast.state.playback
        original_profile = self.storage.household.profiles["profile-a"]
        question = self.input(text="Zet de stemming op groove.", request="explicit-groove")
        question.language = "nl"
        answer, _, pending = await self.native.exchange(self.hass, self.runtime, question)
        current = manager.current_active("profile-a")
        self.assertEqual((current.session_id, current.selected_mood, current.mood_revision),
                         (initial.session_id, "groove", initial.mood_revision + 1))
        self.assertEqual(current.broadcast.as_dict()["session"]["selected_mood"], "groove")
        self.assertEqual(current.broadcast.state.playback, original_playback)
        self.assertEqual(self.storage.household.profiles["profile-a"], original_profile)
        self.assertEqual(answer["text"], "De stemming van deze sessie staat nu op Groove.")
        self.assertEqual(len(answer["conversation"]["entry_ids"]), 2)
        self.assertFalse(pending)
        await self.native.exchange(self.hass, self.runtime, question)
        self.assertEqual(manager.current_active("profile-a").mood_revision, current.mood_revision)
        self.assertEqual(self.app.prompts, [])
        self.assertEqual(self.app.effects, [])

    async def test_native_mood_uses_session_only_storage_and_never_replays_a_stale_change(self):
        from custom_components.djconnect.persistence.dj_settings import ProfileDJSettingsRepository

        manager = self.app.fixture.manager
        repository = manager._settings_repository = ProfileDJSettingsRepository(self.app.fixture.service)
        question = self.input(text="Zet de stemming op groove.", request="explicit-groove")
        question.language = "nl"
        missing, _, _ = await self.native.exchange(self.hass, self.runtime, question)
        self.assertEqual(missing["error"], "active_session_not_found")
        self.assertIsNone(manager.current_active("profile-a"))

        initial = await manager.async_start(owner_profile_id="profile-a", selected_mood="chill",
            inherit_settings=True, explicit_mood_choice=True)
        defaults = await repository.async_read("profile-a", authorize=lambda: True)
        question.context.id = "valid-groove"
        accepted, _, _ = await self.native.exchange(self.hass, self.runtime, question)
        snapshot = await repository.async_read("profile-a", session_id=initial.session_id, authorize=lambda: True)
        self.assertEqual(snapshot["session"]["settings"]["mood"], "groove")
        self.assertEqual(snapshot["defaults"], defaults["defaults"])
        self.assertEqual(snapshot["defaults_revision"], defaults["defaults_revision"])
        self.assertEqual(accepted["conversation"]["style"]["mood"], "groove")
        self.assertEqual(len(accepted["conversation"]["entry_ids"]), 2)

        same = self.input(text=question.text, request="same-groove")
        same.language = "nl"
        await self.native.exchange(self.hass, self.runtime, same)
        self.assertEqual(manager.current_active("profile-a").mood_revision, 1)
        await manager.async_update_mood(owner_profile_id="profile-a", session_id=initial.session_id,
            selected_mood="party", expected_revision=1)
        with self.assertRaisesRegex(self.native.SessionConversationError, "conversation_context_changed"):
            await self.native.exchange(self.hass, self.runtime, question)
        self.assertEqual(manager.current_active("profile-a").selected_mood, "party")

    async def test_native_spoken_presence_updates_the_active_session_only(self):
        from custom_components.djconnect.persistence.dj_settings import ProfileDJSettingsRepository

        manager = self.app.fixture.manager
        repository = manager._settings_repository = ProfileDJSettingsRepository(self.app.fixture.service)
        initial = await manager.async_start(owner_profile_id="profile-a", inherit_settings=True,
            explicit_mood_choice=True, selected_mood="chill", locale="nl")
        earlier = await manager.async_update_presence(owner_profile_id="profile-a", session_id=initial.session_id,
            selected_presence="occasional", expected_revision=0)
        defaults = await repository.async_read("profile-a", authorize=lambda: True)
        playback = earlier.broadcast.state.playback
        spoken = self.input(text="Zet de DJ aanwezigheid op Gebalanceerd.", request="explicit-balanced")
        spoken.language = "nl"
        answer, _, pending = await self.native.exchange(self.hass, self.runtime, spoken)
        current = manager.current_active("profile-a")
        self.assertEqual((current.session_id, current.selected_presence, current.presence_revision),
                         (initial.session_id, "balanced", 2))
        self.assertEqual(current.broadcast.as_dict()["session"]["selected_presence"], "balanced")
        self.assertEqual(current.selected_mood, "chill")
        self.assertEqual(current.broadcast.state.playback, playback)
        self.assertIs(current.presence_ledger, earlier.presence_ledger)
        self.assertEqual(answer["text"], "De DJ-aanwezigheid van deze sessie staat nu op Gebalanceerd.")
        self.assertEqual(len(answer["conversation"]["entry_ids"]), 2)
        self.assertFalse(pending)
        stored = await repository.async_read("profile-a", session_id=initial.session_id, authorize=lambda: True)
        self.assertEqual(stored["session"]["settings"]["presence"], "balanced")
        self.assertEqual(stored["defaults"], defaults["defaults"])
        self.assertEqual(stored["defaults_revision"], defaults["defaults_revision"])
        await self.native.exchange(self.hass, self.runtime, spoken)
        self.assertEqual(manager.current_active("profile-a").presence_revision, 2)
        await manager.async_update_presence(owner_profile_id="profile-a", session_id=initial.session_id,
            selected_presence="presenter", expected_revision=2)
        with self.assertRaisesRegex(self.native.SessionConversationError, "conversation_context_changed"):
            await self.native.exchange(self.hass, self.runtime, spoken)
        self.assertEqual(manager.current_active("profile-a").selected_presence, "presenter")
        self.assertEqual(self.app.prompts, [])
        self.assertEqual(self.app.effects, [])

    async def test_native_spoken_persona_changes_the_active_session_only(self):
        from custom_components.djconnect.persistence.dj_settings import ProfileDJSettingsRepository
        from custom_components.djconnect.session_runtime import DJPersona

        manager = self.app.fixture.manager
        repository = manager._settings_repository = ProfileDJSettingsRepository(self.app.fixture.service)
        initial = await manager.async_start(owner_profile_id="profile-a", inherit_settings=True,
            explicit_mood_choice=True, selected_mood="chill", locale="nl")
        original = await manager.async_update_persona(owner_profile_id="profile-a", session_id=initial.session_id,
            dj_persona=DJPersona.RADIO_DJ, expected_revision=0)
        profile_defaults = await repository.async_read("profile-a", authorize=lambda: True)
        playback = original.broadcast.state.playback
        moments = original.broadcast.state.dj_moments
        question = self.input(text="Zet het DJ karakter op thuis-dj.", request="explicit-home-dj")
        question.language = "nl"
        answer, _, pending = await self.native.exchange(self.hass, self.runtime, question)
        current = manager.current_active("profile-a")
        self.assertEqual((current.session_id, current.dj_persona, current.persona_revision),
                         (initial.session_id, DJPersona.HOME_DJ, 2))
        self.assertEqual(current.broadcast.as_dict()["session"]["dj_persona"], "home_dj")
        self.assertEqual(current.selected_presence, original.selected_presence)
        self.assertEqual(current.selected_mood, original.selected_mood)
        self.assertEqual(current.broadcast.state.playback, playback)
        self.assertEqual(current.broadcast.state.dj_moments, moments)
        self.assertEqual(answer["text"], "Het DJ-karakter van deze sessie staat nu op Thuis-dj.")
        self.assertEqual(answer["conversation"]["style"]["persona"], "home_dj")
        self.assertEqual(len(answer["conversation"]["entry_ids"]), 2)
        self.assertFalse(pending)
        stored = await repository.async_read("profile-a", session_id=initial.session_id, authorize=lambda: True)
        self.assertEqual(stored["session"]["settings"]["persona"], "home_dj")
        self.assertEqual(stored["defaults"], profile_defaults["defaults"])
        self.assertEqual(stored["defaults_revision"], profile_defaults["defaults_revision"])
        replay, _, _ = await self.native.exchange(self.hass, self.runtime, question)
        self.assertEqual(replay["conversation"]["entry_ids"], answer["conversation"]["entry_ids"])
        self.assertEqual(manager.current_active("profile-a").persona_revision, 2)
        await manager.async_update_persona(owner_profile_id="profile-a", session_id=initial.session_id,
            dj_persona=DJPersona.CLUB_DJ, expected_revision=2)
        with self.assertRaisesRegex(self.native.SessionConversationError, "conversation_context_changed"):
            await self.native.exchange(self.hass, self.runtime, question)
        self.assertEqual(manager.current_active("profile-a").dj_persona, DJPersona.CLUB_DJ)
        self.assertEqual(self.app.prompts, [])
        self.assertEqual(self.app.effects, [])

    async def test_first_delivery_without_ha_conversation_id_retries_original_reference(self):
        value = self.input(conversation=None)
        first = await self.native.exchange(self.hass, self.runtime, value)
        count = len(self.app.prompts)
        second = await self.native.exchange(self.hass, self.runtime, value)
        self.assertEqual(first[1], second[1])
        self.assertEqual(first[0]['text'], second[0]['text'])
        self.assertEqual(len(self.app.prompts), count)
        self.assertEqual(self.app.effects, [])

    async def test_same_ha_conversation_on_two_satellites_has_separate_core_threads(self):
        await self.native.exchange(self.hass, self.runtime, self.input())
        await self.native.exchange(self.hass, self.runtime, self.input(device='study'))
        threads = self.app.history.dialogue.owners['profile:profile-a']
        self.assertEqual(len([k for k in threads if k.startswith('ha-')]), 2)
        self.assertNotIn('default', threads)

    async def test_untrusted_room_user_fallback_and_synthetic_device_never_grant_personal_access(self):
        await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'kitchen', '')
        await self.storage.async_set_profile_mapping('ha_device', 'kitchen', 'profile-a')
        await self.storage.async_set_profile_mapping('ha_user', 'ha-owner', 'profile-a')
        for device in ('kitchen', 'missing', None):
            with self.subTest(device=device), self.assertRaises(self.native.SessionConversationError):
                await self.native.exchange(self.hass, self.runtime, self.input(device=device))
        self.assertEqual(self.app.prompts, [])
        self.assertEqual(self.app.effects, [])

    async def test_withdrawal_after_model_await_rejects_result_and_clears_context(self):
        original = self.app.pipeline._call_conversation_process_transport
        async def withdrawn(*args, **kwargs):
            result = await original(*args, **kwargs)
            await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'kitchen', '')
            return result
        with patch.object(self.app.pipeline, '_call_conversation_process_transport', withdrawn):
            with self.assertRaises(self.native.SessionConversationError):
                await self.native.exchange(self.hass, self.runtime, self.input(text='What is an ostinato? Give a short example.'))
        self.assertIsNone(self.native.current_admission.get())
        self.assertEqual(self.app.effects, [])

    async def test_two_profiles_have_per_turn_context_without_mutating_agent_defaults(self):
        import asyncio
        import importlib
        await self.storage.async_create_profile('Other personal owner', profile_id='profile-b', default_backend_id='later_manual')
        await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'study', 'profile-b')
        service = importlib.import_module('custom_components.djconnect.ask_dj.service')
        one, two = self.input(request='one'), self.input(device='study', request='two')
        one.context.user_id = two.context.user_id = None
        before = getattr(self.runtime, 'profile_context_profile_id', None)
        with patch.object(service, 'async_exchange', wraps=service.async_exchange) as common:
            a, b = await asyncio.gather(self.native.exchange(self.hass, self.runtime, one),
                                       self.native.exchange(self.hass, self.runtime, two))
        self.assertEqual((a[0]['owner_profile_id'], b[0]['owner_profile_id']), ('profile-a', 'profile-b'))
        self.assertEqual(getattr(self.runtime, 'profile_context_profile_id', None), before)
        views = [call.args[1] for call in common.call_args_list]
        self.assertIsNot(views[0], views[1])
        self.assertEqual({view.config['profile_id'] for view in views}, {'profile-a', 'profile-b'})
        self.assertEqual(self.app.effects, [])

    async def test_repeat_original_answer_is_not_music_repeat_or_new_model_work(self):
        first, _, _ = await self.native.exchange(self.hass, self.runtime, self.input())
        count = len(self.app.prompts)
        repeated, _, _ = await self.native.exchange(self.hass, self.runtime,
            self.input(text='Repeat that', request='repeat-answer'))
        self.assertIn(first['text'], repeated['text'])
        self.assertEqual(repeated['intent']['intent'], 'conversation_recall')
        self.assertEqual(len(self.app.prompts), count)
        self.assertEqual(self.app.effects, [])
        self.assertFalse(repeated.get('history_persisted'))

    async def test_stop_talking_ends_pending_input_without_pausing_music_or_model_call(self):
        await self.native.exchange(self.hass, self.runtime, self.input())
        before = len(self.app.prompts)
        result, _, pending = await self.native.exchange(self.hass, self.runtime,
            self.input(text='Stop talking', request='stop-speaking'))
        self.assertTrue(result['success'])
        self.assertEqual(result['intent']['intent'], 'conversation_stop')
        self.assertFalse(pending)
        self.assertEqual(len(self.app.prompts), before)
        self.assertEqual(self.app.effects, [])

    async def test_five_turn_subject_survives_live_track_change(self):
        active = await self.app.fixture.manager.async_start(owner_profile_id='profile-a', locale='en')
        questions = ['Who is Brian Eno?', 'Tell me more about him', 'What about his earlier work?',
                     'Has he worked solo?', 'Tell me more about that artist']
        thread = None
        for index, question in enumerate(questions):
            if index == 2:
                await self.app.fixture.manager.async_update_playback_projection(owner_profile_id='profile-a',
                    session_id=active.session_id, state='playing', media_identity='spotify:track:'+'Z'*22,
                    title='Synthetic changed recording', artist='Different synthetic artist')
            result, _, _ = await self.native.exchange(self.hass, self.runtime,
                self.input(text=question, request='topic-'+str(index)))
            actual = result['conversation']['thread_id']
            if thread is None:
                thread = actual
            self.assertEqual(actual, thread)
            frame = self.app.history.dialogue.owners['profile:profile-a'][thread]
            self.assertTrue(any(subject['name'] == 'Brian Eno' for subject in frame.subjects), frame.subjects)
        self.assertEqual(self.app.effects, [])

    async def test_public_artist_answer_invites_and_accepts_a_spoken_followup(self):
        session = await self.app.fixture.manager.async_start(owner_profile_id="profile-a", locale="nl")
        self.app.reply = "Pearl Jam is een Amerikaanse rockband uit Seattle."
        first = self.input(text="Vertel me iets over Pearl Jam.", request="public-artist-first")
        first.language = "nl"
        answer, conversation, pending = await self.native.exchange(self.hass, self.runtime, first)
        self.assertEqual(answer.get("knowledge_basis"), "fetched_public_music_research_v1", answer)
        self.assertTrue(pending, answer)
        self.assertEqual(answer["text"], self.app.reply + " Wat wil je nog weten over Pearl Jam?")
        self.assertEqual(answer["assistant_message"]["text"], answer["text"])
        self.assertEqual(answer["conversation"]["context"]["session_id"], session.session_id)
        thread = answer["conversation"]["thread_id"]
        replay, _, pending = await self.native.exchange(self.hass, self.runtime, first)
        self.assertEqual(replay["text"], answer["text"])
        self.assertFalse(pending)

        self.app.reply = "Het debuutalbum van Pearl Jam heet Ten."
        followup = self.input(text="Vertel meer.", conversation=conversation, request="public-artist-next")
        followup.language = "nl"
        answer, _, pending = await self.native.exchange(self.hass, self.runtime, followup)
        self.assertIn("Pearl Jam", answer["text"])
        self.assertTrue(pending)
        self.assertEqual(answer["conversation"]["thread_id"], thread)
        self.assertIn("Ten", answer["text"])
        self.assertEqual(answer["text"].count("?"), 1)

        self.app.reply = "Nirvana is een Amerikaanse rockband."
        pivot = self.input(text="Vertel me iets over Nirvana.", conversation=conversation, request="public-artist-pivot")
        pivot.language = "nl"
        answer, _, pending = await self.native.exchange(self.hass, self.runtime, pivot)
        self.assertEqual(answer["conversation"]["thread_id"], thread)
        self.assertEqual(answer["text"], self.app.reply + " Wat wil je nog weten over Nirvana?")
        self.assertTrue(pending)

        stop = self.input(text="Stop met praten.", conversation=conversation, request="public-artist-stop")
        stop.language = "nl"
        _, _, pending = await self.native.exchange(self.hass, self.runtime, stop)
        self.assertFalse(pending)
        self.assertEqual(self.app.effects, [])

    async def test_unverified_artist_generation_uses_literal_source_and_keeps_voice_open(self):
        self.app.reply = "Pearl Jam is een Amerikaanse rockband uit Seattle. De band begon op Mars."
        utterances = (
            ("nl", "Vertel me iets over Pearl Jam.", "Pearl Jam is een Amerikaanse rockband uit Seattle.",
             "Wat wil je nog weten over Pearl Jam?"),
            ("nl", "vertel eens wat over Pearl Jam", "Pearl Jam is een Amerikaanse rockband uit Seattle.",
             "Wat wil je nog weten over Pearl Jam?"),
            ("nl", "Wat weet je over Pearl Jam?", "Pearl Jam is een Amerikaanse rockband uit Seattle.",
             "Wat wil je nog weten over Pearl Jam?"),
            ("en", "Tell me about Pearl Jam", "Pearl Jam is an American rock band from Seattle.",
             "What else would you like to know about Pearl Jam?"),
            ("en", "Tell me a bit about Pearl Jam.", "Pearl Jam is an American rock band from Seattle.",
             "What else would you like to know about Pearl Jam?"),
            ("en", "Tell me something about Pearl Jam?", "Pearl Jam is an American rock band from Seattle.",
             "What else would you like to know about Pearl Jam?"),
        )
        for index, (language, text, identity, invitation) in enumerate(utterances):
            with self.subTest(text=text):
                with self.app.research_http(title="Pearl Jam", text=f"<p>{identity}</p>"), self.app.grounding_agent(accepted=False):
                    question = self.input(text=text, request=f"grounded-intro-{index}")
                    question.language = language
                    answer, conversation, pending = await self.native.exchange(self.hass, self.runtime, question)
                self.assertEqual(answer.get("research_answer_qualification"), "literal_group_identity_v1", answer)
                self.assertEqual(answer["text"], identity + " " + invitation)
                self.assertEqual(answer["assistant_message"]["text"], answer["text"])
                self.assertFalse(answer.get("audio_url"))
                self.assertTrue(pending)
                self.assertEqual(conversation, "conversation-1")
        self.assertEqual(self.app.effects, [])

    async def test_malformed_and_ambiguous_turns_never_dispatch_or_invent_artist_context(self):
        turns = (
            ("nl", "Vertel meer."),
            ("nl", "dsfdsfdsfdsfds"),
            ("nl", "Vertel iets over"),
            ("nl", "Welke dan?"),
            ("en", "Tell me more."),
            ("en", "Which one?"),
            ("en", "play"),
            ("en", "qwrtsdfghjkl"),
        )
        for index, (language, text) in enumerate(turns):
            with self.subTest(text=text):
                question = self.input(text=text, request=f"unclear-{index}")
                question.language = language
                answer, _, pending = await self.native.exchange(self.hass, self.runtime, question)
                self.assertTrue(answer.get("text"), answer)
                self.assertFalse(answer.get("audio_url"))
                self.assertFalse(answer.get("playback_actions"))
                self.assertFalse(pending)
        self.assertEqual(self.app.effects, [])

    async def test_no_session_questions_and_session_only_commands(self):
        manager = self.app.fixture.manager
        original_profile = self.storage.household.profiles["profile-a"]
        allowed = (
            ("Wat voor commando's ken je?", "Vraag het gerust"),
            ("Op welke speaker speelt nu de muziek?", "Garage"),
            ("Welk nummer speelt er nu?", "Black"),
        )
        blocked = (
            ("Zet de stemming op groove.", "Er is geen actieve DJ-sessie."),
            ("Zet de dj aanwezigheid op gebalanceerd.", "Er is geen actieve DJ-sessie."),
            ("Zet het dj karakter op thuis-dj.", "Er is geen actieve DJ-sessie."),
        )
        current = {"is_playing": True, "track_name": "Black", "artist": "Pearl Jam",
                   "device": {"name": "Garage"}}
        backend = AsyncMock(return_value={"success": True, "playback": current})
        with patch.object(self.app.core, "run_music_command", backend):
            for index, (text, expected) in enumerate(allowed + blocked):
                with self.subTest(text=text):
                    question = self.input(text=text, request=f"outside-session-{index}")
                    question.language = "nl"
                    answer, _, _ = await self.native.exchange(self.hass, self.runtime, question)
                    self.assertIn(expected, answer["text"])
                    self.assertFalse(answer.get("audio_url"))
                    self.assertIsNone(manager.current_active("profile-a"))
                    self.assertEqual(self.storage.household.profiles["profile-a"], original_profile)
        self.assertTrue(all(call.args[2] == "status" for call in backend.await_args_list))
        self.assertEqual(self.app.effects, [])

    async def test_ended_session_does_not_supply_an_unrelated_latest_spoken_story(self):
        active = await self.app.fixture.manager.async_start(owner_profile_id='profile-a', locale='en')
        await self.native.exchange(self.hass, self.runtime, self.input())
        await self.app.fixture.manager.async_end(owner_profile_id='profile-a', session_id=active.session_id)
        result, _, _ = await self.native.exchange(self.hass, self.runtime,
            self.input(text='What did you just say?', request='after-session-end'))
        self.assertIn('cannot establish what you just heard', result['text'])
        self.assertIsNone(self.app.fixture.manager.current_active('profile-a'))
        self.assertEqual(self.app.effects, [])

    async def test_other_ha_user_cannot_impersonate_trusted_device(self):
        user = self.input()
        user.context.user_id = 'other-user'
        with self.assertRaises(self.native.SessionConversationError):
            await self.native.exchange(self.hass, self.runtime, user)
        self.assertEqual(self.app.effects, [])
        self.assertEqual(self.app.prompts, [])

    async def test_consent_remove_regrant_cannot_replay_original_request(self):
        await self.native.exchange(self.hass, self.runtime, self.input())
        await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'kitchen', '')
        await self.storage.async_set_profile_mapping('personal_voice_endpoint', 'kitchen', 'profile-a')
        with self.assertRaises(self.native.SessionConversationError):
            await self.native.exchange(self.hass, self.runtime, self.input())
        self.assertEqual(self.app.effects, [])

    async def test_changed_registry_device_and_profile_mapping_close_original_admission(self):
        admission = await self.native.admit(self.hass, self.runtime, self.input())
        self.devices['kitchen'] = SimpleNamespace(id='kitchen')
        with self.assertRaises(self.native.SessionConversationError):
            admission.validate()

    def test_device_status_updates_do_not_withdraw_stable_configuration(self):
        config = {"last_device_status": {"playing": False}, "spotify_refresh_token": "credential-a",
                  "spotify_scope_evidence": {"observed_at": 1, "recently_played": True}}
        digest = self.native._configuration_digest(SimpleNamespace(config=config))
        config["last_device_status"] = {"playing": True}
        config["spotify_scope_evidence"]["observed_at"] = 2
        self.assertEqual(self.native._configuration_digest(SimpleNamespace(config=config)), digest)
        config["spotify_scope_evidence"]["recently_played"] = False
        self.assertNotEqual(self.native._configuration_digest(SimpleNamespace(config=config)), digest)
        config["spotify_scope_evidence"]["recently_played"] = True
        config["spotify_refresh_token"] = "credential-b"
        self.assertNotEqual(self.native._configuration_digest(SimpleNamespace(config=config)), digest)

    def test_native_album_offer_speaks_three_and_only_matches_a_spoken_title(self):
        from custom_components.djconnect.ask_dj import _play_something_from_artist_request

        self.assertEqual(_play_something_from_artist_request(
            "Ik wil iets van Nirvana horen.", include_listening_request=True), "Nirvana")
        user_input = SimpleNamespace(text="Speel iets van Pearl Jam.", language="nl")
        albums = ("Ten", "Vs.", "Vitalogy", "Yield")
        shown = {"result_set_id": "offer", "deadline": 10, "items": [
            {"kind": "album", "title": title, "action_id": str(index)}
            for index, title in enumerate(albums)
        ]}
        result = {"success": True, "intent": {"intent": "artist_item_list"},
                  "result_set": {"result_set_id": "offer"}}
        self.assertTrue(self.native._speak_album_offer(result, shown, user_input, lambda: 5))
        self.assertIn("Ten", result["text"])
        self.assertIn("Vitalogy", result["text"])
        self.assertNotIn("Yield", result["text"])
        self.assertEqual(self.native._spoken_album_choice(shown, "Ten.", lambda: 5), {
            "operation": "play", "result_set_id": "offer", "action_id": "0"})
        self.assertIsNone(self.native._spoken_album_choice(shown, "Yield", lambda: 5))
        self.assertIsNone(self.native._spoken_album_choice(shown, "Ten", lambda: 10))

    async def test_native_listening_request_can_play_the_spoken_album_in_same_thread(self):
        actions = [
            {"kind": "album", "title": title, "uri": "spotify:album:" + str(index) * 22}
            for index, title in enumerate(("Ten", "Vs.", "Vitalogy", "Yield"), 1)
        ]
        from custom_components.djconnect import http

        with patch.object(self.app.core, "_artist_album_playlist_options_response", AsyncMock(
            return_value={"success": True, "text": "Choose an album.", "playback_actions": actions}
        )) as catalogue, patch.object(http, "_handle_ask_dj_play_recommendation", AsyncMock(
            return_value={"success": True, "text": "Playback requested."}
        )) as play:
            offered, conversation, pending = await self.native.exchange(
                self.hass, self.runtime, self.input(text="Ik wil iets van Pearl Jam horen."))
            catalogue.assert_awaited_once()
            self.assertEqual(catalogue.await_args.args[2], "Pearl Jam")
            self.assertTrue(pending)
            self.assertIn("Ten", offered["text"])
            self.assertNotIn("Yield", offered["text"])
            self.assertEqual(self.app.prompts, [])
            play.assert_not_awaited()

            selected, _, pending = await self.native.exchange(
                self.hass, self.runtime, self.input(text="Ten", request="choice", conversation=conversation))
            self.assertTrue(selected["success"])
            self.assertFalse(pending)
            play.assert_awaited_once()
            self.assertEqual(play.await_args.args[2]["uri"], actions[0]["uri"])

    async def test_ambiguous_spoken_play_repeats_choices_and_waits_for_a_number(self):
        actions = [
            {"kind": "album", "title": title, "uri": "spotify:album:" + str(index) * 22}
            for index, title in enumerate(("Ten", "Vs.", "Vitalogy", "Yield"), 1)
        ]
        from custom_components.djconnect import http

        with patch.object(self.app.core, "_artist_album_playlist_options_response", AsyncMock(
            return_value={"success": True, "text": "Choose an album.", "playback_actions": actions}
        )), patch.object(http, "_handle_ask_dj_play_recommendation", AsyncMock(
            return_value={"success": True, "text": "Playback requested."}
        )) as play:
            offer, conversation, _ = await self.native.exchange(
                self.hass, self.runtime, self.input(text="Ik wil iets van Pearl Jam horen."))
            clarification, _, pending = await self.native.exchange(
                self.hass, self.runtime,
                self.input(text="Speel af.", request="ambiguous", conversation=conversation))
            self.assertEqual(clarification["intent"]["intent"], "clarification_needed")
            self.assertEqual(clarification["result_set"]["result_set_id"], offer["result_set"]["result_set_id"])
            self.assertTrue(pending)
            for title in ("Ten", "Vs.", "Vitalogy"):
                self.assertIn(title, clarification["text"])
            self.assertNotIn("Yield", clarification["text"])
            play.assert_not_awaited()

            selected, _, pending = await self.native.exchange(
                self.hass, self.runtime,
                self.input(text="Twee.", request="number", conversation=conversation))
            self.assertTrue(selected["success"])
            self.assertFalse(pending)
            play.assert_awaited_once()
            self.assertEqual(play.await_args.args[2]["uri"], actions[1]["uri"])

    async def test_current_track_offers_read_only_followup_for_the_same_recording(self):
        import importlib

        reply_artwork = importlib.import_module("custom_components.djconnect.reply_artwork")

        uri = "spotify:track:" + "D" * 22
        playback = {"uri": uri, "track_name": "Deep", "artist": "Pearl Jam",
                    "album_name": "Ten", "is_playing": True}
        catalogue = {"uri": uri, "title": "Deep", "artist": "Pearl Jam", "artist_id": "P" * 22}

        async def command(_hass, _runtime, name, *args):
            if name == "status":
                return {"success": True, "playback": playback}
            self.assertEqual((name, args), ("track_metadata", (uri,)))
            return {"success": True, "track": catalogue}

        with patch.object(self.app.core, "_playback_context", AsyncMock(return_value=playback)), \
                patch.object(self.app.core, "run_music_command", AsyncMock(side_effect=command)) as backend, \
                patch.object(reply_artwork, "source_admission", return_value=(None, lambda: True)), \
                patch.object(self.app.core, "_informational_assist_response", AsyncMock(return_value={
                    "success": True, "text": "Recording context.", "action": "none"
                })) as research:
            question = self.input(text="Welk nummer speelt er nu?", request="now-playing")
            question.language = "nl"
            answer, conversation, pending = await self.native.exchange(self.hass, self.runtime, question)
            self.assertIn("Deep", answer["text"])
            self.assertTrue(pending)
            research.assert_not_awaited()

            followup = self.input(text="Vertel meer.", request="recording", conversation=conversation)
            followup.language = "nl"
            answer, _, pending = await self.native.exchange(self.hass, self.runtime, followup)
            self.assertEqual(answer["text"], "Recording context.")
            self.assertFalse(pending)
            self.assertEqual(research.await_args.kwargs["recording_lookup"], ("Pearl Jam", "Deep"))
            self.assertEqual([call.args[2] for call in backend.await_args_list],
                             ["status", "track_metadata", "status"])

            question = self.input(text="Welk nummer speelt er nu?", request="before-track-change")
            _, conversation, pending = await self.native.exchange(self.hass, self.runtime, question)
            self.assertTrue(pending)
            playback["uri"] = "spotify:track:" + "X" * 22
            backend.reset_mock()
            research.reset_mock()
            followup = self.input(text="Vertel meer.", request="after-track-change", conversation=conversation)
            answer, _, pending = await self.native.exchange(self.hass, self.runtime, followup)
            self.assertEqual(answer["knowledge_basis"], "public_recording_research_unavailable")
            self.assertFalse(pending)
            research.assert_not_awaited()
            self.assertEqual([call.args[2] for call in backend.await_args_list], ["status"])

    async def test_native_reads_owned_playlist_names_without_playback(self):
        from custom_components.djconnect.domain.profile import ProfilePreferences

        await self.storage.async_update_profile("profile-a", preferences=ProfilePreferences(
            default_backend_id="source-spotify", default_music_account_id="source-account"))
        names = ["Roadtrip", "Rustig wakker worden", "Jazz bij het eten"]
        playlists = [
            {"uri": "spotify:playlist:" + str(index) * 22, "title": title}
            for index, title in enumerate(names, 1)
        ]

        async def command(_hass, _runtime, name, *args):
            if name == "status":
                return {"success": True, "playback": {}}
            self.assertEqual((name, args), ("playlists", ({"limit": 10},)))
            return {"success": True, "playlists": playlists}

        with patch("custom_components.djconnect.profile_backend.profile_backend_entry_id", return_value=""), \
                patch.object(self.app.core, "run_music_command", AsyncMock(side_effect=command)) as backend:
            question = self.input(text="Welke playlists heb ik?", request="my-playlists")
            question.language = "nl"
            answer, _, pending = await self.native.exchange(self.hass, self.runtime, question)

        self.assertEqual(answer["intent"]["intent"], "spotify_user_playlists")
        self.assertTrue(answer["text"].endswith(". ".join(names) + "."), answer["text"])
        self.assertIn("- Roadtrip", answer["assistant_message"]["text"])
        self.assertEqual([action["title"] for action in answer["playback_actions"]], names)
        self.assertEqual([call.args[2] for call in backend.await_args_list], ["status", "playlists"])
        self.assertFalse(pending)

    async def test_native_offers_and_plays_exact_spoken_track_version(self):
        from custom_components.djconnect import http
        from custom_components.djconnect.domain.profile import ProfilePreferences

        await self.storage.async_update_profile("profile-a", preferences=ProfilePreferences(
            default_backend_id="source-spotify", default_music_account_id="source-account"))
        tracks = [
            {"track_name": title, "artist": artist, "uri": "spotify:track:" + str(index) * 22}
            for index, (title, artist) in enumerate((
                ("Zombie", "The Cranberries"), ("Zombie - 2025 Remastered", "The Cranberries"),
                ("Zombie", "Ran-D"), ("Time of the Season", "The Zombies"),
            ), 1)
        ]
        with patch("custom_components.djconnect.profile_backend.profile_backend_entry_id", return_value=""), \
                patch.object(self.app.core, "_spotify_track_search", AsyncMock(
            return_value={"success": True, "tracks": tracks}
        )) as search, patch.object(http, "_handle_ask_dj_play_recommendation", AsyncMock(
            return_value={"success": True, "text": "Playback requested."}
        )) as play:
            question = self.input(text="Speel zombie.", request="zombie")
            question.language = "nl"
            offer, conversation, pending = await self.native.exchange(self.hass, self.runtime, question)
            self.assertTrue(pending)
            self.assertIn("1. Zombie, The Cranberries", offer["text"])
            self.assertIn("2. Zombie - 2025 Remastered, The Cranberries", offer["text"])
            self.assertIn("3. Zombie, Ran-D", offer["text"])
            self.assertNotIn("Time of the Season", offer["text"])
            self.assertNotIn("Tik", offer["text"])
            play.assert_not_awaited()
            search.assert_awaited_once()

            frame, = self.app.history.dialogue.owners["profile:profile-a"].values()
            self.assertIsNone(self.native._spoken_numbered_choice(
                frame.result_set, "The Cranberries", self.app.history.dialogue.clock))
            choice = self.input(text="Optie twee.", conversation=conversation, request="zombie-choice")
            choice.language = "nl"
            result, _, pending = await self.native.exchange(self.hass, self.runtime, choice)
            self.assertTrue(result["success"])
            self.assertFalse(pending)
            play.assert_awaited_once()
            self.assertEqual(play.await_args.args[2]["uri"], tracks[1]["uri"])
            search.assert_awaited_once()

            devices = {"success": True, "devices": [
                {"id": "speaker-a", "name": "Keuken"},
                {"id": "speaker-b", "name": "Woonkamer"},
            ]}
            play.side_effect = http._speaker_selection_for_recommendation
            with patch.object(http, "run_music_command", AsyncMock(return_value=devices)), \
                    patch.object(self.app.core, "run_music_command", AsyncMock(return_value=devices)), \
                    patch.object(http, "_handle_ask_dj_play_recommendation_on_output", AsyncMock(
                        return_value={"success": True, "text": "Playback requested."}
                    )) as play_on_output:
                question = self.input(text="speel zombie", conversation=conversation, request="zombie-again")
                question.language = "nl"
                repeat, conversation, pending = await self.native.exchange(self.hass, self.runtime, question)
                self.assertEqual(repeat["text"], offer["text"])
                self.assertTrue(pending)

                choice = self.input(text="drie", conversation=conversation, request="zombie-third")
                choice.language = "nl"
                output, conversation, pending = await self.native.exchange(self.hass, self.runtime, choice)
                self.assertTrue(pending, output)
                self.assertIn("2. Woonkamer", output["text"])
                play_on_output.assert_not_awaited()

                speaker = self.input(text="Woonkamer.", conversation=conversation, request="zombie-speaker")
                speaker.language = "nl"
                result, _, pending = await self.native.exchange(self.hass, self.runtime, speaker)
                self.assertTrue(result["success"], result)
                self.assertFalse(pending)
                play_on_output.assert_awaited_once()
                action = play_on_output.await_args.args[2]
                self.assertEqual(action["output_id"], "speaker-b")
                self.assertEqual(action["recommendation"]["uri"], tracks[2]["uri"])
                self.assertEqual(search.await_count, 2)

    async def test_explicit_lifecycle_uses_existing_owner_without_music_effect(self):
        from unittest.mock import AsyncMock
        from custom_components.djconnect.playback_observation import PlaybackObservationManager
        with patch.object(self.app.handlers, '_async_generate_initial_session_moment', AsyncMock()), patch.object(
                PlaybackObservationManager, 'async_start_spotify', AsyncMock()):
            started, _, _ = await self.native.exchange(self.hass, self.runtime,
                self.input(text='Start a DJ session', request='start-1'))
        self.assertTrue(started['success'], started)
        active = self.app.fixture.manager.current_active('profile-a')
        self.assertIsNotNone(active)
        replay, _, _ = await self.native.exchange(self.hass, self.runtime,
            self.input(text='Start a DJ session', request='start-1'))
        self.assertTrue(replay['success'], replay)
        self.assertEqual(self.app.fixture.manager.current_active('profile-a').session_id, active.session_id)
        ended, _, _ = await self.native.exchange(self.hass, self.runtime,
            self.input(text='End the DJ session', request='end-1'))
        self.assertTrue(ended['success'], ended)
        self.assertIsNone(self.app.fixture.manager.current_active('profile-a'))
        self.assertEqual(self.app.effects, [])

    async def test_saved_lifecycle_replay_keeps_original_target_after_frame_disposal(self):
        from unittest.mock import AsyncMock
        from custom_components.djconnect.playback_observation import PlaybackObservationManager
        with patch.object(self.app.handlers, '_async_generate_initial_session_moment', AsyncMock()), patch.object(
                PlaybackObservationManager, 'async_start_spotify', AsyncMock()):
            start = self.input(text='Start a DJ session', request='saved-start')
            await self.native.exchange(self.hass, self.runtime, start)
            original = self.app.fixture.manager.current_active('profile-a').session_id
            frames = self.app.history.dialogue.owners['profile:profile-a']
            for key in list(frames):
                if key.startswith('ha-'):
                    del frames[key]
            replay, _, _ = await self.native.exchange(self.hass, self.runtime, start)
            self.assertTrue(replay['success'])
            self.assertEqual(self.app.fixture.manager.current_active('profile-a').session_id, original)
            end = self.input(text='End the DJ session', request='saved-end')
            await self.native.exchange(self.hass, self.runtime, end)
            with self.assertRaisesRegex(self.native.SessionConversationError, 'session_context_changed'):
                await self.native.exchange(self.hass, self.runtime, start)
            self.assertIsNone(self.app.fixture.manager.current_active('profile-a'))
            ended_replay, _, _ = await self.native.exchange(self.hass, self.runtime, end)
            self.assertTrue(ended_replay['success'])
            await self.native.exchange(self.hass, self.runtime,
                self.input(text='Start a DJ session', request='replacement-start'))
            with self.assertRaisesRegex(self.native.SessionConversationError, 'session_context_changed'):
                await self.native.exchange(self.hass, self.runtime, end)
            self.assertNotEqual(self.app.fixture.manager.current_active('profile-a').session_id, original)
            with self.assertRaisesRegex(self.native.SessionConversationError, 'session_context_changed'):
                await self.native.exchange(self.hass, self.runtime, start)
        self.assertEqual(self.app.effects, [])

    async def test_import_does_not_restore_personal_trust_and_profile_delete_does_not_transfer_it(self):
        from custom_components.djconnect.domain.storage import household_to_storage, household_from_storage
        saved = household_to_storage(self.storage.household)
        self.assertTrue(household_from_storage(saved).shared.personal_voice_endpoint_profile_ids)
        self.assertFalse(household_from_storage(saved, trusted_bindings=False).shared.personal_voice_endpoint_profile_ids)
        from custom_components.djconnect.domain.storage import _reassign_shared_profile_references
        shared = _reassign_shared_profile_references(self.storage.household.shared, 'profile-a', 'profile-b')
        self.assertEqual(shared.personal_voice_endpoint_profile_ids, {})


class NativeVoiceActualHAEvidenceTest(unittest.TestCase):
    def test_actual_ha_receipts_bind_all_source_and_keep_physical_and_guest_scope_open(self):
        import hashlib
        import json
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        proof = json.loads((root/'examples/client_contracts/ha_native_voice_v1/ha-dev-core-418-activitykit-terminal-withdrawal-20261204.json').read_text())
        self.assertTrue(proof['source_before_after_equal'])
        actual = {str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in (root/'custom_components/djconnect').rglob('*')
                  if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc'}
        self.assertEqual(proof['source_pins'], actual)
        self.assertEqual(len(actual), 380)
        for path, digest in proof['harness_pins'].items():
            self.assertEqual(hashlib.sha256((root/path).read_bytes()).hexdigest(), digest)
        self.assertEqual(len(proof['executions']), 2)
        for execution in proof['executions']:
            self.assertEqual(execution['exit_code'], 0)
            self.assertEqual(hashlib.sha256((root/execution['harness']).read_bytes()).hexdigest(), execution['harness_sha256'])
            self.assertTrue(execution['receipt']['source_unchanged'])
            self.assertEqual(execution['receipt']['extension']['physical_satellite'], 'NOT_RUN')
            self.assertEqual(execution['receipt']['extension']['real_provider_calls'], 0)
        self.assertIn({'scenario': 'actual_native_spoken_current_speaker_uses_backend_status', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        self.assertIn({'scenario': 'actual_native_spoken_implicit_favorite_requests_current_track', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        self.assertIn({'scenario': 'actual_native_named_speaker_command_resumes_on_exact_output', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        self.assertIn({'scenario': 'actual_native_spoken_mood_updates_only_active_session', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        self.assertIn({'scenario': 'actual_native_spoken_presence_updates_only_active_session', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        self.assertIn({'scenario': 'actual_native_spoken_persona_updates_only_active_session', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        self.assertIn({'scenario': 'actual_native_public_artist_answer_opens_spoken_followup', 'status': 'PASS'},
                      proof['executions'][0]['receipt']['extension']['requests'])
        cases = proof['executions'][1]['receipt']['extension']['cases']
        self.assertEqual({key for key in cases if key.startswith('native_')}, {
            'native_exact_same_offer_known_output', 'native_same_mix_one_output_question',
            'native_session_start_same_three_offers_no_playback_no_retry_regeneration',
            'native_saved_lifecycle_replay_retains_original_target_after_disposal'})
        self.assertEqual(set(cases.values()), {'PASS'})
        self.assertEqual(proof['shared_guest_request_display_delivery'], 'NOT_QUALIFIED_BY_PERSONAL_GATE')
        self.assertEqual(proof['installed'], 'NOT_RUN')


if __name__ == '__main__':
    unittest.main()
