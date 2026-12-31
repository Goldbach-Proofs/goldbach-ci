"""Extract registered, non-task assembly sources from Git objects, never a checkout."""

import hashlib
import json
import re
import subprocess
from graphlib import TopologicalSorter
from pathlib import Path

from goldbach_ci.shared.policy import parse_imports_fast, strip_lean_comments

MAX_FILES = 50_000
MAX_BYTES = 512 * 1024**2
MAX_CLOSURE = 1024
LOCKS = {"lean/lean-toolchain", "lean/lake-manifest.json", "lean/lakefile.toml"}
OID = re.compile(r"[0-9a-f]{40}")
IDENT = r"[A-Za-z_][A-Za-z_0-9]*"
MODULE = re.compile(rf"{IDENT}(?:\.{IDENT})*")
META = re.compile(r"research/reference-proofs/[a-z0-9][a-z0-9-]*/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:md|txt|lean|py|json)")
WORKFLOW = ".github/workflows/langlands-assembly.yml"
IMPORT = re.compile(rf"(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?({MODULE.pattern})")


def _git(repo, *args):
    return ["git", "--no-replace-objects", "--git-dir", str(repo), *args]


def _read(repo, *args):
    return subprocess.check_output(_git(repo, *args), timeout=600)


def _path(name):
    return "lean/" + name.replace(".", "/") + ".lean"


def _plan(repo, spec):
    base, head = spec["base"], spec["head"]
    if not all(isinstance(s, str) and OID.fullmatch(s) for s in (base, head)):
        raise ValueError("full commit IDs required")
    if type(spec["pr"]) is not int or spec["pr"] <= 0:
        raise ValueError("invalid PR number")
    prefix = spec["assembly_root"]
    if not isinstance(prefix, str) or not MODULE.fullmatch(prefix) or not prefix.startswith("Conjectures."):
        raise ValueError("invalid assembly root")
    metadata = spec.get("metadata", {})
    if not isinstance(metadata, dict) or any(
        not isinstance(p, str) or (p != WORKFLOW and not META.fullmatch(p)) or not isinstance(h, str) or not OID.fullmatch(h)
        for p, h in metadata.items()
    ):
        raise ValueError("invalid metadata scope or blob ID")
    for ref in (base, head):
        if _read(repo, "cat-file", "-t", ref).strip() != b"commit":
            raise ValueError("expected commit")
    _read(repo, "merge-base", "--is-ancestor", base, head)
    diff = _read(repo, "diff", "--no-ext-diff", "--no-renames", "--raw", "--no-abbrev", "-z", base, head).split(b"\0")
    if not 1 < len(diff) <= 2 * MAX_FILES + 1 or diff[-1]:
        raise ValueError("empty or excessive change set")
    additions, pinned = {}, set()
    for meta, path in zip(diff[:-1:2], diff[1::2], strict=True):
        before, after, _, oid, status = meta.decode("ascii").split()
        path = path.decode("ascii")
        if after != "100644" or not OID.fullmatch(oid):
            raise ValueError("not a regular file")
        if path in metadata:
            if metadata[path] != oid or status not in {"A", "M"}:
                raise ValueError("metadata mismatch")
            pinned.add(path)
            continue
        name = path.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
        if (before != ":000000" or status != "A" or not MODULE.fullmatch(name)
                or not name.startswith(prefix + ".") or _path(name) != path):
            raise ValueError(f"not an assembly addition: {path}")
        additions[name] = oid
    if pinned != metadata.keys():
        raise ValueError("unused metadata pin")
    groups = spec["groups"]
    if not isinstance(groups, list) or not groups or not all(isinstance(g, list) and g for g in groups):
        raise ValueError("nonempty groups required")
    entries = [n for group in groups for n in group]
    if len(entries) != len(additions) or not all(isinstance(n, str) for n in entries) or set(entries) != additions.keys():
        raise ValueError("groups must partition exactly the new modules")
    return additions, pinned


