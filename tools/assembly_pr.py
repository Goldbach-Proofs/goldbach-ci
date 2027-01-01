"""Master-only non-task assembly admission. No task verdicts, scores or cache publication."""
import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from owner_pr import MIRROR, OWNER, REPO, SHA, Gate, git, require, unchanged

DOMAIN = b"goldbach-assembly-v1\0"
URL = f"https://github.com/{REPO}.git"
TOOLS = Path(__file__).resolve().parent


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def command(spec):
    require(set(spec) == {"pr", "base", "head", "assembly_root", "metadata", "groups"}, "bad registration")
    require(type(spec["pr"]) is int and spec["pr"] > 0 and SHA.fullmatch(spec["head"]) and
            SHA.fullmatch(spec["base"]) and spec["base"] != spec["head"], "invalid revision")
    require(re.fullmatch(r"Conjectures\.[A-Za-z_]\w*\.Assembly", spec["assembly_root"], re.ASCII), "bad root")
    return f"/approve-assembly {spec['head']} {digest(canonical(spec))}"


def plan_trailer(spec):
    # The Review binds the commit itself. Including its hash in its own
    # message would be circular, so bind every other registration field here.
    command(spec)
    plan = {key: value for key, value in spec.items() if key != "head"}
    return f"Assembly-Plan-SHA256: {digest(canonical(plan))}"


def approval(pr, reviews, spec, *, read_commit=None):
    require(pr["number"] == spec["pr"] and pr["base"]["repo"]["full_name"] == REPO and
            pr["base"]["repo"]["owner"]["id"] == OWNER and pr["base"]["ref"] == "main" and
            pr["head"]["sha"] == spec["head"] and not pr["draft"], "PR scope changed")
    # The repository owner cannot approve their own PR via GitHub's APPROVE event.
    # Only an explicit head- and plan-bound pull request review counts here, never an issue comment.
    expected = "COMMENTED" if pr["user"]["id"] == OWNER else "APPROVED"
    decisions = [r for r in reviews if r["user"]["id"] == OWNER and r["state"] != "PENDING"]
    require(decisions, "missing owner review")
    last = decisions[-1]
    require(last["state"] == expected and last["commit_id"] == spec["head"] and
            last["id"] > 0, "missing or superseded approval")
    body = (last.get("body") or "").strip()
    if body == "/approve":
        trailer = plan_trailer(spec)
        require(read_commit is not None, "missing commit reader")
        commit = read_commit("/git/commits/" + spec["head"])
        lines = commit["message"].rstrip().splitlines()
        require(commit["sha"] == spec["head"] and lines and lines[-1] == trailer and
                sum(line.lower().startswith("assembly-plan-sha256:") for line in lines) == 1,
                "missing or mismatched assembly plan trailer")
    else:
        require(body == command(spec), "missing or superseded approval")
    return last["id"]


def check(gate, spec, *, merged=None):
    pr = gate.api()
    if merged is None:
        require(pr["state"] == "open" and not pr["merged"], "PR not open")
    else:
        require(pr["merged"] and pr["merge_commit_sha"] == merged, "merge mismatch")
    reviews = []
    for page in range(1, 101):
        rows = gate.api(f"/reviews?per_page=100&page={page}")
        reviews.extend(rows)
        if len(rows) < 100:
            return pr, approval(pr, reviews, spec, read_commit=gate.api)
    raise ValueError("review pagination overflow")


def run_batches(job, spec):
    sources, exports, reports = {}, set(), []
    for i, group in enumerate(spec["groups"]):
        batch = job / f"batch-{i}"
        request = json.loads((batch / "batch.json").read_bytes())
        require(set(request["exports"]) == set(group) and set(group) <= request["sources"].keys(), "batch mismatch")
        subprocess.run([sys.executable, "-u", str(TOOLS / "assembly_verify.py")], cwd=batch, check=True,
                       env={k: os.environ[k] for k in ("PATH", "PYTHONPATH") if k in os.environ})
        raw = (batch / "verified.json").read_bytes()
        result = json.loads(raw)
        require(result["verdict"] == "accepted" and result["manifest"] and
                result["sources"] == request["sources"] and result["exports"] == request["exports"], "invalid audit")
        for n, sha in request["sources"].items():
            require(sources.setdefault(n, sha) == sha, "inconsistent batches")
        exports.update(group)
        reports.append(digest(raw))
    require(exports and exports == {n for n in sources if n.startswith(spec["assembly_root"] + ".")},
            "incomplete assembly")
    return dict(exports={n: sources[n] for n in exports}, support={n: sources[n] for n in sources.keys() - exports},
                audit_sha256=digest(canonical([spec, reports])))


def fetch(repo, ref):
    git(repo, "fetch", "--no-tags", "--filter=blob:none", "origin", ref)
    return git(repo, "rev-parse", "FETCH_HEAD").decode().strip()


