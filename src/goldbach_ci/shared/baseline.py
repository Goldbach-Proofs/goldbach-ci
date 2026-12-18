"""Immutable, operator-installed Lean baselines for restricted verification."""

from __future__ import annotations

import hashlib
import json
import os
import re
from functools import cache
from pathlib import Path

BASELINE_ID = re.compile(r"[0-9a-f]{64}\Z")
MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*\Z")
CORE_MODULES = ("Init", "Lean", "Std")
LEAN_COMMIT = "611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9"
OLEAN_ROOT = Path("lean/.lake/build/lib/lean")
ARTIFACT_SUFFIXES = frozenset({".olean", ".olean.private", ".olean.server", ".ir"})


def is_core_import(module: str) -> bool:
    return module.split(".", 1)[0] in CORE_MODULES


def baseline_directory() -> Path:
    return Path(os.environ.get("GOLDBACH_CI_BASELINES_DIR", "/var/lib/goldbach-ci-v4/baselines"))


@cache
def baseline_manifest(root: Path, identity: str) -> dict:
    if not BASELINE_ID.fullmatch(identity):
        raise ValueError("invalid baseline identity")
    content = (root / identity / "baseline.json").read_bytes()
    if hashlib.sha256(content).hexdigest() != identity:
        raise ValueError("baseline manifest digest mismatch")
    manifest = json.loads(content)
    if (
        manifest.get("schema_version") != 1
        or manifest.get("toolchain") != "leanprover/lean4:v4.36.0"
        or manifest.get("lean_commit") != LEAN_COMMIT
    ):
        raise ValueError("unsupported baseline manifest")
    modules = manifest["modules"]
    for module, data in modules.items():
        if (
            not MODULE_NAME.fullmatch(module)
            or is_core_import(module)
            or module.split(".", 1)[0] in ("Mathlib", "Conjectures")
        ):
            raise ValueError(f"invalid baseline module {module}")
        for dependency in data["imports"]:
            if not is_core_import(dependency) and dependency not in modules:
                raise ValueError(f"unapproved import {dependency} in baseline module {module}")
    return manifest


def installed_baselines() -> list[str]:
    root = baseline_directory()
    if not root.is_dir():
        return []
    identities = []
    for path in root.iterdir():
        if not BASELINE_ID.fullmatch(path.name):
            continue
        try:
            installed_baseline(root, path.name)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        identities.append(path.name)
    return sorted(identities)


def installed_baseline(root: Path, identity: str) -> Path:
    baseline_manifest(root, identity)
    path = root / identity
    if (path / "BASELINE_IDENTITY").read_text(encoding="ascii").strip() != identity:
        raise ValueError("baseline artifact identity mismatch")
    if not (path / OLEAN_ROOT).is_dir():
        raise ValueError("baseline artifact directory is missing")
    return path


def verification_base(identity: str, work_dir: Path) -> Path:
    if identity:
        return installed_baseline(baseline_directory(), identity)
    # Pass an explicit, empty base search path even with archived dependencies.
    # Leck can otherwise interpret the dynamic search path as the trusted base.
    core_base = work_dir / "lean-core-baseline"
    (core_base / OLEAN_ROOT).mkdir(parents=True, exist_ok=True)
    return core_base
