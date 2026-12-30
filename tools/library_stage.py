"""Build an already merged library into an isolated candidate. Never modify the live pack store."""
import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from owner_audit import audit
from owner_build import BASE, BOX, LEAN, LIMITS, OUT, ROOT, SRC, build, graph
from owner_replay import BIN

from goldbach_ci.shared.hashing import sha256_file
from goldbach_ci.shared.protocol import Verdict
from goldbach_ci.worker.leck_runner import LeckRunner

MIRROR = Path("/var/lib/goldbach-ci-v4/proof-repo.git")


def git(*args):
    return subprocess.check_output(["git", "--git-dir", str(MIRROR), *args], timeout=300)


def extract(revision, roots):
    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("pin a full revision")
    if any(ROOT.iterdir()):
        raise ValueError("use a fresh empty directory")
    # A shallow mirror need not contain the ancestors of the current branch tip.
    if git("rev-parse", "refs/heads/main:lean/Migrated") != git("rev-parse", revision + ":lean/Migrated"):
        git("merge-base", "--is-ancestor", revision, "refs/heads/main")
    SRC.mkdir()
    paths = {}
    for spec in roots:
        directory, namespace = spec.split(":")
        if (not re.fullmatch(r"[\w./-]+", directory, re.ASCII)
                or any(not x or x.startswith(".") for x in directory.split("/"))
                or not re.fullmatch(r"[A-Za-z_]\w*", namespace, re.ASCII)
                or namespace in {"Mathlib", "Lean", "Std", "Init", "Batteries", "Lake", "Main",
                                 "New", "Lib", "Statements", "Conjectures", "ResearchSupport"}):
            raise ValueError("invalid library root")
        prefix = "lean/Migrated/" + directory + "/"
        records = git("ls-tree", "-rz", revision, "--", prefix + namespace, prefix + namespace + ".lean")
        before = len(paths)
        for record in records.split(b"\0"):
            if not record:
                continue
            meta, raw = record.split(b"\t", 1)
            path = raw.decode()
            if not path.endswith(".lean"):
                continue
            rel = path.removeprefix(prefix)
            if (not path.startswith(prefix) or not meta.startswith(b"100644 blob ")
                    or not re.fullmatch(r"(?:[A-Za-z_]\w*/)*[A-Za-z_]\w*\.lean", rel, re.ASCII)
                    or rel in paths):
                raise ValueError(f"unsafe or duplicate path: {path}")
            paths[rel] = meta.split()[2].decode()
        if len(paths) == before or len(paths) > 50000:
            raise ValueError(f"empty or oversized root: {spec}")
    size = 0
    with subprocess.Popen(["git", "--git-dir", str(MIRROR), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for rel, blob in paths.items():
            proc.stdin.write(blob.encode() + b"\n")
            proc.stdin.flush()
            oid, kind, length = proc.stdout.readline().split()
            size += int(length)
            if oid.decode() != blob or kind != b"blob" or size > 512 * 1024**2:
                proc.kill()
                raise ValueError("invalid source or source size")
            data = proc.stdout.read(int(length))
            if len(data) != int(length) or proc.stdout.read(1) != b"\n":
                raise ValueError("short git stream")
            target = SRC / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        proc.stdin.close()
    if proc.returncode:
        raise ValueError("git failed")


async def stage(args):
    extract(args.revision, args.roots)
    files, _ = graph()
    print("candidate modules", len(files))
    if args.inspect:
        return
    if os.geteuid() != 0:
        raise PermissionError("use the isolated build controller")
    opts = [f"-D{flag}" for flag in args.option]
    local = {}
    for value in args.local_option:
        root, flag = value.split(":", 1)
        if root not in {s.split(":")[1] for s in args.roots} or flag not in OPTIONS:
            raise ValueError("unknown library or unsupported Lean option")
        local.setdefault(root, []).append("-D" + flag)
    await build(options=opts, parallelism=args.jobs, local_options=local)
    await audit()
    runner = LeckRunner(sandbox=BOX, lean_bin=LEAN, leck_bin=str(BIN/"leck"),
                        leck_worker_bin=str(BIN/"leck-worker"), oom_ladder=[(3, 1), (1, 1)])
    work = ROOT / "verify"
    work.mkdir()
    work.chmod(0o777)
    hashes = {key: sha256_file(path) for key, path in files.items()}
    first = min(files)
    outcome = await runner.verify_submission(
        kind="verify_project", module=first, entry_file=files[first], statement_text="",
        statement_imports=[], work_dir=work, out_root=OUT, base_dir=BASE, leck_store_dir=ROOT/"store",
        files_sha256=hashes, limits=LIMITS.model_copy(update={"cpus": 4, "memory_mb": 36000}),
        log_fn=print, compiled_modules=sorted(files), submission_modules=set(files),
    )
    if outcome.verdict != Verdict.ACCEPTED or not outcome.manifest:
        raise RuntimeError(str(outcome.diagnostic)[:1000])
    support = {}
    for name in sorted(files):
        base = OUT / Path(*name.split("."))
        parts = []
        for suffix in (".olean", ".olean.private", ".olean.server", ".ir"):
            artifact = base.with_suffix(suffix)
            if suffix != ".olean" and not artifact.exists():
                continue
            if not artifact.is_file() or artifact.is_symlink():
                raise ValueError("invalid artifact")
            artifact.chmod(0o444)
            parts.append(suffix)
        support[name] = parts
    raw = json.dumps(dict(entries={}, sources=hashes, support=support), sort_keys=True).encode()
    (ROOT / "receipt.json").write_text(json.dumps(dict(revision=args.revision, roots=args.roots,
                                                       options=opts, local_options=local, manifest=outcome.manifest.model_dump(mode="json"))))
    (ROOT / "index.json").write_bytes(raw)
    print("candidate only", len(files), hashlib.sha256(raw).hexdigest())


OPTIONS = ("autoImplicit=false", "relaxedAutoImplicit=false", "maxSynthPendingDepth=3")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("roots", nargs="+", metavar="directory:Namespace")
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("--jobs", type=int, default=4, choices=range(1, 9))
    parser.add_argument("--option", action="append", default=[],
                        choices=OPTIONS)
    parser.add_argument("--local-option", action="append", default=[], metavar="Namespace:option")
    asyncio.run(stage(parser.parse_args()))
