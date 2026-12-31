"""Audit every locally built module before the owner merge gate."""
import asyncio
import json
import sys
from pathlib import Path

from owner_build import BASE, BOX, LEAN, LIMITS, OUT, ROOT, graph

from goldbach_ci.shared.policy import parse_imports_fast


async def audit(partial=False):
    helper = Path(__file__).resolve().with_name("OwnerAudit.lean")
    files, _ = graph()
    work = ROOT / "audit-source"
    work.mkdir(exist_ok=True)
    work.chmod(0o777)
    entries = []
    for mod, f in sorted(files.items()):
        path = OUT / Path(*mod.split(".")).with_suffix(".olean")
        if partial and not path.is_file():
            continue
        entries.append(dict(path=str(path), imports=parse_imports_fast(f.read_text(encoding="utf8"))))
    report = ROOT / ("preview.jsonl" if partial else "audit.jsonl")
    extensions = set()
    with report.open("w") as log:
        for i in range(0, len(entries), 250):
            batch = entries[i:i + 250]
            request = ROOT / "audit-input.json"
            request.write_text(json.dumps(batch))
            result = await BOX.run([LEAN, "--run", str(helper), str(request)], cwd=work,
                                   env={"PATH":"/usr/bin:/bin"}, readonly_paths=[helper, request, OUT, BASE],
                                   readwrite_paths=[work], limits=LIMITS, timeout_s=900, runtime_max_s=900)
            if result.returncode:
                raise RuntimeError((result.stderr + result.stdout)[-1200:])
            rows = [json.loads(line) for line in result.stdout.splitlines()]
            if [r["path"] for r in rows] != [r["path"] for r in batch]:
                raise ValueError("incomplete module audit")
            for row in rows:
                extensions.update(row["extensions"])
                print(json.dumps(row), file=log)
                if row["issues"]:
                    raise ValueError((row["path"], row["issues"][:5]))
            print("audited", i + len(batch))
    print("extensions", sorted(extensions))


if __name__ == "__main__":
    asyncio.run(audit("--preview" in sys.argv))
