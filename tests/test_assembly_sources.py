import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

loader = importlib.util.spec_from_file_location("assembly_sources", Path(__file__).parents[1] / "tools/assembly_sources.py")
sources = importlib.util.module_from_spec(loader)
loader.loader.exec_module(sources)
PREFIX = "Conjectures.Sample.Assembly"
A, B, C = (PREFIX + "." + n for n in "ABC")
DEP = "Conjectures.Sample.Shared"
LEAF = "Conjectures.Sample.Leaf"
NOTE = "research/reference-proofs/sample/readme.md"


def rel(module):
    return "lean/" + module.replace(".", "/") + ".lean"


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "source.git"
    root = tmp_path / "out"
    root.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(repo)], check=True)

    def git(*args, data=b""):
        return subprocess.check_output(
            ["git", "--git-dir", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            input=data,
        ).decode().strip()

    def commit(files, parent=None):
        for path, (mode, content) in files.items():
            blob = git("hash-object", "-w", "--stdin", data=content.encode())
            git("update-index", "--add", "--cacheinfo", mode, blob, path)
        tree = git("write-tree")
        return git("commit-tree", tree, "-m", "fixture", *(["-p", parent] if parent else []))

    def build(*, extra=None, body=None, leaf_mode="100644", note=NOTE):
        base = commit({
            rel(LEAF): (leaf_mode, "import Mathlib\n"),
            rel(DEP): ("100644", f"/- intro /- nested -/ -/\nmodule\npublic import {LEAF}\n"),
        })
        head = commit({
            rel(A): ("100644", body if body is not None else f"import {C}\nimport {DEP}\n"),
            rel(B): ("100644", f"import {DEP}\n"),
            rel(C): ("100644", "import Lean\n"),
            note: ("100644", "not executable"),
            **(extra or {}),
        }, base)
        meta = {note: git("rev-parse", f"{head}:{note}")}
        return dict(base=base, head=head, pr=123, metadata=meta, groups=[[A], [B, C]], assembly_root=PREFIX)

    return repo, root, build


@pytest.mark.parametrize("note", [NOTE, "research/reference-proofs/sample/a.py", sources.WORKFLOW])
def test_batches_are_complete_and_metadata_never_extracted(project, note):
    repo, root, build = project
    spec = build(note=note)
    pinned = sources.prepare(repo, spec, root)
    assert pinned == sorted({rel(n) for n in (A, B, C, DEP, LEAF)} | {note} | sources.LOCKS)
    for i, names in enumerate(({A, C, DEP, LEAF}, {B, C, DEP, LEAF})):
        job = root / f"batch-{i}"
        manifest = json.loads((job / "batch.json").read_bytes())
        assert manifest["exports"] == spec["groups"][i]
        assert set(manifest["sources"]) == names
        assert {p.relative_to(job).as_posix() for p in job.rglob("*") if p.is_file()} == (
            {"batch.json"} | {"src/" + rel(n)[5:] for n in names}
        )
        for name in names:
            data = (job / "src" / rel(name)[5:]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == manifest["sources"][name]
    with pytest.raises(ValueError, match="fresh"):
        sources.prepare(repo, spec, root)


@pytest.mark.parametrize("change", [
    {"groups": []}, {"groups": [[A, B, C], []]}, {"groups": [[A, B]]}, {"groups": [[A, A, C]]},
    {"groups": [[A, B, LEAF]]}, {"assembly_root": "Conjectures..Sample"}, {"assembly_root": "Conjectures"},
    {"metadata": {}}, {"metadata": {NOTE: "a" * 40}}, {"pr": 0}, {"head": "HEAD"}, {"base": "-v"},
])
def test_exact_registration(project, change):
    repo, root, build = project
    with pytest.raises(ValueError):
        sources.prepare(repo, build() | change, root)
    assert not list(root.iterdir())


@pytest.mark.parametrize("kwargs", [
    {"body": "import Bad.Library"}, {"body": "import Conjectures.Hole"}, {"body": "import Conjectures.X../Y"},
    {"body": "import Mathlib import Other"}, {"body": "import Mathlib\npublic import Foo"},
    {"body": f"import {A}"}, {"leaf_mode": "120000"}, {"leaf_mode": "100755"},
    {"extra": {rel(A): ("120000", "elsewhere")}}, {"extra": {rel(LEAF): ("100644", "import Lean\n")}},
    {"extra": {rel(DEP + ".Extra"): ("100644", "import Mathlib")}},
    {"note": ".github/workflows/other.yml"}, {"note": "research/reference-proofs/sample/scripts/a.sh"},
    {"note": "lean/Conjectures/Other.lean"},
])
def test_reject_unknown_import_cycle_nonregular_or_out_of_scope(project, kwargs):
    repo, root, build = project
    spec = build(**kwargs)
    with pytest.raises(ValueError):
        sources.prepare(repo, spec, root)
    assert not list(root.iterdir())


@pytest.mark.parametrize(("key", "limit"), [("MAX_CLOSURE", 3), ("MAX_BYTES", 8), ("MAX_FILES", 6)])
def test_enforce_per_module_and_combined_budgets(project, monkeypatch, key, limit):
    repo, root, build = project
    monkeypatch.setattr(sources, key, limit)
    with pytest.raises(ValueError):
        sources.prepare(repo, build(), root)
    assert not list(root.iterdir())
