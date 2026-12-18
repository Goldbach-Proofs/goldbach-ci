#!/usr/bin/env python3
"""Verify and atomically install an operator-provided Lean baseline archive."""

from __future__ import annotations

import argparse
import hashlib
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from goldbach_ci.shared.baseline import (
    ARTIFACT_SUFFIXES,
    BASELINE_ID,
    OLEAN_ROOT,
    baseline_directory,
    baseline_manifest,
)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_installation(parent: Path, identity: str) -> None:
    root = parent / identity
    manifest = baseline_manifest(parent, identity)
    if (root / "BASELINE_IDENTITY").read_text().strip() != identity:
        raise ValueError("baseline identity marker differs from the manifest")
    if (root / "lean/lean-toolchain").read_text().strip() != manifest["toolchain"]:
        raise ValueError("archive toolchain differs from the manifest")

    authorized = {Path("baseline.json"), Path("BASELINE_IDENTITY"), Path("lean/lean-toolchain")}
    for module, record in manifest["modules"].items():
        relative = Path(*module.split("."))
        project = record["project"]
        if project not in manifest["projects"] or Path(project).name != project or project in (".", ".."):
            raise ValueError(f"invalid source project for {module}")
        source_path = PurePosixPath(record["source_path"])
        if source_path.is_absolute() or ".." in source_path.parts or source_path.suffix != ".lean":
            raise ValueError(f"invalid source path for {module}")
        source = Path("sources") / project / source_path
        authorized.add(source)
        if digest(root / source) != record["source_sha256"]:
            raise ValueError(f"source digest mismatch for {module}")
        artifacts = record["artifacts"]
        if ".olean" not in artifacts or artifacts.keys() - ARTIFACT_SUFFIXES:
            raise ValueError(f"invalid artifact set for {module}")
        if (".olean.private" in artifacts) != (".olean.server" in artifacts):
            raise ValueError(f"incomplete split olean for {module}")
        for suffix, artifact in artifacts.items():
            path = OLEAN_ROOT / relative.with_suffix(suffix)
            authorized.add(path)
            if (root / path).stat().st_size != artifact["size"] or digest(root / path) != artifact["sha256"]:
                raise ValueError(f"artifact digest mismatch for {path}")

    for file in root.rglob("*"):
        relative = file.relative_to(root)
        if (len(relative.parts) == 3 and relative.parts[0] == "sources"
                and relative.parts[1] in manifest["projects"] and relative.name.startswith("LICENSE")):
            authorized.add(relative)
        if file.is_symlink() or (not file.is_dir() and relative not in authorized):
            raise ValueError(f"unexpected archive path {relative}")


def install(archive: Path, archive_sha256: str, identity: str, destination: Path) -> Path:
    if not BASELINE_ID.fullmatch(identity) or not BASELINE_ID.fullmatch(archive_sha256):
        raise ValueError("expected lowercase SHA-256 digests")
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / identity
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != archive_sha256:
            raise ValueError("archive digest mismatch")
        if target.exists():
            verify_installation(destination, identity)
            return target
        stream.seek(0)
        with tempfile.TemporaryDirectory(prefix=".install-", dir=destination) as work:
            stage = Path(work)
            extracted: set[PurePosixPath] = set()
            with tarfile.open(fileobj=stream, mode="r|zst") as package:
                for member in package:
                    path = PurePosixPath(member.name)
                    if path.parts[:1] != (identity,) or ".." in path.parts or path in extracted:
                        raise ValueError(f"unexpected archive entry {member.name}")
                    if not (member.isfile() or member.isdir()):
                        raise ValueError(f"unsupported archive entry {member.name}")
                    extracted.add(path)
                    package.extract(member, stage, filter="data")
            verify_installation(stage, identity)
            # Publish only the fully checked directory. Concurrent operators
            # cannot replace the nonempty directory installed by a peer.
            (stage / identity).rename(target)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--baseline-id", required=True)
    parser.add_argument("--directory", type=Path, default=baseline_directory())
    args = parser.parse_args()
    print(install(args.archive, args.archive_sha256, args.baseline_id, args.directory))


if __name__ == "__main__":
    main()
