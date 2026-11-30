"""Isolated ordinary Watch pairing and out-of-order passive disable requests."""
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy

import passive_progress_lab

_original = passive_progress_lab.run


async def qualify(**context):
    from custom_components.djconnect.passive_session import BASE, capability

    client = context['client']
    headers = context['watch_headers']
    base = {**context['watch_identity'], 'contract_version': 1, 'session_id': context['sid'],
            'surface': 'watch_widget', 'projection_version': 1}
    consent = {**base, 'enabled': True, 'os_snapshot_cache': True, 'locked_display': True}

    async def request(path, body, expected=200, auth=None):
        response = await client.post(BASE + '/' + path, json=body, headers=headers if auth is None else auth)
        assert response.status == expected, (path, response.status)
        assert response.headers['Cache-Control'] == 'no-store'
        return await response.json()

    assert capability()['watch_widget']['conditional_disable'] is True
    no_effect = {'success': True, 'contract_version': 1, 'state': 'disabled'}
    effects_before = len(context['calls'])
    first = await request('authorize', consent)
    latest = await request('authorize', consent)
    assert first['grant_id'] != latest['grant_id']
    delayed_off = {**consent, 'enabled': False, 'expected_grant_id': first['grant_id']}
    for _ in range(2):
        assert await request('authorize', delayed_off) == no_effect
    await request('read', {**base, 'grant_id': first['grant_id']}, 403)
    newest_read = {**base, 'grant_id': latest['grant_id']}
    successor = await request('read', newest_read)
    assert successor['grant_id'] == latest['grant_id']
    assert successor['passive_session']['generation'] == latest['passive_session']['generation']

    latest_off = {**delayed_off, 'expected_grant_id': latest['grant_id']}
    await request('authorize', latest_off, 401, {})
    assert (await request('read', newest_read))['grant_id'] == latest['grant_id']
    for _ in range(2):
        assert await request('authorize', latest_off) == no_effect
    await request('read', newest_read, 403)
    assert len(context['calls']) == effects_before

    await _original(**context)
    proof = {'schema_version': 1, 'classification': 'ACTUAL_ISOLATED_HA_WATCH_FOREGROUND_SOURCE_ONLY',
        'cases': ['ordinary_watch_pair_supports_negotiated_conditional_disable',
                  'repeated_retired_off_leaves_successor_on', 'wrong_or_missing_pair_has_no_effect',
                  'exact_current_off_is_idempotent', 'no_provider_effect_from_conditional_disable'],
        'source_pins': context['source_hashes'], 'runtime_harness_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
        'native_widget_background_or_physical_acceptance': 'NOT_RUN'}
    (context['output'] / 'watch-conditional-disable-actual-ha.json').write_text(json.dumps(proof, indent=2) + '\n')
    print('WATCH_CONDITIONAL_DISABLE_ACTUAL_HA_PASS', len(proof['cases']), flush=True)


if __name__ == '__main__':
    passive_progress_lab.run = qualify
    os.environ['DJC_PASSIVE_PROGRESS_PROBE'] = '1'
    runpy.run_path(str(Path(__file__).with_name('verify_session_artwork_http.py')), run_name='__main__')
