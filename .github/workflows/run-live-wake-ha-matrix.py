from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

source = Path.cwd()
template = json.loads((source / 'docs/verification/ha-dev-core-4111-ordinary-alert-lifecycle-actual-ha-matrix-20261205.json').read_bytes())
candidate = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
assert not subprocess.check_output(['git', 'status', '--porcelain'])
output_root = Path(sys.argv[1]).resolve()
output_root.mkdir(mode=0o700, exist_ok=True)
manifest = output_root / 'core-4112-product-manifest.json'
tracked = subprocess.check_output(['git', 'ls-files', '-z', 'custom_components/djconnect']).decode().split('\x00')
pins = {name: sha256((source/name).read_bytes()).hexdigest() for name in tracked if name}
baseline = template['source_pins']
assert len(pins) == 388 and len(baseline) == template['product_file_count'] == 387
assert set(pins) - set(baseline) == {'custom_components/djconnect/host_wake_ordinary_events.py'}
assert set(baseline) <= set(pins)
assert {name for name, old in baseline.items() if old != pins[name]} == {
    'custom_components/djconnect/const.py',
    'custom_components/djconnect/manifest.json',
    'custom_components/djconnect/host_wake_ordinary_role.py',
    'custom_components/djconnect/host_wake_ordinary_wire.py',
    'custom_components/djconnect/native_installation_runtime.py',
}
manifest.write_text(json.dumps(pins, indent=2) + '\n')

def digest(path):
    return sha256(path.read_bytes()).hexdigest()

def validate():
    root = source / 'custom_components/djconnect'
    actual = {str(p.relative_to(source)): digest(p) for p in root.rglob('*')
              if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc'}
    assert actual == pins and len(actual) == 388

validate()
out = Path(sys.argv[1]).resolve()
out.mkdir(mode=0o700, exist_ok=True)

def run(row):
    directory = out / row['output']
    cached = out / (row['output'] + '.result.json')
    if cached.exists():
        record = json.loads(cached.read_text())
        if record['exit_code'] == 0:
            return record
        directory.rename(directory.with_name(directory.name + '.failed-' + uuid4().hex[:8]))
    directory.mkdir(mode=0o700)
    name = 'djc-live-wake-proof-' + uuid4().hex[:16]
    args = [
        arg.replace('<candidate>', str(source)).replace('<isolated-lab>', str(directory))
        .replace('<pinned-product-manifest>', str(manifest))
        if not arg.startswith('<isolated-ha-scenario-')
        else name
        for arg in row['command']
    ]
    args = [
        'ghcr.io/home-assistant/home-assistant@' + arg if arg == row['image'] else arg
        for arg in args
    ]
    assert args[:2] == ['docker', 'run'] and args[args.index('--network') + 1] == 'none'
    assert '--read-only' in args and args[args.index('--pull') + 1] == 'never'
    assert all('<' not in arg and '>' not in arg for arg in args)
    start = datetime.now(timezone.utc).isoformat()
    timer = time.monotonic()
    log = out / row['log_filename']
    with log.open('wb') as stream:
        try:
            code = subprocess.run(args, stdout=stream, stderr=subprocess.STDOUT, timeout=220).returncode
        except subprocess.TimeoutExpired:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=25)
            code = 124
    result = {
        **row, 'started_at': start, 'finished_at': datetime.now(timezone.utc).isoformat(),
        'harness_sha256': digest(source / row['harness']), 'exit_code': code,
        'seconds': round(time.monotonic() - timer, 3), 'log_sha256': digest(log),
    }
    cached.write_text(json.dumps(result, indent=2) + '\n')
    print(row['output'], code, flush=True)
    if code and row['output'].startswith(('00-', '14-')):
        for line in log.read_text(errors='replace').splitlines()[-24:]:
            if re.match(r'^\s*File "(/candidate/|/usr/local/)|^[A-Za-z]+(?:Error|Exception):', line):
                safe = re.sub(r'(?:djci_|Bearer )[A-Za-z0-9._-]+', '[redacted]', line)
                print(safe[:360], flush=True)
    return result

with ThreadPoolExecutor(max_workers=2) as executor:
    work = {key: [executor.submit(run, row) for row in template[key]]
            for key in ('results', 'additional_executions')}
    execution = {key: [task.result() for task in tasks] for key, tasks in work.items()}
validate()
data = {
    'candidate': candidate, 'product_file_count': len(pins), 'source_pins': pins,
    'source_before_after_equal': True, **execution,
}
(out / 'matrix.json').write_text(json.dumps(data, indent=2) + '\n')
raise SystemExit(any(row['exit_code'] for rows in execution.values() for row in rows))
