"""Independent, read-only qualification preflight; never a release attestation."""
import argparse
import json
import re
import subprocess
import sys

CORE = "djconnect-music-dj/djconnect"
RELAY = "djconnect-music-dj/djconnect-api"
CORE_ID = 1258575431
RELAY_ID = 1275206655
FINAL_PATH = ".github/workflows/post-merge-release-evidence.yml"
FINAL_JOB = "reconcile / Reconcile release evidence"
FINAL_STEPS = (
    "Require exact policy snapshot revision",
    "Read back merge provenance and exact-SHA evidence",
    "Publish exact-main-SHA reconciliation status",
    "Upload immutable reconciliation evidence",
)


class Denied(ValueError):
    """Fixed diagnostic only; remote failure content is not returned."""


def need(condition, reason):
    if not condition:
        raise Denied(reason)


def protected_main(gh, repo, repo_id, sha):
    row = gh(f"/repos/{repo}")
    need(row.get("id") == repo_id and row.get("full_name") == repo
         and row.get("default_branch") == "main", "repository_identity_unverified")
    ref = gh(f"/repos/{repo}/branches/main")
    need(ref.get("protected") is True and ref.get("name") == "main"
         and (ref.get("commit") or {}).get("sha") == sha, "source_not_current_protected_main")


def verify(gh, *, core, relay, tree, final_id, final_attempt):
    need(all(type(v) is str and re.fullmatch(r"[a-f0-9]{40}",v) and set(v)!={"0"}
             for v in (core,relay,tree)), "immutable_source_identity_required")
    need(all(type(v) is str and re.fullmatch(r"[1-9][0-9]{0,15}",v)
             for v in (final_id,final_attempt)), "immutable_final_run_identity_required")
    protected_main(gh,CORE,CORE_ID,core)
    protected_main(gh,RELAY,RELAY_ID,relay)
    root = f"/repos/{RELAY}"
    source = gh(f"{root}/git/commits/{relay}")
    need(source.get("sha") == relay and (source.get("tree") or {}).get("sha") == tree,
         "relay_tree_mismatch")
    workflow = gh(f"{root}/actions/workflows/{FINAL_PATH.rsplit('/',1)[1]}")
    path = f"{root}/actions/runs/{final_id}/attempts/{final_attempt}"
    final = gh(path)
    workflow_id = workflow.get("id")
    need(type(workflow_id) is int and workflow_id > 0 and workflow.get("path") == FINAL_PATH
         and (final.get("id"), final.get("run_attempt"), final.get("workflow_id"), final.get("head_sha")) ==
         (int(final_id), int(final_attempt), workflow_id, relay)
         and (final.get("path"),final.get("head_branch"),final.get("event"),final.get("status"),final.get("conclusion")) ==
         (FINAL_PATH,"main","workflow_run","completed","success")
         and (final.get("head_repository") or {}).get("id") == RELAY_ID, "exact_relay_final_unverified")
    page = gh(path+"/jobs?per_page=30")
    rows = page.get("jobs")
    need(page.get("total_count") == 1 and type(rows) is list and len(rows) == 1
         and type(rows[0]) is dict, "relay_final_job_unverified")
    job = rows[0]
    steps = job.get("steps")
    need((job.get("name"),job.get("head_sha"),job.get("run_id"),job.get("run_attempt"),
          job.get("status"),job.get("conclusion")) ==
         (FINAL_JOB,relay,int(final_id),int(final_attempt),"completed","success")
         and type(steps) is list and all(type(step) is dict for step in steps)
         and all([(step.get("status"),step.get("conclusion"))
                  for step in steps if step.get("name")==key] == [("completed","success")]
                 for key in FINAL_STEPS), "relay_final_job_unverified")
    protected_main(gh,CORE,CORE_ID,core)
    protected_main(gh,RELAY,RELAY_ID,relay)
    return {"kind":"independent_relay_source_preflight_v1","core_source":core,
            "relay_source":relay,"relay_tree":tree,"final_run_id":final_id,"final_run_attempt":final_attempt,
            "runtime_qualified":False,"activation_allowed":False}


def read_gh(route):
    try:
        result = subprocess.run(["gh","api","--hostname","github.com","--method","GET",route],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=15)
        need(0 < len(result.stdout) <= 1_048_576,"protected_readback_unavailable")
        payload = json.loads(result.stdout)
        need(type(payload) is dict,"protected_readback_unavailable")
        return payload
    except (OSError,ValueError,subprocess.SubprocessError):
        raise Denied("protected_readback_unavailable") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core","relay","tree","final-id","final-attempt"):
        parser.add_argument("--"+name,required=True)
    try:
        print(json.dumps(verify(read_gh,**vars(parser.parse_args())),sort_keys=True))
    except (Denied,TypeError,AttributeError,KeyError):
        print("Independent Relay source verification blocked.",file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
