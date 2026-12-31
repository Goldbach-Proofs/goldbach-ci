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
                   *, imports=(), base_dir: Path | None = None) -> list[str]:
    selected = {MODULES[m] for m in imports if m in MODULES}
    required = {name: REGISTRY[name][1] for name in selected}
    folders = {f"{name}-{rev}": name for name, (rev, _, _) in REGISTRY.items()}
    # Owner PR packs use the original head SHA, standalone packs include the library name.
    owners = {rev: name for name, (rev, _, _) in REGISTRY.items()
              if sum(item[0] == rev for item in REGISTRY.values()) == 1}
    if not required and (not hashes or not root.is_dir()):
        return []
    attached = {}
    for index in sorted(root.glob("*/index.json")):
        folder = index.parent.name
        library = folders.get(folder, owners.get(folder))
        expected = required.pop(library, None)
        if folder in folders and not expected:
            continue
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
    # Lean resolves a root namespace in the first matching search directory.
    # GLN supplies ResearchSupport.DeltaGln, so expose the two trusted siblings
    # here too. They remain baseline modules, never submitted Leck targets.
    if base_dir is not None and any(m.startswith("ResearchSupport.") for m in attached):
        from ..shared.base_snapshot import LIB
        from ..shared.hashing import olean_part_paths

        for name in ("ResearchSupport", "ResearchSupport.Defs"):
            rel = Path(*name.split("."))
            path = base_dir / LIB / rel.with_suffix(".olean")
            parts = olean_part_paths(path)
            if path.with_suffix(".ir").exists():
                parts.append(path.with_suffix(".ir"))
            for part in parts:
                if part.is_symlink() or not part.is_file() or part.stat().st_mode & 0o022:
                    raise ValueError(f"unprotected baseline artifact {name}")
                os.link(part, out / rel.parent / part.name)
    return sorted(attached)
