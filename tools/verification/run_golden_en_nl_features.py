"""Run the EN/NL functional addendum in isolated HA; spends zero model/provider calls."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.verification.golden_en_nl_features import HTTP_CASES, LOCALES, REGRESSIONS, findings  # noqa: E402
from tests.ask_dj_e2e_contract import load_cases, materialize_case  # noqa: E402

IMAGE = 'ghcr.io/home-assistant/home-assistant@sha256:1b64d38f38d922bf9d59336451fd6453e1d614f934456af4ee3d2a51061be3a4'


def source_pins():
    names = subprocess.check_output(['git', 'ls-files', '-z', 'custom_components/djconnect',
        'scripts/verification', 'tools/verification/run_golden_en_nl_features.py', 'tests',
        'examples/ask_dj_e2e_cases.json'], cwd=ROOT).split(b'\0')
    # Include this addendum when running before its first commit too.
    paths = {ROOT / n.decode() for n in names if n}
    paths.update((ROOT / 'scripts/verification/golden_en_nl_features.py', Path(__file__).resolve()))
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True, help='New external evidence directory')
    args = parser.parse_args()
    output = args.output.resolve()
    if output.is_relative_to(ROOT):
        parser.error('Evidence must be outside the source checkout')
    output.mkdir(parents=True, exist_ok=False)
    before = source_pins()
    cases = load_cases(ROOT / 'examples/ask_dj_e2e_cases.json')
    distinct_prompts = len({
        ' '.join(materialize_case(case)['request']['text'].casefold().strip(' .!?').split())
        for case in cases
    })

    def run(job):
        harness, locale = job
        folder = output / (harness + '--' + locale)
        folder.mkdir()
        name = 'djc-en-nl-' + os.urandom(8).hex()
        cmd = ['docker', 'run', '--rm', '--name', name, '--user', f'{os.getuid()}:{os.getgid()}',
            '--network', 'none', '--read-only',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp:rw',
            '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'DJC_SOURCE_ROOT=/candidate',
            '-e', 'DJC_LAB_ROOT=/lab', '-e', 'PYTHONPATH=/candidate:/candidate/scripts/verification',
            '-e', 'DJC_GOLDEN_LOCALE=' + locale, '-v', str(ROOT) + ':/candidate:ro',
            '-v', str(folder) + ':/lab:rw', '-w', '/candidate', '--entrypoint', 'python', IMAGE]
        args = (['-m', 'unittest', *REGRESSIONS] if harness == 'recent_regressions'
                else ['/candidate/scripts/verification/' + harness + '.py'])
        errors = []
        try:
            with (folder / 'run.log').open('w') as log:
                result = subprocess.run(cmd + args, stdout=log, stderr=subprocess.STDOUT, timeout=360)
            if result.returncode:
                errors.append('process_failed:' + str(result.returncode))
            if harness == 'verify_native_voice_actual_ha':
                receipt_path = folder / 'native-voice-actual-ha.json'
                if receipt_path.is_file():
                    native = json.loads(receipt_path.read_text())
                    extension = native.get('extension', {})
                    scenarios = {item['scenario']: item['status'] for item in extension.get('requests', [])}
                    for scenario in (
                        'actual_ha_developer_text_service_lists_playlists_without_session_or_audio',
                        'actual_native_public_artist_answer_opens_spoken_followup',
                    ):
                        if scenarios.get(scenario) != 'PASS':
                            errors.append('missing_or_failed:' + scenario)
                    if (native.get('source_unchanged') is not True
                            or extension.get('actual_ha_conversation_entity') is not True
                            or extension.get('real_provider_calls') != 0):
                        errors.append('unexpected_native_qualification_scope')
                else:
                    errors.append('receipt_missing')
            elif harness != 'recent_regressions':
                receipt_path = folder / 'http-producer-receipt.json'
                if receipt_path.is_file():
                    errors.extend(findings(harness, locale, json.loads(receipt_path.read_text())))
                else:
                    errors.append('receipt_missing')
        except (subprocess.TimeoutExpired, ValueError) as exc:
            errors.append(type(exc).__name__)
        finally:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=30, check=False)
        return {'harness': harness, 'language': locale, 'findings': errors,
                'status': 'FAIL' if errors else 'PASS'}

    jobs = [(h, locale) for h in HTTP_CASES for locale in LOCALES]
    jobs.append(('verify_native_voice_actual_ha', 'en,nl'))
    jobs.append(('recent_regressions', 'en,nl'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, jobs))
    stable = before == source_pins()
    report = {'suite': 'golden_en_nl_functional_addendum_v1', 'languages': list(LOCALES),
        'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'source_pins': before, 'source_unchanged': stable, 'results': results,
        'single_turn_cases': len(cases), 'distinct_single_turn_prompts': distinct_prompts,
        'status': 'PASS' if stable and distinct_prompts >= 100 and all(r['status'] == 'PASS' for r in results) else 'FAIL',
        'real_model_provider_calls': 0, 'installed_native_audible_apns': 'NOT_RUN',
        'real_answer_quality': 'NOT_QUALIFIED_BY_SYNTHETIC_TRANSPORTS',
        'original_full_manifest_qualified': False}
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({k: report[k] for k in ('suite', 'status', 'languages', 'results',
                                           'single_turn_cases', 'distinct_single_turn_prompts')}))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
