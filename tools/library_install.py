"""Install a staged library only from a trusted master workspace, after registry review."""
import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

from goldbach_ci.shared.hashing import sha256_file
from goldbach_ci.shared.libraries import PACKS
from goldbach_ci.worker.owner_packs import MODULE
from goldbach_ci.worker.owner_packs import PACKS as DESTINATION


def install(name, job, destination=DESTINATION):
    revision, digest, count = PACKS[name]
    index = (job / "index.json").read_bytes()
    if hashlib.sha256(index).hexdigest() != digest:
        raise ValueError("unregistered candidate")
    record = json.loads((job / "receipt.json").read_text())
    data = json.loads(index)
    sources = data["sources"]
    if (data["entries"] or not sources or len(sources) != count or set(sources) != set(data["support"])
            or record["revision"] != revision or record["manifest"]["files_sha256"] != sources
            or set(record["manifest"]["axioms"]) - {"propext", "Quot.sound", "Classical.choice"}):
        raise ValueError("receipt mismatch")
    rows = [json.loads(line) for line in (job / "audit.jsonl").read_text().splitlines()]
    if (len(rows) != count or any(row["issues"] for row in rows)
            or {row["path"] for row in rows} != {str(job / "out" / Path(*n.split(".")).with_suffix(".olean"))
                                                 for n in sources}):
        raise ValueError("incomplete audit")
    destination.mkdir(exist_ok=True)
    final = destination / f"{name}-{revision}"
    if final.exists():
        raise FileExistsError(final)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir()
        for mod, extensions in data["support"].items():
            if (not MODULE.fullmatch(mod) or ".olean" not in extensions or
                    set(extensions) - {".olean", ".olean.private", ".olean.server", ".ir"}):
                raise ValueError("invalid module")
            rel = Path(*mod.split("."))
            if sha256_file(job / "src" / rel.with_suffix(".lean")) != sources[mod]:
                raise ValueError("source changed")
            (stage / "out" / rel.parent).mkdir(parents=True, exist_ok=True)
            for ext in extensions:
                src = job / "out" / rel.with_suffix(ext)
                if src.is_symlink() or not src.is_file() or src.stat().st_mode & 0o222:
                    raise ValueError(f"unprotected artifact {mod}")
                os.link(src, stage / "out" / rel.with_suffix(ext))
        (stage / "index.json").write_bytes(index)
        stage.rename(final)
    return final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", choices=PACKS)
    parser.add_argument("job", type=Path)
    args = parser.parse_args()
    print(install(args.name, args.job.resolve()))
