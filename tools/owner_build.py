"""Run in a fresh, controller-owned job directory on the CI node."""
import asyncio
import hashlib
import os
import shutil
import stat
from graphlib import TopologicalSorter
from pathlib import Path

from goldbach_ci.shared.policy import parse_imports_fast
from goldbach_ci.shared.protocol import ResourceLimits
from goldbach_ci.worker.leck_bundle import discover_base_olean_dirs
from goldbach_ci.worker.sandbox import SandboxRunner

ROOT = Path.cwd()
SRC = ROOT / "src"
OUT = ROOT / "out"
BASE = Path("/var/lib/goldbach-ci-v4/base")
LEAN = "/opt/goldbach-toolchains/lean-4.36.0/bin/lean"
BOX = SandboxRunner(sandbox_slice="goldbach-ci-workers-background.slice", background=True)
LIMITS = ResourceLimits(cpus=2, memory_mb=12000, compile_timeout_s=1800, replay_timeout_s=43200)


def graph():
    files = {".".join(f.relative_to(SRC).with_suffix("").parts): f for f in SRC.rglob("*.lean")}
    deps = {}
    for name, file in files.items():
        imports = set(parse_imports_fast(file.read_text(encoding="utf8")))
        for dep in imports - files.keys():
            if dep.split(".")[0] not in {"Init", "Lean", "Std", "Mathlib", "Main", "Statements", "Lib", "New"} and dep != "ResearchSupport.Defs":
                raise ValueError(f"unresolved import {name}: {dep}")
        deps[name] = imports & files.keys()
    return files, deps


async def compile_one(name, file, *, options=()):
    target = OUT / file.relative_to(SRC).with_suffix(".olean")
    if target.is_file():
        return
    temp = ROOT / "scratch" / name
    temp.mkdir(parents=True, exist_ok=True)
    temp.chmod(0o777)
    opts = list(options)
    if name.startswith(("GaussianModel.", "AutomorphicForms.")):
        opts = ["-DautoImplicit=false", "-Dlinter.all=false"]
        if not name.startswith("GaussianModel.") or name == "GaussianModel.Signature":
            opts.append("-DmaxSynthPendingDepth=3")
    olean = temp / "part.olean"
    result = await BOX.run(
        [LEAN, "-j1", "--tstack=400000", *opts, f"--root={SRC}", "-o", str(olean), str(file)],
        cwd=SRC, env={"LEAN_PATH": os.pathsep.join(map(str, [OUT, *discover_base_olean_dirs(BASE)])),
                      "LEAN_NUM_THREADS": "1", "PATH": "/usr/bin:/bin"},
        readonly_paths=[SRC, OUT, BASE], readwrite_paths=[temp],
        limits=LIMITS, timeout_s=1800, runtime_max_s=1800, capture_limit=32768,
    )
    if result.returncode or not olean.is_file():
        (ROOT / "errors" / name).write_text(result.stderr + result.stdout)
        raise RuntimeError(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    for ext in (".olean.private", ".olean.server", ".ir", ".olean"):
        part = temp / ("part" + ext)
        if not part.exists() and ext != ".olean":
            continue
        if not stat.S_ISREG(part.lstat().st_mode) or part.stat().st_nlink != 1:
            raise ValueError(part)
        dest = target.with_suffix(ext)
        pending = dest.with_suffix(dest.suffix + ".pending")
        shutil.copyfile(part, pending)
        pending.replace(dest)
    shutil.rmtree(temp)


async def build(*, options=(), parallelism=12, local_options=None):
    files, deps = graph()
    if not files:
        raise ValueError("no sources")
    stamp = hashlib.sha256()
    for n, file in sorted(files.items()):
        stamp.update(n.encode() + b"\0" + hashlib.sha256(file.read_bytes()).digest())
    marker = ROOT / "sources.sha256"
    if marker.exists() and marker.read_text() != stamp.hexdigest():
        raise ValueError("use a fresh job directory for changed sources")
    marker.write_text(stamp.hexdigest())
    OUT.mkdir(exist_ok=True)
    (ROOT / "errors").mkdir(exist_ok=True)
    order = TopologicalSorter(deps)
    order.prepare()
    running = {}
    ready = []
    failed = []
    count = 0
    print("modules", len(files))
    while order.is_active():
        ready.extend(order.get_ready())
        while ready and len(running) < parallelism and len(failed) < 8:
            n = ready.pop()
            opts = [*options, *(local_options or {}).get(n.split(".")[0], ())]
            running[asyncio.create_task(compile_one(n, files[n], options=opts))] = n
        if not running:
            break
        done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            n = running.pop(task)
            if task.exception():
                failed.append(n)
                print("failed", n, repr(task.exception()))
            else:
                count += 1
                order.done(n)
                if count % 50 == 0:
                    print("compiled", count, n)
    if count != len(files):
        raise RuntimeError(f"compiled {count}/{len(files)}, failed {failed}")
    print("compiled", count)


if __name__ == "__main__":
    asyncio.run(build())
