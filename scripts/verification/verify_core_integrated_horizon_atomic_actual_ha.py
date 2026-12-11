import asyncio
from unittest.mock import patch
import verify_horizon_queue_lease_actual_ha as lab
from custom_components.djconnect.const import API_SESSION_BROADCAST

class Trace(lab.QueueForecastLab):
    async def qualify(self, client, identity, headers):
        result = await super().qualify(client, identity, headers)
        await self.start(locale='nl')
        await self.step(1)
        self.raw = self.raw_track(1)
        self.raw['progress_ms'] = 270000
        self.raw['device']['name'] = 'Sonos fixture'
        self.integration.backend_cache.clear()
        observed = self.observer._spotify_sessions['profile-a']
        await self.observer._async_poll_spotify(observed)
        await self.settle_art()
        active = await self.manager.async_get_active('profile-a')
        broadcast = active.broadcast

        async def card():
            response = await client.get(API_SESSION_BROADCAST.format(session_id=active.session_id),
                params=identity, headers=headers)
            assert response.status == 200, await response.text()
            return title((await response.json())['snapshot'])

        def title(frame):
            value = frame['horizon_moment']
            return value['track']['title'] if value else None

        before = await card()
        assert before == 'Queue fixture 1', before
        events = []
        await self.manager.async_subscribe(owner_profile_id='profile-a', session_id=active.session_id,
                                           callback=events.append)
        clock = self.manager._playback_progress_clocks['profile-a']
        progress = []
        calls = self.calls

        async def tick():
            clock.anchor_monotonic -= 1
            assert await self.manager.async_advance_playback_progress(owner_profile_id='profile-a',
                                                                     session_id=active.session_id)
            event = events[-1]
            assert event['event_type'] == 'playback_progress'
            return title(event['payload']), await card()

        for _ in range(5):
            progress.append(await tick())
        assert all(pair == (before, before) for pair in progress) and self.calls == calls, progress
        events.clear()
        self.queue_flavour = 'New qualified queue'
        self.integration.backend_cache.clear()
        await self.observer._async_poll_spotify(observed)
        await self.settle_art()
        after = await card()
        frames = [(e['event_type'], title(e['payload'])) for e in events]
        assert after == 'New qualified queue 1' and frames and all(value in (before, after) for _, value in frames), frames
        assert ('playback_changed', after) in frames and ('forecast_changed', after) in frames, frames

        # The 30s provider lease is not renewed by progress or HTTP reads.
        with patch.object(broadcast.forecast, 'clock', return_value=broadcast.forecast._queue['deadline']):
            assert await card() is None and await tick() == (None, None)
        with patch.object(broadcast.forecast, '_queue_authority', return_value=False):
            assert await card() is None and await tick() == (None, None)
        self.queue_order = []
        self.integration.backend_cache.clear()
        events.clear()
        await self.observer._async_poll_spotify(observed)
        await self.settle_art()
        assert await card() is None
        assert ('playback_changed', None) in [(e['event_type'], title(e['payload'])) for e in events]
        result['atomic_queue_regression'] = {
            'snapshot_before': before, 'snapshot_after': after,
            'frames': frames, 'blank_frames': 0, 'progress_snapshot_agreement': progress,
            'progress_provider_calls': 0, 'stale_revoked_empty_clear': True,
            'external_boundary': 'Synthetic Spotify and output label; real paired HA HTTP, observer and Runtime',
        }
        return result

lab.forecast_lab.ForecastLab = Trace
asyncio.run(lab.harness.main())
