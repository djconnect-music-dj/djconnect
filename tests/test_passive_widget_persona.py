"""Real settings acceptance and widget consent, without device or provider I/O."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

from tests import test_profile_dj_settings_runtime as fixture


class WidgetPersonaTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.ProfileSettingsRuntimeTests.asyncSetUp
    asyncTearDown = fixture.ProfileSettingsRuntimeTests.asyncTearDown
    expected = fixture.ProfileSettingsRuntimeTests.expected
    choose = fixture.ProfileSettingsRuntimeTests.choose

    def authorize(self, active):
        from custom_components.djconnect.passive_session import _authorize_surface_grant
        grant, error = _authorize_surface_grant(
            active.broadcast.passive_grants, ('entry', 'widget'),
            dict(surface='widget', projection_version=4, enabled=True, os_snapshot_cache=True,
                 locked_display=False, retained_latest=True), SimpleNamespace(entry_id='entry'),
            lambda: True, lambda code, status: (code, status))
        self.assertIsNone(error)
        return grant

    async def test_only_opted_in_current_widget_gets_public_label(self):
        from custom_components.djconnect.passive_session import projection
        await self.choose({'persona': 'radio_dj'})
        active = self.manager.current_active('owner')
        grant = self.authorize(active)
        frame = projection(active, grant)
        private = active.broadcast.state.dj_moments[-1]
        item = frame['latest_contribution']
        self.assertIsNotNone(item, frame['latest_contribution_status'])
        self.assertTrue(item['text'].startswith('Radio DJ · '))
        self.assertNotIn(private.content, str(frame))
        self.assertNotIn(private.moment_id, str(frame))
        self.assertIsNone(frame['contribution'])
        self.assertFalse(item['rights']['external_relay'])
        self.assertFalse(item['rights']['watch_replication'])
        self.assertEqual(item, projection(active, grant)['latest_contribution'])
        for surface in ('widget', 'live_activity'):
            other = projection(active, replace(grant, surface=surface, projection_version=3))
            self.assertNotIn('latest_contribution', other)
            self.assertIsNone(other['contribution'])
        self.assertIsNone(projection(active, replace(grant))['latest_contribution'])
        self.assertIsNone(projection(replace(active, settings_revision=99), grant)['latest_contribution'])
        active.broadcast.passive_grants.clear()
        self.assertIsNone(projection(active, grant)['latest_contribution'])

    async def test_music_only_suppresses_label(self):
        from custom_components.djconnect.passive_session import projection
        await self.choose({'persona': 'festival_dj', 'presence': 'music_only'})
        active = self.manager.current_active('owner')
        self.assertIsNone(projection(active, self.authorize(active))['latest_contribution'])

    async def test_other_private_confirmations_remain_private(self):
        from custom_components.djconnect.passive_session import projection
        await self.choose({'mood': 'party'})
        active = self.manager.current_active('owner')
        self.assertIsNone(projection(active, self.authorize(active))['latest_contribution'])
