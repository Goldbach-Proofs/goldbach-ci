"""Master-only, one registered PR per job. Never execute a PR's build files."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import httpx2

from goldbach_ci.master.git_repo import GitHubAppAuth
from goldbach_ci.shared.policy import parse_imports_fast

REPO = "CGandGameEngineLearner/goldbach-proofs"
OWNER = 103875245
TOOLS = Path(__file__).resolve().parent
MIRROR = Path("/var/lib/goldbach-ci-v4/proof-repo.git")
SHA = re.compile("[0-9a-f]{40}")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def approved(pr, reviews, sha):
    if not (pr["state"] == "open" and not pr["draft"] and pr["head"]["sha"] == sha
            and pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == REPO
            and pr["base"]["repo"]["owner"]["id"] == OWNER):
        return False
    decision = None
    for review in reviews:
        if review["user"]["id"] == OWNER and review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            decision = review
    return bool(decision and decision["state"] == "APPROVED" and decision["commit_id"] == sha)


class Gate:
    def __init__(self, number):
        conf = tomllib.loads(Path("/etc/goldbach-ci-v4/master.toml").read_text())["github_sync"]
        require(conf["repo"] == REPO, "wrong repository")
        self.auth = GitHubAppAuth(app_id=conf["app_id"], installation_id=conf["installation_id"],
                                  private_key_path=Path(conf["private_key_path"]), repo=REPO)
        self.url = f"https://api.github.com/repos/{REPO}/pulls/{number}"

    def api(self, path="", **kwargs):
        method = "PUT" if "json" in kwargs else "GET"
        if path == "/git/ref/heads/main" or re.fullmatch(r"/git/commits/[0-9a-f]{40}", path):
            url = f"https://api.github.com/repos/{REPO}{path}"
        else:
            url = self.url + path
        with httpx2.Client(timeout=30) as client:
            res = client.request(method, url, headers={
                "Authorization": "Bearer " + self.auth.get_installation_token(),
                "Cache-Control": "no-cache",
            }, **kwargs)
            res.raise_for_status()
            return res.json()

    def main_tip(self):
        # PR base.sha can remain at the last synchronization even as main advances.
        ref = self.api("/git/ref/heads/main")
        require(ref["ref"] == "refs/heads/main" and SHA.fullmatch(ref["object"]["sha"]), "invalid main ref")
        return ref["object"]["sha"]

    def check(self, sha):
        pr = self.api()
        require(pr["head"]["sha"] == sha and pr["state"] == "open", "PR closed or updated")
        reviews = []
        for page in range(1, 101):
            rows = self.api(f"/reviews?per_page=100&page={page}")
            reviews.extend(rows)
            if len(rows) < 100:
                break
        else:
            raise ValueError("review pagination overflow")
        return pr if approved(pr, reviews, sha) else None

    def merge(self, sha, base, author):
        pr = self.check(sha)
        require(pr and pr["user"]["id"] == author, "approval or author changed")
        require(pr["mergeable"] and pr["mergeable_state"] == "clean", "GitHub checks not clean")
        require(self.main_tip() == base, "main moved during final checks")
        receipt = self.api("/merge", json={"sha": sha, "merge_method": "merge"})
        require(receipt.get("merged") is True, "merge declined")
        return receipt


def git(repo, *args):
    return subprocess.check_output(["git", "--git-dir", str(repo), *args], timeout=600)


def source_path(path, roots):
    require(re.fullmatch(r"lean/(?:[A-Za-z0-9_]+/)+[A-Za-z0-9_]+\.lean", path), "invalid source path")
    for prefix in roots:
        if path.startswith(prefix):
            return path[len(prefix):]
    raise ValueError(f"unregistered source root: {path}")


def plan(repo, spec):
    head, base = spec["head"], spec["base"]
    require(SHA.fullmatch(head) and SHA.fullmatch(base), "full commit ids required")
    require(all(p.startswith("lean/") and p.endswith("/") for p in spec["roots"]), "invalid roots")
    git(repo, "merge-base", "--is-ancestor", base, head)
    raw = git(repo, "diff", "--no-renames", "--raw", "--no-abbrev", "-z", base, head).split(b"\0")
    require(1 < len(raw) <= 100001 and not raw[-1], "empty or excessive change set")
    modules = {}
    for meta, name in zip(raw[:-1:2], raw[1::2], strict=True):
        before, after, _, oid, status = meta.decode().split()
        path = name.decode()
        require(after == "100644", "non-regular entry")
        if spec.get("metadata", {}).get(path) == oid:
            require(path == "lean/lakefile.toml" or path.endswith(("/NOTICE", "/LICENSE")), "metadata scope")
            continue
        require(before == ":000000" and status == "A", "only new sources permitted")
        rel = source_path(path, spec["roots"])
        require(rel not in modules, "ambiguous module")
        modules[rel] = path
    require(spec["targets"] and all(n.replace(".", "/") + ".lean" in modules for n in spec["targets"]),
            "missing frozen target")
    return modules


def prepare(repo, spec, root):
    modules = plan(repo, spec)
    base, head = spec["base"], spec["head"]
    goals = {}
    paths = {"lean/lean-toolchain", "lean/lake-manifest.json", "lean/lakefile.toml"}
    for module, path in spec["targets"].items():
        require(path.startswith("research/problems/") and "/tasks/" in path, "invalid goal path")
        task = json.loads(git(repo, "show", f"{base}:{path}"))
        require(task["id"] == Path(path).stem and task["statement"].strip(), "invalid frozen task")
        goals[module] = {"id": task["id"], "statement": task["statement"]}
        paths.add(path)
    src = root / "src"
    src.mkdir()
    size = 0
    # Read named blobs only. No checkout, filters, hooks, or participant configuration.
    with subprocess.Popen(["git", "--git-dir", str(repo), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        pending = list(modules)
        while pending:
            rel = pending.pop()
            path = modules[rel]
            revision = base if path in paths else head
            proc.stdin.write(f"{revision}:{path}\n".encode())
            proc.stdin.flush()
            _, kind, length = proc.stdout.readline().split()
            size += int(length)
            require(kind == b"blob" and size <= 512 * 1024**2 and len(modules) <= 50000, "source budget")
            data = proc.stdout.read(int(length))
            require(proc.stdout.read(1) == b"\n", "invalid git stream")
            dest = src / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            for dep in parse_imports_fast(data.decode()):
                other = dep.replace(".", "/") + ".lean"
                if dep.startswith("Conjectures.") and other not in modules:
                    require(source_path("lean/" + other, ["lean/"]) == other, "bad dependency")
                    paths.add("lean/" + other)
                    modules[other] = "lean/" + other
                    pending.append(other)
        proc.stdin.close()
    require(proc.returncode == 0, "source read failed")
    (root / "goals.json").write_text(json.dumps(goals))
    return sorted(paths | set(modules.values()))


def unchanged(repo, base, current, paths):
    changed = set(git(repo, "diff", "--name-only", "--no-renames", "-z", base, current).decode().split("\0"))
    require(not changed.intersection(paths), "main changed a verified input")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("registration", type=Path)
    parser.add_argument("--merge", action="store_true")
    args = parser.parse_args()
    spec = json.loads(args.registration.read_text())
    number, sha = int(spec["pr"]), spec["head"]
    require(number > 0 and SHA.fullmatch(sha) and SHA.fullmatch(spec["base"]), "invalid registration")
    gate = Gate(number)
    while not (pr := gate.check(sha)):
        time.sleep(60)
    root = Path.cwd() / f"{number}-{sha}"
    root.mkdir()
    repo = root / "source.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(repo)], check=True)
    (repo / "objects/info/alternates").write_text(str(MIRROR / "objects") + "\n")
    (repo / "shallow").write_text(spec["base"] + "\n")
    git(repo, "update-ref", "refs/heads/base", spec["base"])
    git(repo, "fetch", "--no-tags", f"https://github.com/{REPO}.git", f"refs/pull/{number}/head")
    require(git(repo, "rev-parse", "FETCH_HEAD").decode().strip() == sha, "PR changed during fetch")
    paths = prepare(repo, spec, root)
    unchanged(repo, spec["base"], gate.main_tip(), paths)
    for tool in ("owner_build.py", "owner_audit.py", "owner_replay.py", "owner_import.py"):
        subprocess.run([sys.executable, "-u", str(TOOLS / tool)], cwd=root, check=True,
                       env={k: os.environ[k] for k in ("PATH", "PYTHONPATH") if k in os.environ})
    require(json.loads((root / "results.json").read_text()).keys() == spec["targets"].keys(), "missing verdict")
    if args.merge:
        current = gate.check(sha)
        require(current, "owner approval withdrawn")
        base = gate.main_tip()
        unchanged(repo, spec["base"], base, paths)
        receipt = gate.merge(sha, base, pr["user"]["id"])
        (root / "merged.json").write_text(json.dumps(receipt))
        from owner_publish import publish

        publish(root, sha)


if __name__ == "__main__":
    main()
