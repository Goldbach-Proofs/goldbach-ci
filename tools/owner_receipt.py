"""Master-only signing step. Send stdout directly to the operator importer."""
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

from owner_pr import OWNER, REPO, Gate, require

from goldbach_ci.shared.hashing import sha256_file


def receipt(spec, job, gate):
    sha = spec["head"]
    pr = gate.api()
    merged = json.loads((job / "merged.json").read_text())
    require(merged["merged"] and pr["merged"] and pr["merge_commit_sha"] == merged["sha"] and
            pr["base"]["repo"]["full_name"] == REPO and pr["base"]["repo"]["owner"]["id"] == OWNER and
            pr["base"]["ref"] == "main" and pr["head"]["sha"] == sha, "wrong merged PR")
    reviews = []
    for page in range(1, 101):
        batch = gate.api(f"/reviews?per_page=100&page={page}")
        reviews.extend(r for r in batch if r["user"]["id"] == OWNER and r["state"] != "COMMENTED")
        if len(batch) < 100:
            break
    else:
        raise ValueError("unexpected review count")
    require(reviews and reviews[-1]["state"] == "APPROVED" and reviews[-1]["commit_id"] == sha,
            "no current owner approval")
    goals = json.loads((job / "goals.json").read_text())
    results = json.loads((job / "results.json").read_text())
    require(goals.keys() == results.keys() == spec["targets"].keys(), "incomplete targets")
    audit = [json.loads(line) for line in (job / "audit.jsonl").read_text().splitlines()]
    sources = list((job / "src").rglob("*.lean"))
    paths = {str(job / "out" / f.relative_to(job / "src").with_suffix(".olean")) for f in sources}
    require({r["path"] for r in audit} == paths and not any(r["issues"] for r in audit), "incomplete audit")
    proofs = []
    for module, goal in goals.items():
        source = job / "src" / Path(*module.split(".")).with_suffix(".lean")
        result = results[module]
        require(Path(spec["targets"][module]).stem == goal["id"] and sha256_file(source) == result["entry_sha256"],
                "changed source or task")
        manifest = {k: result[k] for k in ("module", "theorem", "axioms", "entry_sha256", "rests_on", "defs")}
        proofs.append(dict(module=module, task=goal["id"], source=source.read_text(),
                           manifest=manifest, statement_sha256=hashlib.sha256(goal["statement"].encode()).hexdigest()))
    return dict(repo=REPO, pr=spec["pr"], owner=OWNER, review=reviews[-1]["id"], uid=pr["user"]["id"],
                handle=pr["user"]["login"], head=sha, merge=merged["sha"], modules=len(paths), proofs=proofs)


if __name__ == "__main__":
    registration = json.loads(Path(sys.argv[1]).read_text())
    payload = receipt(registration, Path(sys.argv[2]).resolve(), Gate(registration["pr"]))
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    key = os.environ["CI_WEB_TOKEN"].strip().encode()
    require(key, "missing CI signing key")
    tag = hmac.new(key, b"goldbach-owner-proof-v1\0" + body, "sha256").hexdigest()
    sys.stdout.buffer.write(tag.encode() + b"\n" + body)
