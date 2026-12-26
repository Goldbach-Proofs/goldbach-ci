#!/usr/bin/env python3
"""Add a dependency-closed Lean cache to a background-build source archive."""

from __future__ import annotations

import argparse
import hashlib
import io
import tarfile
import tempfile
from graphlib import TopologicalSorter
from pathlib import Path

from goldbach_ci.shared.policy import parse_imports_fast
from goldbach_ci.shared.project_build import BUILD_ARTIFACT_SUFFIXES, CheckpointModule, ProjectCheckpoint, module_path


def write_artifact(archive_path: Path, parts: list[Path]) -> str:
    with tarfile.open(archive_path, "w:") as archive:
        for part, suffix in zip(parts, BUILD_ARTIFACT_SUFFIXES, strict=True):
            if not part.is_file():
                continue
            member = tarfile.TarInfo(suffix)
            member.size = part.stat().st_size
            with part.open("rb") as contents:
                archive.addfile(member, contents)
    with archive_path.open("rb") as contents:
        return hashlib.file_digest(contents, "sha256").hexdigest()


def pack(source: Path, cache: Path, output: Path, baseline: str, targets: list[str], rebuild: set[str]) -> int:
    imports: dict[str, list[str]] = {}
    source_hashes: dict[str, str] = {}
    with tarfile.open(source, "r:gz") as archive:
        for entry in archive:
            if entry.isdir():
                continue
            # GNU tar commonly prefixes paths with './'. The resulting pack uses canonical paths.
            path = Path(entry.name)
            name = ".".join(path.with_suffix("").parts)
            if (not entry.isfile() or entry.issparse() or path.suffix != ".lean"
                    or module_path(name).with_suffix(".lean") != path or name in imports):
                raise ValueError(f"invalid or duplicate source: {entry.name}")
            contents = archive.extractfile(entry)
            if contents is None:
                raise ValueError(f"missing source: {entry.name}")
            with contents:
                data = contents.read()
            imports[name] = parse_imports_fast(data.decode("utf-8"))
            source_hashes[name] = hashlib.sha256(data).hexdigest()

    selected = set() if targets else set(imports)
    pending = list(targets)
    while pending:
        name = pending.pop()
        if name not in imports:
            raise ValueError(f"unknown target: {name}")
        if name not in selected:
            selected.add(name)
            pending.extend(dep for dep in imports[name] if dep in imports)
    graph = {name: sorted(set(imports[name]) & selected) for name in sorted(selected)}
    if unknown := rebuild - selected:
        raise ValueError(f"rebuild modules are outside the selected graph: {', '.join(sorted(unknown))}")

    with tempfile.TemporaryDirectory(prefix="background-checkpoint-") as temporary:
        artifact = Path(temporary) / "module.tar"
        modules: dict[str, CheckpointModule] = {}
        cache_parts: dict[str, list[Path]] = {}
        for name in TopologicalSorter(graph).static_order():
            if name in rebuild or any(dep not in modules for dep in graph[name]):
                continue
            base = cache / module_path(name)
            parts = [base.with_suffix(suffix) for suffix in BUILD_ARTIFACT_SUFFIXES]
            if parts[0].is_file():
                cache_parts[name] = parts
                modules[name] = CheckpointModule(
                    source_sha256=source_hashes[name], artifact_sha256=write_artifact(artifact, parts),
                )
        manifest = ProjectCheckpoint(baseline=baseline, modules=modules)
        with output.open("xb") as destination:
            try:
                with tarfile.open(fileobj=destination, mode="w:gz", compresslevel=1) as archive:
                    data = manifest.model_dump_json().encode("utf-8")
                    entry = tarfile.TarInfo("checkpoint.json")
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))
                    with tarfile.open(source, "r:gz") as sources:
                        for item in sources:
                            path = Path(item.name)
                            if item.isdir() or ".".join(path.with_suffix("").parts) not in selected:
                                continue
                            entry = tarfile.TarInfo(path.as_posix())
                            entry.size = item.size
                            contents = sources.extractfile(item)
                            if contents is None:
                                raise ValueError(f"missing source: {item.name}")
                            with contents:
                                archive.addfile(entry, contents)
                    for name, parts in cache_parts.items():
                        digest = write_artifact(artifact, parts)
                        if digest != modules[name].artifact_sha256:
                            raise ValueError(f"artifact changed while packing: {name}")
                        entry = tarfile.TarInfo(f"checkpoint/{module_path(name).with_suffix('.tar').as_posix()}")
                        entry.size = artifact.stat().st_size
                        with artifact.open("rb") as contents:
                            archive.addfile(entry, contents)
            except BaseException:
                output.unlink()
                raise
    return len(modules)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="gzip tar of Lean sources laid out by module name")
    parser.add_argument("cache", type=Path, help="Lake .lake/build/lib/lean directory or an extracted CI export")
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", required=True, help="background build baseline SHA-256")
    parser.add_argument("--target", action="append", default=[], help="include only this target and its imports")
    parser.add_argument("--rebuild", action="append", default=[], help="discard this module's cache and its dependents")
    args = parser.parse_args()
    try:
        count = pack(args.source, args.cache, args.output, args.baseline, args.target, set(args.rebuild))
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Packed {count} cached modules into {args.output}")


if __name__ == "__main__":
    main()
