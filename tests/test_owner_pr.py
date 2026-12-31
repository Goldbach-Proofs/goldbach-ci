import importlib.util
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("owner_pr", Path(__file__).parents[1] / "tools/owner_pr.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
HEAD = "a" * 40
PR = {"state": "open", "draft": False, "head": {"sha": HEAD}, "user": {"id": 234},
      "base": {"repo": {"owner": {"id": gate.OWNER}, "full_name": gate.REPO}, "ref": "main", "sha": "b"*40},
      "mergeable": True, "mergeable_state": "clean"}
YES = {"user": {"id": gate.OWNER}, "state": "APPROVED", "commit_id": HEAD}


def test_only_latest_owner_decision_for_current_head():
    assert gate.approved(PR, [YES], HEAD)
    assert not gate.approved(PR, [], HEAD)
    assert not gate.approved(PR, [dict(YES, user={"id": 234})], HEAD)
    assert not gate.approved(PR, [dict(YES, commit_id="c"*40)], HEAD)
    for state in ("CHANGES_REQUESTED", "DISMISSED"):
        assert not gate.approved(PR, [YES, dict(YES, state=state)], HEAD)
    for change in [{"draft": True}, {"state": "closed"}, {"head": {"sha": "d"*40}},
                   {"base": dict(PR["base"], ref="dev")}]:
        assert not gate.approved(dict(PR, **change), [YES], HEAD)


def test_recheck_before_merge_and_compare_and_swap(monkeypatch):
    instance = object.__new__(gate.Gate)
    calls = []
    monkeypatch.setattr(instance, "api", lambda *args, **kw: calls.append((args, kw)) or {"merged": True})
    for pr in [None, dict(PR, mergeable_state="unstable"), dict(PR, mergeable=False)]:
        monkeypatch.setattr(instance, "check", lambda sha, p=pr: p)
        with pytest.raises(ValueError):
            instance.merge(HEAD, "b"*40, 234)
    assert not calls
    monkeypatch.setattr(instance, "check", lambda sha: PR)
    monkeypatch.setattr(instance, "main_tip", lambda: "c"*40)
    with pytest.raises(ValueError):
        instance.merge(HEAD, "b"*40, 234)
    assert not calls
    monkeypatch.setattr(instance, "main_tip", lambda: "b"*40)
    instance.merge(HEAD, "b"*40, 234)
    assert calls == [(("/merge",), {"json": {"sha": HEAD, "merge_method": "merge"}})]


def test_git_plan_frozen_statement_and_forbidden_edits(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], cwd=tmp_path).decode().strip()
    git("init", "-q")
    path = "research/problems/test/tasks/L-test.json"
    task = tmp_path / path
    task.parent.mkdir(parents=True)
    task.write_text('{"id":"L-test","statement":"True"}')
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    entry = tmp_path / "lean/Conjectures/Test/Example.lean"
    entry.parent.mkdir(parents=True)
    entry.write_text("import Mathlib\ntheorem Conjectures.Test.Example : True := trivial")
    git("add", ".")
    git("commit", "-qm", "proof")
    reg = {"base": base, "head": git("rev-parse", "HEAD"), "targets": {"Conjectures.Test.Example": path},
           "roots": ["lean/"]}
    repo = tmp_path / ".git"
    paths = gate.prepare(repo, reg, tmp_path)
    assert path in paths and (tmp_path / "src/Conjectures/Test/Example.lean").read_text() == entry.read_text()
    task.write_text("{}")
    git("commit", "-qam", "tamper")
    with pytest.raises(ValueError):
        gate.plan(repo, dict(reg, head=git("rev-parse", "HEAD")))
    with pytest.raises(ValueError):
        gate.unchanged(repo, base, git("rev-parse", "HEAD"), paths)
