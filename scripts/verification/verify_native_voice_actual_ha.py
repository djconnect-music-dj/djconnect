"""Actual HA ConversationInput/entity/registry/SQLite; declared model and physical-device fixtures.

Run only in a network-none container with an empty lab and readonly candidate.
Never loads HA-dev/prod configuration, credentials or a physical microphone.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

import verify_requested_moments_http as harness


async def qualify(hass, manager, history, request, client):
    from homeassistant.components import conversation
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.core import Context
    from homeassistant.helpers import device_registry
    from custom_components.djconnect import DJConnectRuntime, _register_developer_services, pipeline
    from custom_components.djconnect.conversation import DJConnectConversationAgent
    from custom_components.djconnect.domain.music_account import MusicAccountKind
    from custom_components.djconnect.domain.profile import ProfilePreferences
    from custom_components.djconnect.native_voice import exchange, current_admission
    from custom_components.djconnect.profile_context import profile_storage
    from custom_components.djconnect import ask_dj
    from custom_components.djconnect.ask_dj import service

    # Explicit fixture setup, not physical endpoint admission evidence.
    entry = harness.owning_harness.entry('native-voice-entry', {
        'client_type': 'conversation_agent', 'device_id': 'djconnect-conversation-agent',
        'assist_pipeline_id': 'history-fixture-pipeline', 'music_backend': 'later_manual',
    })
    hass.config_entries._entries[entry.entry_id] = entry
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    runtime = DJConnectRuntime(entry, device_token=None)
    hass.data['djconnect'][entry.entry_id] = runtime
    agent = DJConnectConversationAgent(runtime)
    agent.hass = hass
    registry = device_registry.async_get(hass)
    devices = [registry.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={('native_voice_fixture', name)}, name=name) for name in ('Kitchen', 'Study')]
    storage = profile_storage(hass)
    await storage.async_upsert_device(
        'djconnect-conversation-agent', 'conversation_agent', linked_profile_id='profile-other')
    await storage.async_upsert_music_account(
        'text-fixture-account', 'source-spotify', kind=MusicAccountKind.PERSONAL,
        display_name='Text fixture account', linked_profile_ids=frozenset({'profile-other'}))
    await storage.async_update_profile('profile-other', preferences=ProfilePreferences(
        default_backend_id='source-spotify', default_music_account_id='text-fixture-account'))
    _register_developer_services(hass, entry, runtime)
    for device in devices:
        await storage.async_set_profile_mapping('personal_voice_endpoint', device.id, 'profile-a')
    calls = []
    async def model(_hass, data, **kwargs):
        assert data['agent_id'] == 'history-fixture-agent'
        assert kwargs.get('allow_agent_fallback') is False
        calls.append({'agent': data['agent_id'], 'fallback': False})
        return {'response': {'speech': {'plain': {'speech': 'A synthetic compact music explanation.'}}}}
    def user(device=devices[0], text='What is a tritone?', conv='native-conversation', context=None, language='en'):
        return conversation.ConversationInput(text=text, language=language,
            conversation_id=conv, context=context or Context(), device_id=device.id,
            satellite_id=None, agent_id='conversation.djconnect_dj')
    async def current_output(_hass, _runtime, command, *args, **kwargs):
        assert command == 'status'
        return {'success': True, 'playback': {'is_playing': True, 'device': {'name': 'Woonkamer'}}}

    records = []
    with patch.object(pipeline, '_call_conversation_process_transport', model), patch.object(
            service, 'async_exchange', wraps=service.async_exchange) as shared:
        reply = await agent._async_handle_message(user(), object())
        speech = reply.response.as_dict()['speech']['plain']['speech']
        assert speech == 'I couldn’t verify enough source information to answer that reliably.', speech
        # Deliberately unsupported model prose must not become an accepted fact.
        # Positive non-model question uses the same native entity/service next.
        bound = shared.call_args.args[2]
        help_reply = await agent.async_process(user(text='help', conv='native-help'))
        assert help_reply.response.as_dict()['speech']['plain']['speech']
        assert not help_reply.continue_conversation
        assert not reply.continue_conversation
        assert reply.conversation_id == 'native-conversation'
        assert shared.await_count == 2
        assert 'session_id' not in bound['conversation_context']
        assert bound['audio_response'] == 'never'
        assert bound['ha_device_id'] == devices[0].id
        original = user(conv='retry-conversation')
        first = await exchange(hass, runtime, original)
        count = len(calls)
        replay = await exchange(hass, runtime, original)
        assert len(calls) == count
        assert first[0]['text'] == replay[0]['text']
        await exchange(hass, runtime, user(devices[1]))
        threads = history.dialogue.owners['profile:profile-a']
        assert len([key for key in threads if key.startswith('ha-')]) == 4
        assert current_admission.get() is None
        records += [{'scenario': 'actual_native_entity_common_service_help_and_unsupported_fact_rejection', 'status': 'PASS'},
                    {'scenario': 'original_ha_request_no_duplicate_model', 'status': 'PASS'},
                    {'scenario': 'two_registry_endpoints_separate_threads', 'status': 'PASS'}]
        before_speaker_question = len(calls)
        with patch.object(ask_dj, 'run_music_command', current_output):
            output = await agent.async_process(user(text='Op welke speaker speelt nu de muziek?',
                                                    conv='native-help', language='nl'))
        assert output.response.as_dict()['speech']['plain']['speech'] == 'Muziek speelt nu op Woonkamer.'
        assert not output.continue_conversation
        assert len(calls) == before_speaker_question
        records.append({'scenario': 'actual_native_spoken_current_speaker_uses_backend_status', 'status': 'PASS'})
        from custom_components.djconnect.ask_dj.dialogue import current_turn

        async def playlists(_hass, _runtime, command, *args):
            if command == 'status':
                return {'success': True, 'playback': {}}
            assert (command, args) == ('playlists', ({'limit': 10},))
            return {'success': True, 'playlists': [
                {'uri': 'spotify:playlist:' + '3' * 22, 'title': 'Jazz bij het eten'},
                {'uri': 'spotify:playlist:' + '4' * 22, 'title': 'Roadtrip'},
            ]}

        assert manager.current_active('profile-a') is None
        with patch.object(ask_dj, 'run_music_command', playlists), patch(
                'custom_components.djconnect.profile_backend.profile_backend_entry_id', return_value=''):
            inventory = await hass.services.async_call(
                'djconnect', 'ask_dj', {'text': 'Welke playlists heb ik?', 'locale': 'nl',
                                      'audio_response': 'never'},
                blocking=True, return_response=True)
        assert inventory['success'], inventory.get('error')
        assert inventory['text'].splitlines()[2:] == ['- Jazz bij het eten', '- Roadtrip'], inventory['text']
        assert not inventory.get('audio_url')
        assert manager.current_active('profile-other') is None
        records.append({'scenario': 'actual_ha_developer_text_service_lists_playlists_without_session_or_audio',
                        'status': 'PASS'})

        writes = []

        async def save_favorite(_hass, _runtime, command, value):
            assert (command, value) == ('set_current_track_favorite', True)
            assert tuple(grant.families for grant in current_turn.get().effect_grants) == (frozenset({'favorite'}),)
            writes.append(command)
            return {'success': True, 'playback': {'track_name': 'Deep', 'artist': 'Pearl Jam', 'favorite_status': True}}

        with patch.object(ask_dj, 'run_music_command', save_favorite):
            favorite = await agent.async_process(user(text='Voeg toe aan mijn favorieten.',
                                                      conv='native-help', language='nl'))
        assert favorite.response.as_dict()['speech']['plain']['speech'] == 'Ik heb Pearl Jam - Deep toegevoegd aan je favorieten.'
        assert not favorite.continue_conversation
        assert writes == ['set_current_track_favorite'] and len(calls) == before_speaker_question
        records.append({'scenario': 'actual_native_spoken_implicit_favorite_requests_current_track', 'status': 'PASS'})
        from custom_components.djconnect.ask_dj import recording_output

        bedroom = {'id': 'speaker-bedroom', 'name': 'Slaapkamer'}
        living_room = {'id': 'speaker-living-room', 'name': 'Woonkamer', 'is_active': True}

        async def live_outputs(_hass, _runtime):
            return [living_room, bedroom]

        async def resume(_hass, _runtime, command, value, *, play):
            assert (command, value, play) == ('set_output', bedroom['id'], True)
            turn = current_turn.get()
            turn.require_effect('output', output_id=value)
            turn.require_effect('play', output_id=value)
            writes.append(command)
            return {'success': True, 'playback': {'is_playing': True, 'device': bedroom}}

        with patch.object(recording_output, 'current_inventory', live_outputs), \
                patch.object(ask_dj, 'run_music_command', resume):
            for phrase in ('Start muziek op Slaapkamer.', 'Zet muziek op Slaapkamer.'):
                resumed = await agent.async_process(user(text=phrase, conv='native-help', language='nl'))
                assert resumed.response.as_dict()['speech']['plain']['speech'] == 'Muziek speelt nu op Slaapkamer.'
                assert not resumed.continue_conversation
        assert writes == ['set_current_track_favorite', 'set_output', 'set_output']
        assert len(calls) == before_speaker_question
        records.append({'scenario': 'actual_native_named_speaker_command_resumes_on_exact_output', 'status': 'PASS'})
        session = await manager.async_start(owner_profile_id='profile-a', selected_mood='chill', locale='nl')
        profile = storage.household.profiles['profile-a']
        playback = session.broadcast.state.playback
        spoken_mood = user(text='Zet de stemming op Groove.', conv='native-help', language='nl')
        mood_answer = await agent.async_process(spoken_mood)
        assert mood_answer.response.as_dict()['speech']['plain']['speech'] == 'De stemming van deze sessie staat nu op Groove.'
        current = manager.current_active('profile-a')
        assert (current.session_id, current.selected_mood, current.mood_revision) == (session.session_id, 'groove', 1)
        assert current.broadcast.state.playback == playback and storage.household.profiles['profile-a'] == profile
        replay = await agent.async_process(spoken_mood)
        assert replay.response.as_dict()['speech']['plain']['speech'] == mood_answer.response.as_dict()['speech']['plain']['speech']
        assert manager.current_active('profile-a').mood_revision == 1 and len(calls) == before_speaker_question
        records.append({'scenario': 'actual_native_spoken_mood_updates_only_active_session', 'status': 'PASS'})
        prior = await manager.async_update_presence(owner_profile_id='profile-a', session_id=session.session_id,
                                                    selected_presence='occasional', expected_revision=0)
        spoken_presence = user(text='Zet de DJ aanwezigheid op gebalanceerd.', conv='native-help', language='nl')
        presence_answer = await agent.async_process(spoken_presence)
        assert presence_answer.response.as_dict()['speech']['plain']['speech'] == 'De DJ-aanwezigheid van deze sessie staat nu op Gebalanceerd.'
        current = manager.current_active('profile-a')
        assert (current.session_id, current.selected_presence, current.presence_revision) == (session.session_id, 'balanced', 2)
        assert current.mood_revision == 1 and current.presence_ledger is prior.presence_ledger
        assert current.broadcast.state.playback == playback and storage.household.profiles['profile-a'] == profile
        assert len(calls) == before_speaker_question
        records.append({'scenario': 'actual_native_spoken_presence_updates_only_active_session', 'status': 'PASS'})
        from custom_components.djconnect.session_runtime import DJPersona

        prior = await manager.async_update_persona(owner_profile_id='profile-a', session_id=session.session_id,
                                                   dj_persona=DJPersona.RADIO_DJ, expected_revision=0)
        spoken_persona = user(text='Zet het DJ karakter op thuis-dj.', conv='native-help', language='nl')
        persona_answer = await agent.async_process(spoken_persona)
        assert persona_answer.response.as_dict()['speech']['plain']['speech'] == 'Het DJ-karakter van deze sessie staat nu op Thuis-dj.'
        current = manager.current_active('profile-a')
        assert (current.session_id, current.dj_persona, current.persona_revision) == (session.session_id, DJPersona.HOME_DJ, 2)
        assert current.mood_revision == prior.mood_revision and current.presence_revision == prior.presence_revision
        assert current.broadcast.state.playback == playback and storage.household.profiles['profile-a'] == profile
        assert len(calls) == before_speaker_question
        records.append({'scenario': 'actual_native_spoken_persona_updates_only_active_session', 'status': 'PASS'})

        async def qualified_artist_reply(*args, **kwargs):
            current_turn.get().public_research = {'resolved_public_subject': 'Pearl Jam'}
            return ask_dj._core_answer('Pearl Jam is een Amerikaanse rockband uit Seattle.',
                                       knowledge_basis='fetched_public_music_research_v1',
                                       model_processing_basis='qualified_dialogue_v1')

        with patch.object(ask_dj, '_informational_assist_response', qualified_artist_reply):
            artist = await agent.async_process(user(text='Vertel me iets over Pearl Jam.',
                                                    conv='native-help', language='nl'))
        assert artist.conversation_id == 'native-help'
        assert artist.continue_conversation
        assert artist.response.as_dict()['speech']['plain']['speech'] == (
            'Pearl Jam is een Amerikaanse rockband uit Seattle. Wat wil je nog weten over Pearl Jam?')
        stopped = await agent.async_process(user(text='Stop met praten.', conv=artist.conversation_id, language='nl'))
        assert not stopped.continue_conversation
        records.append({'scenario': 'actual_native_public_artist_answer_opens_spoken_followup', 'status': 'PASS'})
        await manager.async_end(owner_profile_id='profile-a', session_id=session.session_id)
        await storage.async_set_profile_mapping('personal_voice_endpoint', devices[0].id, '')
        denied = await agent.async_process(user())
        assert 'personal access' in denied.response.as_dict()['speech']['plain']['speech']
        records.append({'scenario': 'withdrawn_personal_access', 'status': 'PASS'})
        await storage.async_set_profile_mapping('personal_voice_endpoint', devices[0].id, 'profile-a')
        # Real HA agent registry points back to this ingress: no recursion/model call.
        conversation.async_set_agent(hass, entry, agent)
        before = len(calls)
        with patch.object(pipeline, '_assist_context', return_value={'agent_id': entry.entry_id}):
            denied = await agent.async_process(user())
        assert 'separate AI conversation agent' in denied.response.as_dict()['speech']['plain']['speech']
        assert len(calls) == before
        records.append({'scenario': 'actual_ha_agent_self_reference_denied', 'status': 'PASS'})
        conversation.async_unset_agent(hass, entry)
    return {'requests': records, 'actual_ha_conversation_entity': True,
            'actual_ha_input_dataclass': True, 'actual_ha_device_registry': True,
            'common_application_service_spy': True, 'fixture_model_calls': len(calls),
            'physical_satellite': 'NOT_RUN', 'real_provider_calls': 0,
            'audible_turn_taking_and_display': 'OPEN'}


async def main():
    harness.qualify = qualify
    await harness.run()
    path = Path(os.environ['DJC_LAB_ROOT'])/'http-requested-moments-receipt.json'
    result = json.loads(path.read_text())
    path.with_name('native-voice-actual-ha.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    asyncio.run(main())
