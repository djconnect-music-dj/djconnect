"""Independently reconstruct the reviewed controller without running its code.

Run on the private registry's hosted runner. Only its read-only GitHub token
is used, and only for the fixed registry. No install or release credentials.
"""
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZIP_STORED, ZipFile, ZipInfo

REGISTRY = "djconnect-music-dj/djconnect-apple-internal-artifacts"
REGISTRY_ID = 1444773078
DRAFT = 481281567
BRANCH = "project-release-controller"
REVISION = "5f5d0db494fe5f57b148b0075b0480491ee85139"
TREE = "d7d986a8c455d65c6ceeba75b2cbb24e09674139"
WORKFLOW = "a02475dda521178aef1ee2eb8216316a94d8197a"
RECIPE = "8ebe987fad1b60529997c48ec425ba2cf61d7dc782fab5e04c6dbfee29109563"
ADAPTER = "apple_project_controller_custody.py"
ADAPTER_HASH = "c08d6d1cbd078fa4a315b76341b6ef72b8e74c55c85457e11b658f6e78e48b8b"
SOURCES = (878534205, "DJConnect-iPad-40595-review.zip", 71689,
           "f4635ae205301623993ee3eff8924f5c04393ec9a3cd26ab0e5e03de8764a408")
ARCHIVE = (878534512, "controller.review.pyz", 210521,
           "79555db394ff03fd34ed894aa14e679754b84688df529b1f7264d49971658796")


def require(ok):
    if not ok:
        raise ValueError("Controller review mismatch")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_registry(get):
    root = get("")
    require(root["id"] == REGISTRY_ID and root["private"] is True
            and root["full_name"] == REGISTRY)
    release = get(f"/releases/{DRAFT}")
    require(release["id"] == DRAFT and release["draft"] is True
            and release["tag_name"] == "review-ipad-40595-controller-5f5d0db4"
            and len(release["assets"]) == 2)
    for ident, name, size, sha in (SOURCES, ARCHIVE):
        matches = [a for a in release["assets"] if a["id"] == ident]
        require(len(matches) == 1 and matches[0]["name"] == name
                and matches[0]["size"] == size and matches[0]["state"] == "uploaded"
                and matches[0]["digest"] == "sha256:" + sha)


def checked_bytes(data, spec):
    require(len(data) == spec[2] and digest(data) == spec[3])
    return data


def rebuild(git, sources):
    require(git("rev-parse", REVISION + "^{tree}").decode().strip() == TREE)
    workflow = REVISION + ":.github/workflows/apple-project-release-controller.yml"
    require(git("rev-parse", workflow).decode().strip() == WORKFLOW)
    recipe = git("show", REVISION + ":Tools/release/build_apple_project_controller.py")
    require(digest(recipe) == RECIPE)
    # Read the two literal constants. Never import or execute the packaging script.
    constants = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(recipe).body
                 if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                 and n.targets[0].id in ("MODULES", "ENTRY")}
    modules = constants["MODULES"]
    require(type(modules) is tuple and len(set(modules)) == len(modules)
            and all(name.isidentifier() for name in modules))
    with ZipFile(io.BytesIO(checked_bytes(sources, SOURCES))) as review:
        require(review.namelist().count(ADAPTER) == 1)
        adapter = review.read(ADAPTER)
        require(digest(adapter) == ADAPTER_HASH)
    out = io.BytesIO()
    with ZipFile(out, "w", compression=ZIP_STORED) as rebuilt:
        def add(name, data):
            entry = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100444 << 16
            rebuilt.writestr(entry, data)

        add("__main__.py", constants["ENTRY"])
        for name in modules:
            add(name + ".py", git("show", REVISION + ":Tools/release/" + name + ".py"))
        add(ADAPTER, adapter)
    return checked_bytes(out.getvalue(), ARCHIVE)


def verify(get, download, git, head):
    require(head() == REVISION)
    check_registry(get)
    expected = rebuild(git, download(SOURCES[0]))
    require(expected == checked_bytes(download(ARCHIVE[0]), ARCHIVE))
    check_registry(get)
    require(head() == REVISION)
    return {"schema": 1, "kind": "apple_controller_rebuild", "revision": REVISION,
            "tree": TREE, "workflow_blob": WORKFLOW, "archive_sha256": digest(expected),
            "adapter_sha256": ADAPTER_HASH, "sources_sha256": SOURCES[3],
            "byte_identical": True, "activation_authorized": False}


def main():
    require(os.environ.get("GITHUB_REPOSITORY") == REGISTRY
            and os.environ.get("GITHUB_REPOSITORY_ID") == str(REGISTRY_ID)
            and os.environ.get("GITHUB_EVENT_NAME") == "push")
    with tempfile.TemporaryDirectory() as work:
        env = {"PATH": os.environ["PATH"], "HOME": work, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_TERMINAL_PROMPT": "0"}

        def git(*args):
            return subprocess.check_output(["git", *args], env=env, cwd=work,
                                           stderr=subprocess.DEVNULL, timeout=90)

        def api(path, binary=False):
            accept = "application/octet-stream" if binary else "application/vnd.github+json"
            return subprocess.check_output(
                ["gh", "api", "--hostname", "github.com", "repositories/" + str(REGISTRY_ID) + path,
                 "-H", "Accept: " + accept], cwd=work, stderr=subprocess.DEVNULL,
                env={**env, "GH_TOKEN": os.environ["GH_TOKEN"]}, timeout=30)

        url = "https://github.com/djconnect-music-dj/djconnect-app.git"
        ref = "refs/heads/" + BRANCH

        def head():
            fields = git("ls-remote", "--refs", url, ref).decode().split()
            require(len(fields) == 2 and fields[1] == ref)
            return fields[0]

        git("init", "--bare", "--quiet")
        git("fetch", "--no-tags", "--depth=1", url, ref)
        require(git("rev-parse", "FETCH_HEAD").decode().strip() == REVISION)
        report = verify(lambda path: json.loads(api(path)),
                        lambda ident: api(f"/releases/assets/{ident}", True), git, head)
        with Path("controller-rebuild.json").open("x", encoding="utf-8") as output:
            json.dump(report, output, sort_keys=True)
            output.write("\n")


if __name__ == "__main__":
    main()