def _dependencies(data):
    text = data.decode("utf-8")
    if "\x00" in text or "\ufeff" in text:
        raise ValueError("invalid source encoding")
    imports = []
    for line in strip_lean_comments(text).splitlines():
        if re.match(r"\s*(?:(?:public|meta)\s+)*import\b", line):
            match = IMPORT.fullmatch(line.strip())
            if not match:
                raise ValueError("malformed import")
            name = match[1]
            if not name.startswith("Conjectures.") and name.split(".")[0] not in {"Init", "Lean", "Std", "Mathlib"}:
                raise ValueError(f"unknown import: {name}")
            imports.append(name)
    if imports != parse_imports_fast(text):
        raise ValueError("ambiguous import header")
    return {n for n in imports if n.startswith("Conjectures.")}


def _base_blobs(repo, base):
    # Resolve modes as well as hashes: a symlink also has type blob in Git.
    tree = _read(repo, "ls-tree", "-r", "-z", base, "--", "lean/Conjectures")
    blobs = {}
    for row in tree.split(b"\0")[:-1]:
        attr, path = row.split(b"\t", 1)
        if attr.startswith(b"100644 blob ") and path.endswith(b".lean"):
            blobs[path] = attr.split()[-1]
    return blobs


def _sources(repo, base, additions):
    blobs = _base_blobs(repo, base)
    graph, sources = {}, {}
    pending = set(additions)
    total = 0
    with subprocess.Popen(_git(repo, "cat-file", "--batch"), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        while pending:
            name = pending.pop()
            oid = additions[name].encode() if name in additions else blobs.get(_path(name).encode())
            if not oid:
                raise ValueError(f"missing regular base source: {name}")
            proc.stdin.write(oid + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[:2] != [oid, b"blob"]:
                raise ValueError("invalid Git blob")
            length = int(header[2])
            total += length
            if length < 0 or total > MAX_BYTES:
                raise ValueError("source byte budget")
            data = proc.stdout.read(length)
            if len(data) != length or proc.stdout.read(1) != b"\n":
                raise ValueError("incomplete Git object stream")
            sources[name] = data
            graph[name] = _dependencies(data)
            if name not in additions and graph[name] & additions.keys():
                raise ValueError("base module depends on new source")
            pending.update(dep for dep in graph[name] if dep not in graph)
            if len(graph) + len(pending) > MAX_FILES:
                raise ValueError("source file budget")
        proc.stdin.close()
    if proc.returncode:
        raise ValueError("Git object read failed")
    return sources, graph


def _batches(graph, groups):
    # Traverse iteratively and stop at the first over-budget closure. Do not
    # retain a transitive set for every node in a potentially large graph.
    tuple(TopologicalSorter(graph).static_order())
    for group in groups:
        batch = set()
        for entry in group:
            seen, pending = set(), {entry}
            while pending:
                name = pending.pop()
                seen.add(name)
                pending.update(graph[name] - seen)
                if len(seen) + len(pending) > MAX_CLOSURE:
                    raise ValueError(f"closure too large: {entry}")
            batch.update(seen)
        yield batch


def prepare(repo: Path, spec: dict, root: Path) -> list[str]:
    """Freeze the exact PR delta, base inputs and per-batch source manifests."""
    if root.is_symlink() or any(p.name != "source.git" or p.is_symlink() or not p.is_dir() for p in root.iterdir()):
        raise ValueError("expected fresh controller-owned job directory")
    additions, pins = _plan(repo, spec)
    sources, graph = _sources(repo, spec["base"], additions)
    batches = []
    count = size = 0
    for batch in _batches(graph, spec["groups"]):
        count += len(batch)
        size += sum(len(sources[n]) for n in batch)
        if count > MAX_FILES or size > MAX_BYTES:
            raise ValueError("batch output budget")
        batches.append(batch)
    for i, batch in enumerate(batches):
        job = root / f"batch-{i}"
        job.mkdir()
        hashes = {}
        for name in sorted(batch):
            dst = job / "src" / _path(name).removeprefix("lean/")
            dst.parent.mkdir(parents=True, exist_ok=True)
            with dst.open("xb") as out:
                out.write(sources[name])
            hashes[name] = hashlib.sha256(sources[name]).hexdigest()
        manifest = {"exports": spec["groups"][i], "sources": hashes}
        (job / "batch.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return sorted(LOCKS | pins | {_path(n) for n in sources})