def prefetch(repo, spec):
    # The master mirror supplies existing blobs. Request only missing, explicitly
    # registered PR sources in one fetch, not a separate HTTP session per file.
    names = [name for group in spec["groups"] for name in group]
    require(0 < len(names) <= 50000, "bad export count")
    pending = {"lean/" + name.replace(".", "/") + ".lean" for name in names}
    tree = git(repo, "ls-tree", "-rz", spec["head"], "--", "lean/" + spec["assembly_root"].replace(".", "/"))
    blobs = []
    for item in tree.split(b"\0"):
        if not item:
            continue
        meta, name = item.split(b"\t", 1)
        if name.decode() in pending:
            require(meta.startswith(b"100644 blob "), "unexpected source")
            blobs.append(meta.split()[2])
    require(len(blobs) == len(names), "invalid module selection")
    subprocess.run(["git", "--git-dir", str(repo), "fetch", "--no-tags", "--no-write-fetch-head", "--stdin",
                    "origin"], input=b"\n".join(blobs) + b"\n", check=True, timeout=600)


def validate_tip(gate, repo, spec, paths):
    tip = gate.main_tip()
    require(fetch(repo, "refs/heads/main") == tip, "main moved")
    git(repo, "merge-base", "--is-ancestor", spec["base"], tip)
    unchanged(repo, spec["base"], tip, paths)
    return tip


def merge_and_sign(gate, spec, job, paths, decision, author, result):
    key = os.environ["CI_WEB_TOKEN"].strip().encode()
    require(key, "missing signing key")
    repo = job / "source.git"
    tip = validate_tip(gate, repo, spec, paths)
    pr, current = check(gate, spec)
    require(current == decision and pr["user"]["id"] == author and pr["mergeable"] is True and
            pr["mergeable_state"] == "clean" and gate.main_tip() == tip, "approval, main or checks changed")
    merged = gate.api("/merge", json={"sha": spec["head"], "merge_method": "merge"})
    require(merged.get("merged") is True and SHA.fullmatch(merged["sha"]), "merge rejected")
    (job / "merged.json").write_bytes(canonical(merged))
    sha = merged["sha"]
    _, final = check(gate, spec, merged=sha)
    require(final == decision, "approval changed after merge")
    live = fetch(repo, "refs/heads/main")
    git(repo, "merge-base", "--is-ancestor", sha, live)
    require(git(repo, "show", "-s", "--format=%P", sha).decode().split() == [tip, spec["head"]], "unexpected parents")
    unchanged(repo, spec["head"], sha, paths)
    unchanged(repo, sha, live, paths)
    payload = dict(repo=REPO, pr=spec["pr"], owner=OWNER, head=spec["head"], base=spec["base"], merge=sha,
                   approval_id=decision, assembly_root=spec["assembly_root"], **result)
    body = canonical(payload)
    tag = hmac.new(key, DOMAIN + body, "sha256").hexdigest().encode()
    with (job / "receipt.signed").open("xb") as stream:
        stream.write(tag + b"\n" + body)


def main():
    from assembly_sources import prepare

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registration", type=Path)
    parser.add_argument("--merge", action="store_true")
    parser.add_argument("--show-command", action="store_true")
    parser.add_argument("--show-trailer", action="store_true", help="Output the final commit line for /approve")
    args = parser.parse_args()
    spec = json.loads(args.registration.read_bytes())
    text = command(spec)
    if args.show_trailer:
        print(plan_trailer(spec))
        return
    if args.show_command:
        print(text)
        return
    os.umask(0o077)
    gate = Gate(spec["pr"])
    pr, decision = check(gate, spec)
    job = Path.cwd() / f"assembly-{spec['pr']}-{spec['head']}"
    job.mkdir(mode=0o700)
    job.chmod(0o711)  # sandbox traverses to its batch, not controller records
    repo = job / "source.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(repo)], check=True)
    repo.chmod(0o700)
    (repo / "objects/info/alternates").write_text(str(MIRROR / "objects") + "\n")
    git(repo, "remote", "add", "origin", URL)
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
    require(fetch(repo, f"refs/pull/{spec['pr']}/head") == spec["head"], "PR changed during fetch")
    require(git(repo, "merge-base", spec["head"], fetch(repo, "refs/heads/main")).decode().strip() == spec["base"],
            "wrong merge base")
    prefetch(repo, spec)
    paths = prepare(repo, spec, job)
    validate_tip(gate, repo, spec, paths)
    result = run_batches(job, spec)
    (job / "checked.json").write_bytes(canonical(result))
    if args.merge:
        merge_and_sign(gate, spec, job, paths, decision, pr["user"]["id"], result)


if __name__ == "__main__":
    main()
