"""Replay every compiled module once and independently match each frozen goal."""
import asyncio
import json
from pathlib import Path

from owner_build import BASE, BOX, LEAN, LIMITS, OUT, ROOT, graph

from goldbach_ci.shared.hashing import sha256_file
from goldbach_ci.shared.protocol import Verdict
from goldbach_ci.worker.leck_runner import LeckRunner

BIN = Path("/opt/goldbach-toolchains/leck-v0.5.8/bin")


async def replay():
    files, deps = graph()
    goals = json.loads((ROOT / "goals.json").read_text())
    if not goals or not goals.keys() <= files.keys():
        raise ValueError("missing targets")
    worker = LeckRunner(sandbox=BOX, lean_bin=LEAN, leck_bin=str(BIN / "leck"),
                        leck_worker_bin=str(BIN / "leck-worker"), oom_ladder=[(6, 1), (3, 1), (1, 1)])
    store = ROOT / "store"
    work = ROOT / "match"
    work.mkdir(exist_ok=True)
    work.chmod(0o777)
    limits = LIMITS.model_copy(update={"cpus": 6, "memory_mb": 38000})
    hashes = {n: sha256_file(f) for n, f in files.items()}

    async def check(targets, goal=None):
        closure = set()
        pending = list(targets)
        while pending:
            module = pending.pop()
            if module not in closure:
                closure.add(module)
                pending.extend(deps[module])
        name = min(targets)
        result = await worker.verify_submission(
            kind="verify_project" if goal is None else "prove",
            module=name, entry_file=files[name], statement_text=goal or "",
            statement_imports=["Mathlib"] if goal else [],
            work_dir=work, out_root=OUT, base_dir=BASE, leck_store_dir=store,
            files_sha256={m: hashes[m] for m in closure}, limits=limits, log_fn=print,
            compiled_modules=sorted(closure), submission_modules=targets,
        )
        if result.verdict != Verdict.ACCEPTED or not result.manifest:
            raise RuntimeError((result.error_code, result.diagnostic[:3000]))
        return result.manifest

    verified = set()
    while len(verified) < len(files):
        available = {".".join(p.relative_to(OUT).with_suffix("").parts) for p in OUT.rglob("*.olean")}
        todo = sorted((files.keys() & available) - verified)
        if len(todo) < 300 and not files.keys() <= available:
            await asyncio.sleep(20)
            continue
        batch = set(todo[:500])
        await check(batch)
        verified.update(batch)
        print("replayed", len(verified))
    records = {}
    for name, goal in goals.items():
        manifest = await check({name}, goal["statement"])
        records[name] = manifest.model_dump(mode="json")
        print("matched", name, manifest.axioms)
    (ROOT / "results.json").write_text(json.dumps(records, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(replay())
