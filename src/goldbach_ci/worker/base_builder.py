"""Build an immutable base without invoking Lake or executing repository hooks."""
import asyncio
import json
import os
import shutil
import stat
import tempfile
from graphlib import TopologicalSorter
from pathlib import Path

from ..shared.base_snapshot import HEX, LIB, LOCKS, MODULE, SEED_GRH, canonical, check_release, digest, inventory
from ..shared.hashing import olean_part_paths, sha256_file
from ..shared.policy import parse_imports_fast
from ..shared.protocol import BaseSnapshotRef
from .leck_bundle import compute_baseline_identity, discover_base_olean_dirs


def _copy_part(src, dest):
    if not stat.S_ISREG(src.lstat().st_mode) or src.stat().st_nlink != 1:
        raise ValueError("invalid sandbox output")
    shutil.copyfile(src, dest)
    dest.chmod(0o444)


def _prepare(seed, stage, inputs):
    lib = stage / LIB
    lib.mkdir(parents=True)
    (stage / "lean/.lake/packages").symlink_to(seed / "lean/.lake/packages", target_is_directory=True)
    config = inputs["config"]
    for key in LOCKS:
        if (seed / "lean" / key).read_bytes() != config[key].encode():
            raise ValueError(f"provision matching seed before upgrading {key}")
    for key in (*LOCKS, "lakefile.toml"):
        (stage / "lean" / key).write_bytes(config[key].encode())
    sources = inputs["sources"]
    mods = set(inputs["modules"])
    if not {"Main", "Statements", "ResearchSupport", "ResearchSupport.Defs"} <= mods or not sources.keys() <= mods:
        raise ValueError("invalid input set")
    for name in sorted(mods):
        if not MODULE.fullmatch(name):
            raise ValueError("unexpected module")
        path = Path(*name.split("."))
        if name in sources:
            source = stage / "lean" / path.with_suffix(".lean")
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(sources[name].encode())
        elif inputs["grh"] == SEED_GRH and not name.startswith("ResearchSupport"):
            # Reuse only the installed trusted GRH tree. Leck still verifies every module.
            (lib / path).parent.mkdir(parents=True, exist_ok=True)
            for ext in (".olean", ".olean.private", ".olean.server", ".ir"):
                part = path.with_suffix(ext)
                src = seed / LIB / part
                if ext != ".olean" and not src.exists():
                    continue
                if not stat.S_ISREG(src.lstat().st_mode) or src.stat().st_mode & 0o022:
                    raise ValueError("unsafe seed artifact")
                os.link(src, lib / part)
        else:
            raise ValueError(f"missing source {name}")
    return TopologicalSorter({m: set(parse_imports_fast(s)) & sources.keys() for m, s in sources.items()})


def _manifest(stage, inputs, paths, foundation):
    files = inventory(stage)
    mods = []
    for name in sorted(inputs["modules"]):
        path = stage / LIB / Path(*name.split("."))
        parts = olean_part_paths(path.with_suffix('.olean'))
        hashes = [files[p.relative_to(stage).as_posix()] for p in parts if p.is_file()]
        if not parts[0].is_file():
            raise ValueError(f"missing {name}")
        mods.append(dict(name=name, path=str(parts[0]), sha256=hashes))
    base = dict(modules=["Mathlib"], identity=foundation, search_path=list(map(str, paths)))
    (stage / "prepared.json").write_bytes(canonical(dict(targets=sorted(inputs["modules"]), modules=mods, baseline=base)))
    return files


def _seal(seed, stage, inputs, files, published, key):
    receipt = dict(leck=published, inputs=key, files=files,
                   config={name: sha256_file(stage/"lean"/name) for name in (*LOCKS, "lakefile.toml")})
    raw = canonical(receipt)
    sid = digest(receipt)
    ref = BaseSnapshotRef(snapshot_id=sid, main_sha=inputs["sha"], sha256=sid,
                          size_bytes=len(raw))
    (stage / "receipt.json").write_bytes(raw)
    (stage / "BASELINE_IDENTITY").write_text(sid + "\n")
    (stage / "prepared.json").unlink()
    dest = stage.parent / sid
    if not dest.exists():
        stage.rename(dest)
    check_release(seed, ref)
    return ref


