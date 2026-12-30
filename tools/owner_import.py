"""Compile a downstream consumer with the four (or registered) imports."""
import asyncio
import json
import os

from owner_build import BASE, BOX, LEAN, LIMITS, OUT, ROOT

from goldbach_ci.worker.leck_bundle import discover_base_olean_dirs


async def smoke():
    names = sorted(json.loads((ROOT / "goals.json").read_text()))
    source = ROOT / "Consumer.lean"
    source.write_text("".join(f"import {m}\n" for m in names) + "".join(f"#check {m}\n" for m in names))
    result = await BOX.run(
        [LEAN, "-j1", "--tstack=400000", str(source)], cwd=ROOT,
        env={"LEAN_PATH": os.pathsep.join(map(str, [OUT, *discover_base_olean_dirs(BASE)]))},
        readonly_paths=[OUT, BASE, source], readwrite_paths=[ROOT / "scratch"],
        limits=LIMITS, timeout_s=1200, runtime_max_s=1200,
    )
    if result.returncode or any(n not in result.stdout for n in names):
        raise RuntimeError(result.stderr + result.stdout)
    print("imported", names)


if __name__ == "__main__":
    asyncio.run(smoke())
