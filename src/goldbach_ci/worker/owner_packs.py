"""Read-only support modules for owner-approved, merged community proofs.

The normal four entry modules are still fetched from the main graph. Support
modules are additional prepared Leck inputs, never part of the trusted baseline.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from ..shared.libraries import MODULES
from ..shared.libraries import PACKS as REGISTRY

PACKS = Path("/var/lib/goldbach-ci-v4/owner-packs")
MODULE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*")


def attach_support(hashes: dict[str, str], out: Path, reserved: set[str], root: Path = PACKS,
                   *, imports=()) -> list[str]:
    required = {REGISTRY[MODULES[m]][0]: REGISTRY[MODULES[m]][1] for m in imports if m in MODULES}
    if not required and (not hashes or not root.is_dir()):
        return []
    attached = {}
    for index in sorted(root.glob("*/index.json")):
        expected = required.pop(index.parent.name, None)
        if not expected and not hashes:
            continue
        raw = index.read_bytes()
        if expected and hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("library pack index mismatch")
        data = json.loads(raw)
        if not expected and not hashes.keys() & data["entries"].keys():
            continue
        for mod in hashes.keys() & data["entries"].keys():
            if hashes[mod] != data["entries"][mod]:
                raise ValueError(f"owner pack no longer matches {mod}")
        for name, parts in data["support"].items():
            if not MODULE.fullmatch(name) or name in reserved:
                raise ValueError(f"invalid or conflicting support module {name}")
            if name in hashes:
                if hashes[name] != data["sources"][name]:
                    raise ValueError(f"owner dependency changed: {name}")
                continue
            if name in attached:
                if attached[name] != data["sources"][name]:
                    raise ValueError(f"owner packs disagree on {name}")
                continue
            if ".olean" not in parts or not set(parts) <= {".olean", ".olean.server", ".olean.private", ".ir"}:
                raise ValueError("invalid owner artifact")
            rel = Path(*name.split("."))
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            for suffix in parts:
                src = index.parent / "out" / rel.with_suffix(suffix)
                if src.is_symlink() or not src.is_file() or src.stat().st_mode & 0o022:
                    raise ValueError(f"unprotected owner artifact {name}")
                os.link(src, out / rel.with_suffix(suffix))
            attached[name] = data["sources"][name]
    if required:
        raise ValueError(f"missing registered library packs: {sorted(required)}")
    return sorted(attached)