async def build_snapshot(agent, lease, inputs, log, cancel):
    if inputs["sha"] != lease.target_main_sha:
        raise ValueError("master returned wrong revision")
    seed = Path(agent.cfg.base_dir).resolve()
    parent = seed.parent / "base-snapshots"
    parent.mkdir(mode=0o755, exist_ok=True)
    lean = Path(shutil.which(agent.cfg.lean_bin) or agent.cfg.lean_bin).resolve(strict=True)
    leck = Path(shutil.which(agent.cfg.leck_bin) or agent.cfg.leck_bin).resolve(strict=True)
    worker = Path(shutil.which(agent.cfg.leck_worker_bin) or agent.cfg.leck_worker_bin).resolve(strict=True)
    key = digest({k: v for k, v in inputs.items() if k != "sha"})
    limits = lease.resource_limits
    paths = discover_base_olean_dirs(seed)[1:]
    foundation = compute_baseline_identity(seed, paths, ["Mathlib"])
    if not paths:
        raise ValueError("missing seed package libraries")
    with tempfile.TemporaryDirectory(prefix="building-", dir=parent) as tmp:
        stage = Path(tmp)
        stage.chmod(0o755)
        graph = await asyncio.to_thread(_prepare, seed, stage, inputs)
        lib = stage / LIB
        env = {"PATH": f"{lean.parent}:/usr/bin:/bin", "LEAN_NUM_THREADS": "1",
               "LEAN_PATH": os.pathsep.join(map(str, [lib, *paths]))}

        async def run(cmd, writable, timeout):
            if cancel.is_set():
                raise RuntimeError("base build cancelled")
            res = await agent.sandbox.run(
                list(map(str, cmd)), cwd=stage, env=env, limits=limits, cancel_event=cancel,
                readonly_paths=[stage, seed], readwrite_paths=writable, timeout_s=timeout,
                runtime_max_s=timeout, capture_limit=262144)
            if res.returncode:
                log((res.stdout + res.stderr)[-1800:])
                raise RuntimeError(f"{Path(cmd[0]).name} failed ({res.returncode})")
            return res.stdout.strip()

        async def compile_one(name):
            with tempfile.TemporaryDirectory(dir=parent) as scratch:
                out = Path(scratch)
                out.chmod(0o777)
                path = Path(*name.split("."))
                options = [] if name.startswith("ResearchSupport") else [
                    "-DautoImplicit=false", "-DrelaxedAutoImplicit=false", "-DmaxSynthPendingDepth=3",
                    "-Dpp.unicode.fun=true", "-DmaxHeartbeats=4000000"]
                await run([lean, "-j1", "--tstack=400000", *options, "--root=lean", "-o", out/"part.olean",
                           stage/"lean"/path.with_suffix(".lean")], [out], limits.compile_timeout_s)
                (lib / path).parent.mkdir(parents=True, exist_ok=True)
                for ext in (".olean", ".olean.private", ".olean.server", ".ir"):
                    part = out / ("part" + ext)
                    if ext == ".olean" or part.exists():
                        _copy_part(part, lib/path.with_suffix(ext))

        graph.prepare()
        width = min(4, max(1, int(limits.cpus)), max(1, limits.memory_mb // 12000))
        log(f"[BASE] compiling {len(inputs['sources'])} sources; {len(inputs['modules'])} total modules")
        while graph.is_active():
            ready = graph.get_ready()
            for i in range(0, len(ready), width):
                async with asyncio.TaskGroup() as tasks:
                    for name in ready[i:i+width]:
                        tasks.create_task(compile_one(name))
            graph.done(*ready)

        audit = stage / "OwnerAudit.lean"
        shutil.copyfile(Path(__file__).resolve().parents[3] / "tools/OwnerAudit.lean", audit)
        request = stage / "audit.json"
        modules = sorted(inputs["sources"])
        for i in range(0, len(modules), 32):
            batch = [dict(path=str(lib / Path(*m.split(".")).with_suffix(".olean")),
                          imports=list(parse_imports_fast(inputs["sources"][m]))) for m in modules[i:i+32]]
            request.write_bytes(canonical(batch))
            lines = (await run([lean, "-j1", "--run", audit, request], [], limits.compile_timeout_s)).splitlines()
            for item, line in zip(batch, lines, strict=True):
                report = json.loads(line)
                if report["path"] != item["path"] or report["issues"]:
                    raise ValueError(f"base declaration audit failed: {line[:500]}")
        audit.unlink()
        request.unlink()
        files = await asyncio.to_thread(_manifest, stage, inputs, paths, foundation)
        with tempfile.TemporaryDirectory(prefix="publish-", dir=parent) as scratch:
            work = Path(scratch)
            work.chmod(0o777)
            log("[BASE] leck imports publish")
            out = await run([leck, "imports", "publish", "--prepared", stage/"prepared.json",
                             "--output", work/"out", "--artifact-dir", work/"store",
                             "--toolchain-dir", lean.parent.parent, "--worker", worker,
                             "-j", str(min(width, 3)), "-t", "1"], [work], limits.replay_timeout_s)
            published = out.splitlines()[-1]
            if not HEX.fullmatch(published):
                raise ValueError("missing published snapshot digest")
            manifest = work / "out" / published
            await run([leck, "imports", "validate", "--expected", published, manifest], [], 600)
            _copy_part(manifest / "manifest.json", stage / "leck-manifest.json")
            if set(json.loads((stage/"leck-manifest.json").read_bytes())["targets"]) != set(inputs["modules"]):
                raise ValueError("incomplete Leck snapshot")
        smoke = stage/"Check.lean"
        smoke.write_text("import Mathlib\nimport Main\nimport Statements\nimport ResearchSupport.Defs\n"
                             "#check riemannHypothesis\nexample : True := by trivial\n")
        await run([lean, "-j1", smoke], [], limits.compile_timeout_s)
        smoke.unlink()
        if cancel.is_set():
            raise RuntimeError("base build cancelled")
        return await asyncio.to_thread(_seal, seed, stage, inputs, files, published, key)
