"""Replay the predecessor's recorded, isolated synthetic HA qualification."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

SOURCE = "aec9fe2b44496f0d7ccc4d59ace5586eb3be5702"
PLAN = "docs/verification/core-4125-switchbot-profile-matrix-20261211.json"
IMAGE_PREFIX = "ghcr.io/home-assistant/home-assistant@"
IMAGES = {
    "sha256:6785d1eca68747a524c156faae1b139ed415c07357386ae6fe17291986e59e82",
    "sha256:1b64d38f38d922bf9d59336451fd6453e1d614f934456af4ee3d2a51061be3a4",
}
ENVIRONMENT = {"DJC_ARTWORK_SKIP_BROWSER", "DJC_PASSIVE_PRODUCT_MANIFEST", "DJC_MOMENTS_PI", "DJC_PI_WSS_PROBE"}
source, evidence = (Path(arg).resolve() for arg in sys.argv[1:3])
shard = int(sys.argv[3])
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip() == SOURCE
evidence.mkdir(parents=True, exist_ok=True)


def file_digest(path):
    return sha256(path.read_bytes()).hexdigest()


def pins():
    return {p.relative_to(source).as_posix(): file_digest(p)
            for p in sorted((source / "custom_components/djconnect").rglob("*")) if p.is_file()}


def now():
    return datetime.now(timezone.utc).isoformat()


def write(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


base = json.loads((source / PLAN).read_bytes())
cases = base["results"] + base["additional_executions"]
extra = {**cases[48], "harness": "scripts/verification/verify_switchbot_profile_options_actual_ha.py"}
cases += [extra]
current_pins = pins()
assert set(current_pins) == set(base["source_pins"])
rows = []
for i in range(shard, len(cases), 4):
    row = cases[i]
    image = row["image"]
    harness = row["harness"]
    assert image in IMAGES and (source / harness).is_file() and harness.startswith("scripts/verification/")
    reference = IMAGE_PREFIX + image
    if not any(r["image"] == image for r in rows):
        subprocess.run(["docker", "pull", reference], check=True, timeout=360)
    name = f"case-{i:02}-{Path(harness).stem}"
    report = evidence / name
    report.mkdir()
    extras = []
    for position, part in enumerate(row["command"][:-1]):
        if part == "-e" and row["command"][position + 1].split("=")[0] in ENVIRONMENT:
            extras += ["-e", row["command"][position + 1]]
    start = now()
    with tempfile.TemporaryDirectory(prefix="switchbot-qual-") as temporary:
        lab = Path(temporary)
        if "DJC_PASSIVE_PRODUCT_MANIFEST=/lab/exact-candidate-product-manifest.json" in extras:
            write(lab / "exact-candidate-product-manifest.json", current_pins)
        common = ["docker", "run", "--rm", "--pull", "never", "--user", f"{os.getuid()}:{os.getgid()}",
                  "--network", "none", "--read-only",
                  "--memory", "1g", "--cpus", "1", "--pids-limit", "256", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m",
                  "--entrypoint", "python", "-e", "DJC_SOURCE_ROOT=/candidate", "-e", "DJC_LAB_ROOT=/lab",
                  "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "TMPDIR=/lab", *extras]
        mounts = ["--mount", f"type=bind,source={source},target=/candidate,readonly",
                  "--mount", f"type=bind,source={lab},target=/lab"]
        log = evidence / f"{i:02}.log"
        with log.open("wb") as handle:
            try:
                code = subprocess.run(common + mounts + [reference, f"/candidate/{harness}"], stdout=handle,
                                      stderr=subprocess.STDOUT, timeout=160).returncode
            except subprocess.TimeoutExpired:
                code = 124
        raw = {}
        for filename in row["raw_receipt_sha256"]:
            if (lab / filename).is_file():
                destination = report / filename
                destination.write_bytes((lab / filename).read_bytes())
                raw[filename] = file_digest(destination)
        if code == 0 and set(raw) != set(row["raw_receipt_sha256"]):
            code = 1
    rows.append(dict(index=i, harness=harness, image=image, output=name, exit_code=code, start_at=start,
                     finished_at=now(), harness_sha256=file_digest(source / harness), log_sha256=file_digest(log),
                     raw_receipt_sha256=raw, command=common + ["--mount", "type=bind,source=<candidate>,target=/candidate,readonly",
                         "--mount", "type=bind,source=<isolated-lab>,target=/lab", reference, f"/candidate/{harness}"]))
    write(evidence / "proof.json", dict(commit=SOURCE, source_pins=current_pins, unchanged=pins() == current_pins, rows=rows))
    print(i, harness, code, flush=True)
assert all(row["exit_code"] == 0 for row in rows) and pins() == current_pins
