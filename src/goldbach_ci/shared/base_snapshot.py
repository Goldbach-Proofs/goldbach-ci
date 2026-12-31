"""Trusted, immutable snapshots on the shared CI volume. Never unpack a worker archive."""
import hashlib
import json
import re
from pathlib import Path

from .hashing import olean_part_paths, sha256_file
from .protocol import BaseSnapshotRef

GRH = "lean/Migrated/lsernau/grh-lean/grh_show_term/src"
# The provisioned Hangzhou seed was built from this exact tree.
SEED_GRH = "8e5673083e5d0871e08976a3c06ea925e80ada3b"
LOCKS = ("lean-toolchain", "lake-manifest.json")
LIB = Path("lean/.lake/build/lib/lean")
MODULE = re.compile(r"(?:Lib|New)(?:\.[A-Za-z_][A-Za-z_0-9]*)+|Main|Statements|ResearchSupport(?:\.Defs)?")
HEX = re.compile("[a-f0-9]{64}")


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def release_path(seed: Path, identity: str) -> Path:
    if not HEX.fullmatch(identity):
        raise ValueError("invalid snapshot identifier")
    return seed.parent / "base-snapshots" / identity


def inventory(root: Path) -> dict[str, str]:
    files = {}
    for path in (root / LIB).rglob("*"):
        if path.is_symlink():
            raise ValueError("unexpected base symlink")
        if not path.is_file():
            continue
        if path.stat().st_mode & 0o022:
            raise ValueError("mutable base artifact")
        files[path.relative_to(root).as_posix()] = sha256_file(path)
    return files


def check_release(seed: Path, ref: BaseSnapshotRef, *, full: bool = True) -> Path:
    root = release_path(seed, ref.snapshot_id)
    if root.is_symlink() or root.stat().st_mode & 0o022:
        raise ValueError("unsafe release")
    raw = (root / "receipt.json").read_bytes()
    if len(raw) != ref.size_bytes or hashlib.sha256(raw).hexdigest() != ref.sha256:
        raise ValueError("receipt mismatch")
    receipt = json.loads(raw)
    if digest(receipt) != ref.snapshot_id or not HEX.fullmatch(receipt["leck"]):
        raise ValueError("snapshot identity mismatch")
    if (root / "lean/.lake/packages").resolve(strict=True) != (seed / "lean/.lake/packages").resolve(strict=True):
        raise ValueError("unexpected dependency path")
    if set(receipt["config"]) != {*LOCKS, "lakefile.toml"}:
        raise ValueError("incomplete configuration")
    for path in [root / LIB, *(root / LIB).parents]:
        if path == root:
            break
        if path.is_symlink() or path.stat().st_mode & 0o022:
            raise ValueError("unsafe release directory")
    manifest_path = root / "leck-manifest.json"
    if sha256_file(manifest_path) != receipt["leck"]:
        raise ValueError("Leck manifest mismatch")
    manifest = json.loads(manifest_path.read_bytes())
    names = set()
    covered = set()
    for entry in manifest["entries"]:
        name = entry["record"]["module"]
        if not MODULE.fullmatch(name) or name in names:
            raise ValueError("invalid Leck module")
        names.add(name)
        parts = olean_part_paths(root / LIB / Path(*name.split(".")).with_suffix(".olean"))
        for part, info in zip(parts, entry["parts"], strict=True):
            key = part.relative_to(root).as_posix()
            if receipt["files"][key] != info["sha256"]:
                raise ValueError("Leck part mismatch")
            covered.add(key)
        covered.add(parts[0].with_suffix(".ir").relative_to(root).as_posix())
    if names != set(manifest["targets"]) or receipt["files"].keys() - covered:
        raise ValueError("unverified base module")
    for name, expected in receipt["config"].items():
        if name not in (*LOCKS, "lakefile.toml") or sha256_file(root / "lean" / name) != expected:
            raise ValueError("configuration mismatch")
    for name in LOCKS:
        if sha256_file(seed / "lean" / name) != receipt["config"][name]:
            raise ValueError("seed dependencies changed")
    if (root / "BASELINE_IDENTITY").read_text().strip() != ref.snapshot_id:
        raise ValueError("incorrect Leck cache namespace")
    for name in ("ResearchSupport", "ResearchSupport/Defs", "Main", "Statements"):
        if not (root / LIB / (name + ".olean")).is_file():
            raise ValueError("incomplete base")
    if full and inventory(root) != receipt["files"]:
        raise ValueError("base artifact mismatch")
    return root
