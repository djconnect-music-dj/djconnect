"""Cost-free container setup evidence; never a model or catalogue grant.

No provider credentials, SDK client or model invocation enters this probe.
The consumed manual workflows remain consumed irrespective of its result.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
# Exact source snapshot for the cost-free setup probe only. This does not
# replace release manifests or qualify a packaged/deployed artifact.
PRODUCT_QUALIFICATION_MATRIX = 'docs/verification/core-4125-switchbot-profile-matrix-20261211.json'
# Test-push source changes admitted for this zero-call setup probe only.
SETUP_SOURCE_CHANGES = {
    'custom_components/djconnect/button.py': (
        'e4d3c37d880c43564e92bf8bf1ab977e1f0d77a469b4e231b11dd2a704ea6857',
        'cc72218264deed46a34d58d8f5eaed8d876d845ddf083c3313755e27fe097921',
    ),
    'custom_components/djconnect/push.py': (
        '11ab31b0a3f6e05d7bc6aa9fadeceed3d683b1c439e85882a9d3fcce171aeb13',
        '6d46c165dec461c9a91874239bc949b4f3c242e68a59550332786e0213b3eb0c',
    ),
    'custom_components/djconnect/strings.json': (
        'fdcbce5fe44cc633183c780569739dc1437da50805364ac84c0a0a6521dc3f17',
        '487a6ff65eb284525b8edb905805246779c4db607779ccf234313d16966dcbbe',
    ),
    'custom_components/djconnect/translations/de.json': (
        '366abb7e69429c6ba5949fe1d762eed42efd8f313e8372d85f2ffdffaac61636',
        '5c03000a38220009685e2168188f03bc48c9e9fe6b51c4339191a2607cb4ee54',
    ),
    'custom_components/djconnect/translations/en.json': (
        '6c3ee5654ba14e0bccf14961d71b9d045b334d4af5a36db2e0d57e04d43581d8',
        '6c5cc007bbe528b50badec5685f3c7c956b5ac0df7495b976b5f6f3989f0c5d6',
    ),
    'custom_components/djconnect/translations/es.json': (
        'd0973a93f0b16d2fa526cc8c4b8ed69a2d139ff9d3ddf2dc3e83f363526d161c',
        '684253bc30ddab9d892705c9d43a81f2a606ed9e0ab55f343853a3f2d8dc8d9f',
    ),
    'custom_components/djconnect/translations/fr.json': (
        'a5b42fed584cfe36ad1344cf82d00dadb238b10dfc01389637df3578164836e2',
        '29cbae59c8c389f37e39814db7ac892b06d8f766ce5053ebd1f83e7f43d9ba62',
    ),
    'custom_components/djconnect/translations/nl.json': (
        '5ca91e1989d7e3d39053ef13b4e03764baf7a53133747fef7d801a06efa64a99',
        'f9b9f469bb31fcd86fcc125dc546ef53e0745e1270ff206731cc994fbfd82b16',
    ),
}
PRODUCT_FILE_COUNT = 405
sys.path.insert(0, str(ROOT))
from tools.verification.run_help_catalogue_qualification_20261023 import (  # noqa: E402
    IMAGE, container_absent, product_hashes, profile_source_hashes as historical_profile_source_hashes, write_json,
)


def profile_source_hashes(source):
    # Current cost-free probe must bind the new observer actually imported by
    # the container. Keep consumed runner/profile maps byte-identical.
    hashes = historical_profile_source_hashes(source)
    for helper in ('scripts/verification/askdj_contextual_golden.py',
                   'scripts/verification/artist_public_input_receipts.py',
                   'scripts/verification/artist_answer_review_receipts.py',
                 'scripts/verification/artist_typed_receipts.py'):
        hashes[helper] = hashlib.sha256((source / helper).read_bytes()).hexdigest()
    return hashes


PROBE = r'''
import contextlib, io, json, os
from pathlib import Path
value = {'schema_version': 1, 'status': 'FAIL_SETUP_ONLY', 'phase': 'ownership',
    'owner_matches': False, 'lab_write': False, 'source_hashes': {},
    'checkpoint_initialized': False, 'model_calls': 0, 'qualification': 'NOT_QUALIFIED'}
code = 1
try:
    assert not any(k in os.environ for k in ('OPENAI_API_KEY', 'DJCONNECT_GOLDEN_OPENAI_API_KEY'))
    value['owner_matches'] = os.getuid() == Path('/lab').stat().st_uid
    assert value['owner_matches']
    with Path('/lab/synthetic-permission-probe').open('x') as f:
        f.write('synthetic-only')
    value['lab_write'] = True
    value['phase'] = 'source_import'
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        from scripts.verification.verify_ask_dj_contextual_dialogue_http import hashes
        from scripts.verification.catalogue_progress import CatalogueProgress, validate_progress
        from scripts.verification.askdj_example_catalogue_golden import cases, chain_cases, manifest_digest
    value['phase'] = 'checkpoint'
    ids = [x['id'] for x in cases() + chain_cases()]
    manifest = manifest_digest()
    CatalogueProgress(Path('/lab/costfree-progress.json'), case_ids=ids, manifest=manifest)
    progress = json.loads(Path('/lab/costfree-progress.json').read_text())
    assert validate_progress(progress, case_ids=ids, manifest=manifest)
    assert progress['sdk_attempts_reserved'] == progress['sdk_completed_responses'] == 0
    value['checkpoint_initialized'] = True
    value['source_hashes'] = hashes()
    value.update(status='PASS_SETUP_ONLY', phase='complete')
    code = 0
except BaseException:
    # No arbitrary exception text, imports' output, prompts or environment values.
    pass
print(json.dumps(value, allow_nan=False))
raise SystemExit(code)
'''


def command(source: Path, lab: Path, name: str) -> list[str]:
    return ['docker', 'run', '--rm', '-i', '--name', name,
        '--user', f'{os.getuid()}:{os.getgid()}', '--network', 'none',
        '--memory', '1g', '--cpus', '2', '--pids-limit', '256',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--entrypoint', 'python', '--workdir', '/candidate',
        '-e', 'PYTHONPATH=/candidate', '-e', 'PYTHONDONTWRITEBYTECODE=1',
        '-e', 'DJC_SOURCE_ROOT=/candidate', '-v', str(source) + ':/candidate:ro',
        '-v', str(lab) + ':/lab', IMAGE, '-c', PROBE]


def valid_probe(value, expected):
    return (type(value) is dict and set(value) == {
        'schema_version', 'status', 'phase', 'owner_matches', 'lab_write',
        'source_hashes', 'checkpoint_initialized', 'model_calls', 'qualification'}
        and type(value['schema_version']) is int and value['schema_version'] == 1
        and value['status'] == 'PASS_SETUP_ONLY' and value['phase'] == 'complete'
        and all(value[k] is True for k in ('owner_matches', 'lab_write', 'checkpoint_initialized'))
        and type(value['model_calls']) is int and value['model_calls'] == 0
        and value['qualification'] == 'NOT_QUALIFIED' and value['source_hashes'] == expected)


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate_preflight_field')
        value[key] = item
    return value


def setup_source_pins(source: Path):
    pins = json.loads((source / PRODUCT_QUALIFICATION_MATRIX).read_text(), object_pairs_hook=unique)['source_pins']
    for path, (previous, current) in SETUP_SOURCE_CHANGES.items():
        if pins.get(path) != previous:
            raise ValueError('preflight_source_or_owner_invalid')
        pins[path] = current
    return pins


def run(source: Path, directory: Path):
    source = source.resolve(strict=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    lab = directory / 'private-synthetic-lab'
    lab.mkdir(mode=0o700)
    before = product_hashes(source)
    manifest = setup_source_pins(source)
    if len(before) != PRODUCT_FILE_COUNT or before != manifest or lab.stat().st_uid != os.getuid():
        raise ValueError('preflight_source_or_owner_invalid')
    expected = profile_source_hashes(source)
    name = 'djc-help-preflight-' + secrets.token_hex(8)
    result, value, failure = None, None, None
    try:
        result = subprocess.run(command(source, lab, name), input=b'',
            capture_output=True, timeout=180, check=False)
        if len(result.stdout) > 128 * 1024:
            raise ValueError('preflight_output_oversized')
        value = json.loads(result.stdout.decode('utf-8', errors='strict'), object_pairs_hook=unique)
    except subprocess.TimeoutExpired:
        failure = 'BOUNDED_CONTAINER_TIMEOUT'
    except (OSError, ValueError):
        failure = 'CONTAINER_OR_CLOSED_RECEIPT_UNAVAILABLE'
    finally:
        absent = False
        try:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=30, check=False)
            absent = container_absent(name)
        except (OSError, subprocess.SubprocessError):
            pass
    after = product_hashes(source)
    passed = (failure is None and result is not None and result.returncode == 0
              and valid_probe(value, expected) and absent and before == after)
    receipt = {'schema_version': 1, 'status': 'PASS_SETUP_ONLY' if passed else 'FAIL_SETUP_ONLY',
        'qualification': 'NOT_QUALIFIED', 'failure': failure,
        'phase': value.get('phase') if isinstance(value, dict) and value.get('phase') in {
            'ownership', 'source_import', 'checkpoint', 'complete'} else 'UNKNOWN',
        'network': 'none', 'credentials': 'NONE', 'model_calls': 0,
        'own_container': 'VERIFIED_ABSENT' if absent else 'UNKNOWN',
        'product_hashes_before': before, 'product_hashes_after': after,
        'expected_source_hashes': expected,
        'scope': 'IMPORT_OWNERSHIP_AND_ZERO_CALL_CHECKPOINT_ONLY_NOT_PAID_ANSWERS_OR_EXECUTION_AUTHORITY'}
    write_json(directory / 'preflight.json', receipt)
    return 0 if passed else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--report-dir', type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(run(args.source_root, args.report_dir))
