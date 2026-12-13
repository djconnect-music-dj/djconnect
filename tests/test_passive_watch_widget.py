"""Minimal independently consented Watch view; never phone grant replication."""
from dataclasses import replace
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tests import test_passive_session_progress as progress


class WatchWidgetProjectionTests(unittest.TestCase):
    setUpClass = progress.PassiveProgressTests.__dict__['setUpClass']
    tearDownClass = progress.PassiveProgressTests.__dict__['tearDownClass']
    source_pair = progress.PassiveProgressTests.source_pair
    run_sequence = progress.PassiveProgressTests.run_sequence
    prepare = progress.PassiveProgressTests.prepare
    sample = progress.PassiveProgressTests.sample

    def watch_frame(self, elapsed=1, version=1):
        grant = replace(self.grant, surface='watch_widget', projection_version=version, locked_display=True)
        with patch('time.monotonic', return_value=100+elapsed), patch('time.time', return_value=self.wall+elapsed):
            return self.passive.projection(self.session, grant)

    def test_detailed_watch_grant_preserves_original_progress_and_expires(self):
        self.sample()
        frame = self.watch_frame(version=2)
        self.assertEqual((frame['schema_version'], frame['scope']), (2, 'paired_watch_widget_v2'))
        music = frame['now_playing']
        self.assertIn('artist', music)
        self.assertIn('album', music)
        self.assertEqual(music['progress']['position_ms'], 12000)
        self.assertEqual(music, self.watch_frame(8, version=2)['now_playing'])
        self.assertNotIn('artist', self.watch_frame()['now_playing'])
        self.assertIsNone(self.watch_frame(121, version=2)['now_playing'])
        self.grant = replace(self.grant, authority=lambda: False)
        result = self.watch_frame(version=2)
        self.assertIsNone(result['now_playing'])
        self.assertNotIn('contribution', result)

    def test_detailed_watch_requires_new_explicit_consent(self):
        body = dict(contract_version=1, device_id='device', session_id='session', surface='watch_widget',
                    client_type='watchos', enabled=True, os_snapshot_cache=True, locked_display=True,
                    projection_version=2)
        self.assertFalse(self.passive._surface_contract(body, True))
        for value in (False, 1, 'true', None):
            self.assertFalse(self.passive._surface_contract(dict(body, watch_details=value), True))
        self.assertTrue(self.passive._surface_contract(dict(body, watch_details=True), True))
        self.assertFalse(self.passive._surface_contract(dict(body, watch_details=True, projection_version=1), True))

    def test_watch_contains_only_selected_track_mood_and_original_source_bindings(self):
        self.sample()
        frame = self.watch_frame()
        self.assertEqual(frame['scope'], 'paired_watch_widget_v1')
        self.assertEqual(frame['surface'], 'watch_widget')
        self.assertEqual(frame['schema_version'], 1)
        self.assertEqual(frame['now_playing']['track'], 'Original track')
        self.assertEqual(set(frame['now_playing']), {'item_id','subject_uri','track','observed_at',
            'expires_at','source_url','attribution','usage_basis'})
        for key in ('contribution','contribution_status','persona','presence','navigation','playback_state'):
            self.assertNotIn(key, frame)
        self.assertNotIn('progress', frame['now_playing'])
        self.assertEqual(frame['cache_policy']['scope'], 'current_watch_widget_only')
        self.assertIs(frame['cache_policy']['locked_display'], True)

    def test_watch_minimal_envelope_is_closed(self):
        self.sample()
        frame = self.watch_frame()
        self.assertEqual(set(frame), {'schema_version','scope','surface','binding_id','generation',
            'session_id','delivery_sequence','as_of','observed_at','expires_at','state',
            'cache_policy','mood','now_playing','artwork','now_playing_status','artwork_status','revision'})

    def test_watch_read_does_not_refresh_sample_or_original_expiry(self):
        b, _ = self.sample()
        original = b.passive_observation
        first, second = self.watch_frame(), self.watch_frame(8)
        self.assertEqual(first['now_playing'], second['now_playing'])
        self.assertEqual(first['revision'], second['revision'])
        self.assertIs(b.passive_observation, original)
        self.assertIsNone(self.watch_frame(121)['now_playing'])
        self.assertIsNone(self.watch_frame(121)['mood']['value'])

    def test_watch_authority_withdrawal_has_no_phone_or_contribution_fallback(self):
        self.sample()
        self.grant = replace(self.grant, authority=lambda: False)
        frame = self.watch_frame()
        self.assertEqual(frame['state'], 'withdrawn')
        self.assertIsNone(frame['mood']['value'])
        self.assertIsNone(frame.get('now_playing'))
        self.assertEqual(frame['artwork'], [])
        self.assertNotIn('contribution', frame)


class WatchWidgetRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_conditional_disable_is_only_admitted_for_the_original_watch_scope(self):
        from custom_components.djconnect import passive_session as passive

        base = {'contract_version': 1, 'device_id': 'djconnect-watchos-ABCDEF123456',
                'client_type': 'watchos', 'session_id': 'original-session', 'surface': 'watch_widget',
                'projection_version': 1, 'enabled': False, 'os_snapshot_cache': True,
                'locked_display': True, 'expected_grant_id': 'A' * 32}
        self.assertTrue(passive._surface_contract(base, True))
        self.assertIs(passive.capability()['watch_widget']['conditional_disable'], True)
        for changes in ({'enabled': True}, {'contract_version': True}, {'expected_grant_id': 'A' * 31},
                {'expected_grant_id': '!' * 32}, {'expected_grant_id': None},
                {'client_type': 'ios', 'surface': 'widget'}, {'client_type': 'ios', 'surface': 'live_activity'}):
            with self.subTest(changes=changes):
                self.assertFalse(passive._surface_contract({**base, **changes}, True))
        read = {key: value for key, value in base.items()
                if key not in {'enabled', 'os_snapshot_cache', 'locked_display'}}
        self.assertFalse(passive._surface_contract({**read, 'grant_id': 'A' * 32}, False))

    async def test_cross_scope_and_missing_locked_consent_fail_before_live_owner_lookup(self):
        from tests.test_http_voice_helpers import install_http_stubs
        install_http_stubs()
        from custom_components.djconnect import passive_session
        base = {'contract_version':1,'device_id':'djconnect-watchos-ABCDEF123456',
                'client_type':'watchos','session_id':'original-session','surface':'watch_widget',
                'projection_version':1,'grant_id':'synthetic-not-live'}
        for changed in [{'client_type':'ios'},{'client_type':'macos'}, {'surface':'widget'},
                        {'surface':'live_activity'}, {'projection_version':3}]:
            _, code = await passive_session.handle(SimpleNamespace(), {**base,**changed})
            self.assertEqual(code, 400)
        capability = passive_session.capability()
        self.assertEqual(capability['watch_widget']['scope'], 'paired_watch_widget_v1')
        self.assertEqual(capability['watch_widget']['client_type'], 'watchos')
        self.assertIs(capability['watch_replication'], False)
