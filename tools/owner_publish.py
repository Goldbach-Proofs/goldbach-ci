"""Promote checked local outputs after a successful GitHub merge."""
import json
import os
import re
import tempfile
from pathlib import Path

from goldbach_ci.shared.hashing import sha256_file
from goldbach_ci.worker.owner_packs import PACKS


def publish(job: Path, sha: str, packs: Path = PACKS):
    if not re.fullmatch("[0-9a-f]{40}", sha) or not json.loads((job / "merged.json").read_text())["merged"]:
        raise ValueError("missing successful merge")
    results = json.loads((job / "results.json").read_text())
    if not results or results.keys() != json.loads((job / "goals.json").read_text()).keys():
        raise ValueError("incomplete proof receipt")
    entries = {n: result["entry_sha256"] for n, result in results.items()}
    sources = {}
    support = {}
    packs.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=packs.parent) as tmp:
        stage = Path(tmp) / sha
        stage.mkdir()
        for f in (job / "src").rglob("*.lean"):
            rel = f.relative_to(job / "src").with_suffix("")
            name = ".".join(rel.parts)
            sources[name] = sha256_file(f)
            if name in entries:
                if entries[name] != sources[name]:
                    raise ValueError("changed entry")
                continue
            dest = stage / "out" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            support[name] = []
            for ext in (".olean", ".olean.private", ".olean.server", ".ir"):
                src = job / "out" / rel.with_suffix(ext)
                if ext != ".olean" and not src.exists():
                    continue
                if src.is_symlink() or not src.is_file():
                    raise ValueError("missing regular artifact")
                src.chmod(0o444)
                os.link(src, dest.with_suffix(ext))
                support[name].append(ext)
        if not entries.keys() <= sources.keys():
            raise ValueError("missing entry")
        (stage / "index.json").write_text(json.dumps(dict(entries=entries, sources=sources, support=support)))
        stage.rename(packs / sha)
