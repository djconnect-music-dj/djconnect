"""Read-only validation of one independently pinned private GitHub rebuild.

A matching report proves reproducibility only. Approval of the operational
deployment and job-specific signing custody are checked separately.
"""
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
import json
from zipfile import ZipFile

from scripts.runner.verify_apple_controller_archive import (
    ARCHIVE, REGISTRY_ID, REVISION, digest, require, verify, verify_snapshot,
)


@dataclass(frozen=True)
class ReviewPin:
    revision: str
    run: int
    job: int
    workflow: int
    workflow_sha256: str
    verifier_sha256: str
    artifact: int
    archive_sha256: str


REVIEW = ReviewPin(
    revision="a97e6c7c5a4bdc8382157b36c577365fb7526d3a",
    run=49248642693,
    job=151512828962,
    workflow=453227682,
    workflow_sha256="169620a2498f6900ebb1c6106c9900285b56000e6183947a94db6d5cc79832e1",
    verifier_sha256="307d4eb83b73f645a5526038da039d8765830d8640a4852d9794022556cad973",
    artifact=16731594580,
    archive_sha256="dd9208735d7bf7843a3877882fd9ab89831b35c4517a61e5a8dcd7a70a8351dd",
)
BRANCH = "codex/independent-ipad-controller-review"
PATH = ".github/workflows/review-controller.yml"
STEPS = ["Set up job", "Fetch and authenticate the pinned public verifier",
         "Rebuild without executing private or controller code",
         "Retain the redacted comparison only", "Complete job"]


def check_run(run, job, workflow):
    p = REVIEW
    require(run["repository"]["id"] == run["head_repository"]["id"] == REGISTRY_ID
            and run["repository"]["private"] is True and run["id"] == p.run
            and run["head_sha"] == p.revision and run["head_branch"] == BRANCH
            and run["event"] == "push" and run["run_attempt"] == 1
            and run["workflow_id"] == p.workflow and run["path"] == PATH
            and run["status"] == "completed" and run["conclusion"] == "success")
    require(digest(workflow) == p.workflow_sha256 and p.verifier_sha256.encode() in workflow)
    require(job["id"] == p.job and job["run_id"] == p.run and job["run_attempt"] == 1
            and job["head_sha"] == p.revision and job["name"] == "verify"
            and job["status"] == "completed" and job["conclusion"] == "success"
            and job["runner_group_name"] == "GitHub Actions" and job["labels"] == ["ubuntu-latest"]
            and [step["name"] for step in job["steps"]] == STEPS
            and all(step["conclusion"] == "success" for step in job["steps"]))


def check_artifact(meta, now):
    p = REVIEW
    run = meta["workflow_run"]
    require(meta["id"] == p.artifact and meta["expired"] is False
            and meta["name"] == f"apple-controller-comparison-{p.run}-1"
            and meta["digest"] == "sha256:" + p.archive_sha256
            and 0 < meta["size_in_bytes"] <= 16384
            and run["id"] == p.run and run["head_sha"] == p.revision
            and run["head_branch"] == BRANCH
            and run["repository_id"] == run["head_repository_id"] == REGISTRY_ID)
    start, end = [datetime.fromisoformat(meta[k].replace("Z", "+00:00"))
                  for k in ("created_at", "expires_at")]
    require(start <= now < end)


def read_report(data, meta, expected):
    require(len(data) == meta["size_in_bytes"] and digest(data) == REVIEW.archive_sha256)
    with ZipFile(BytesIO(data)) as archive:
        require(archive.namelist() == ["controller-rebuild.json"]
                and archive.infolist()[0].file_size <= 4096)
        payload = archive.read("controller-rebuild.json")
    require(expected["activation_authorized"] is False and expected["draft_read_by_job"] is False
            and expected["revision"] == REVISION and expected["archive_sha256"] == ARCHIVE[3]
            and expected["byte_identical"] is True)
    require(payload == (json.dumps(expected, sort_keys=True) + "\n").encode())


def check_hosted(get, download_asset, download_artifact, git, head,
                 clock=lambda: datetime.now(timezone.utc)):
    """Use authenticated private registry readers. No dispatch or write capability."""
    p = REVIEW
    base = f"/actions/runs/{p.run}"

    def fresh():
        run = get(base)
        jobs = get(base + "/attempts/1/jobs")
        require(jobs["total_count"] == 1)
        job, = jobs["jobs"]
        file = get("/contents/" + PATH + "?ref=" + p.revision)
        require(file["encoding"] == "base64" and file["path"] == PATH)
        check_run(run, job, base64.b64decode(file["content"].replace("\n", ""), validate=True))
        items = get(base + "/artifacts")
        require(items["total_count"] == 1)
        item, = items["artifacts"]
        check_artifact(item, clock())
        return item

    before = fresh()
    data = download_artifact(p.artifact)
    snapshot = verify_snapshot(get, git, head)
    read_report(data, before, snapshot)
    draft = verify(get, download_asset, git, head)
    require(draft["archive_sha256"] == snapshot["archive_sha256"])
    after = fresh()
    require(before["size_in_bytes"] == after["size_in_bytes"] and head() == REVISION)
    return snapshot


def verify_from_github():
    """Run on a separate reader with a job-provided private registry read token."""
    import os
    from pathlib import Path
    import subprocess
    import tempfile

    from scripts.runner.verify_apple_controller_archive import BRANCH as controller_branch
    from scripts.runner.verify_apple_controller_archive import REGISTRY

    require(bool(os.environ.get("GH_TOKEN")))
    with tempfile.TemporaryDirectory() as work:
        env = {"PATH": os.environ["PATH"], "HOME": work, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_TERMINAL_PROMPT": "0"}

        def git(*args):
            return subprocess.check_output(["git", *args], env=env, cwd=work,
                                           stderr=subprocess.DEVNULL, timeout=90)

        def api(path, binary=False):
            args = ["gh", "api", "--hostname", "github.com", "repos/" + REGISTRY + path]
            if binary:
                args.extend(["-H", "Accept: application/octet-stream"])
            return subprocess.check_output(args, cwd=work, stderr=subprocess.DEVNULL,
                                           env={**env, "GH_TOKEN": os.environ["GH_TOKEN"]}, timeout=30)

        url = "https://github.com/djconnect-music-dj/djconnect-app.git"
        ref = "refs/heads/" + controller_branch

        def head():
            fields = git("ls-remote", "--refs", url, ref).decode().split()
            require(len(fields) == 2 and fields[1] == ref)
            return fields[0]

        git("init", "--bare", "--quiet")
        git("fetch", "--no-tags", "--depth=1", url, ref)
        require(git("rev-parse", "FETCH_HEAD").decode().strip() == REVISION)
        require(digest(Path(__file__).with_name("verify_apple_controller_archive.py").read_bytes())
                == REVIEW.verifier_sha256)
        return check_hosted(lambda path: json.loads(api(path)),
                            lambda i: api(f"/releases/assets/{i}", True),
                            lambda i: api(f"/actions/artifacts/{i}/zip"), git, head)


if __name__ == "__main__":
    try:
        evidence = verify_from_github()
    except Exception:
        raise SystemExit("Apple controller evidence unavailable") from None
    print(json.dumps(evidence, sort_keys=True))
