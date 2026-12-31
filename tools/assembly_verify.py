"""Verify one controller-extracted assembly closure; never merge, sign or publish."""
import asyncio
import json
import os
import re
from pathlib import Path

import owner_audit
import owner_build as build
from owner_replay import BIN

from goldbach_ci.shared.hashing import sha256_file
from goldbach_ci.shared.protocol import Verdict
from goldbach_ci.worker.leck_bundle import discover_base_olean_dirs
from goldbach_ci.worker.leck_runner import LeckRunner

MODULE = re.compile(r"Conjectures(?:\.[A-Za-z_]\w*)+", re.ASCII)


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate batch key")
    return result


def check_tree(sources):
    # owner_build skips existing outputs. Never let a supplied artifact, symlink
    # or extra source become part of either the build or the consumer search path.
    expected = {build.SRC / Path(*name.split(".")).with_suffix(".lean"): sha for name, sha in sources.items()}
    for path in build.SRC.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"symlink in source tree: {path}")
        if path.is_dir():
            continue
        if (not path.is_file() or path.stat().st_nlink != 1 or path not in expected
                or sha256_file(path) != expected.pop(path)):
            raise ValueError(f"unexpected source or digest: {path}")
    if expected:
        raise ValueError("incomplete source tree")


def load_batch():
    root = build.ROOT
    if ({p.name for p in root.iterdir()} != {"src", "batch.json"} or build.SRC.is_symlink()
            or not build.SRC.is_dir() or (root / "batch.json").is_symlink()):
        raise ValueError("expected a fresh batch directory")
    request = json.loads((root / "batch.json").read_bytes(), object_pairs_hook=unique)
    if not isinstance(request, dict) or set(request) != {"sources", "exports"}:
        raise ValueError("invalid batch schema")
    sources, exports = request["sources"], request["exports"]
    if (not isinstance(sources, dict) or not 1 <= len(sources) <= 1210
            or not isinstance(exports, list) or not exports
            or any(not MODULE.fullmatch(n) or not isinstance(h, str) or not re.fullmatch("[a-f0-9]{64}", h)
                   for n, h in sources.items())
            or any(not isinstance(n, str) or n not in sources for n in exports) or len(set(exports)) != len(exports)):
        raise ValueError("invalid batch sources or exports")
    check_tree(sources)
    files, deps = build.graph()
    seen = set()
    pending = list(exports)
    while pending:
        name = pending.pop()
        if name not in seen:
            seen.add(name)
            pending.extend(deps[name])
    if seen != sources.keys() or files.keys() != seen:
        raise ValueError("not the exact export closure")
    return sources, exports, files


async def consume(exports):
    consumer = build.ROOT / "Consumer.lean"
    consumer.write_text("".join(f"import {n}\n" for n in exports), encoding="utf-8")
    work = build.ROOT / "consume"
    work.mkdir()
    work.chmod(0o777)
    result = await build.BOX.run(
        [build.LEAN, "-j1", "--tstack=400000", str(consumer)], cwd=work,
        env={"LEAN_PATH": os.pathsep.join(map(str, [build.OUT, *discover_base_olean_dirs(build.BASE)])),
             "LEAN_NUM_THREADS": "1", "PATH": "/usr/bin:/bin"},
        readonly_paths=[build.OUT, build.BASE, consumer], readwrite_paths=[work],
        limits=build.LIMITS, timeout_s=1200, runtime_max_s=1200, capture_limit=32768,
    )
    if result.returncode:
        raise RuntimeError("downstream import failed: " + (result.stderr + result.stdout)[-1200:])


async def verify():
    sources, exports, files = load_batch()
    # The parent uses a restrictive umask. Only expose the reviewed sources
    # and generated build inputs to the unprivileged sandbox account.
    build.ROOT.chmod(0o711)
    build.SRC.chmod(0o755)
    for path in build.SRC.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    await build.build(parallelism=4)
    for name in sources:
        obj = build.OUT / Path(*name.split(".")).with_suffix(".olean")
        server, private = obj.with_suffix(".olean.server"), obj.with_suffix(".olean.private")
        if not obj.is_file() or server.is_file() != private.is_file():
            raise ValueError(f"incomplete module artifact: {name}")
    # OwnerAudit reads the last ModuleData after loading all split parts in order.
    await owner_audit.audit()
    work = build.ROOT / "verify"
    work.mkdir()
    work.chmod(0o777)
    runner = LeckRunner(sandbox=build.BOX, lean_bin=build.LEAN, leck_bin=str(BIN / "leck"),
                        leck_worker_bin=str(BIN / "leck-worker"), oom_ladder=[(3, 1), (1, 1)])
    first = exports[0]
    result = await runner.verify_submission(
        kind="verify_project", module=first, entry_file=files[first], statement_text="", statement_imports=[],
        work_dir=work, out_root=build.OUT, base_dir=build.BASE, leck_store_dir=build.ROOT / "store",
        files_sha256=sources, limits=build.LIMITS.model_copy(update={"cpus": 4, "memory_mb": 36000}),
        log_fn=print, compiled_modules=sorted(files), submission_modules=set(files),
    )
    if result.verdict != Verdict.ACCEPTED or not result.manifest or result.replayed_modules != set(files):
        raise RuntimeError(f"incomplete or failed project replay: {str(result.diagnostic)[:1000]}")
    manifest = result.manifest.model_dump(mode="json")
    if (manifest.get("files_sha256") != sources or manifest.get("module") != first
            or manifest.get("entry_sha256") != sources[first]):
        raise ValueError("project manifest mismatch")
    await consume(exports)
    check_tree(sources)
    receipt = dict(sources=sources, exports=exports, verdict="accepted", manifest=manifest)
    pending = build.ROOT / "verified.tmp"
    with pending.open("xb") as stream:
        stream.write(json.dumps(receipt, sort_keys=True).encode())
    pending.replace(build.ROOT / "verified.json")


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise PermissionError("run only on the isolated build controller")
    os.umask(0o022)
    asyncio.run(verify())
