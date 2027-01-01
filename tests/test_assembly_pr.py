import hashlib
import hmac
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import assembly_pr as gate  # noqa: E402

HEAD = 'a' * 40
BASE = 'b' * 40
TIP = 'c' * 40
MERGE = 'd' * 40
ROOT = 'Conjectures.Example.Assembly'
MOD = ROOT + '.Part'
SPEC = dict(pr=42, head=HEAD, base=BASE, assembly_root=ROOT, metadata={}, groups=[[MOD]])
PR = dict(number=42, head=dict(sha=HEAD), user=dict(id=gate.OWNER), draft=False, state='open', merged=False,
          base=dict(ref='main', repo=dict(full_name=gate.REPO, owner=dict(id=gate.OWNER))),
          mergeable=True, mergeable_state='clean')
REVIEW = dict(id=8, user=dict(id=gate.OWNER), commit_id=HEAD, state='COMMENTED', body=gate.command(SPEC))


def test_owner_review_binds_plan_head_and_author():
    assert gate.approval(PR, [REVIEW], SPEC) == 8
    other = dict(PR, user=dict(id=2))
    assert gate.approval(other, [dict(REVIEW, state='APPROVED')], SPEC) == 8
    for pr, rev, spec in [
        (other, [REVIEW], SPEC), (PR, [], SPEC), (dict(PR, draft=True), [REVIEW], SPEC),
        (dict(PR, number=3), [REVIEW], SPEC), (dict(PR, head=dict(sha=BASE)), [REVIEW], SPEC),
        (PR, [dict(REVIEW, user=dict(id=2))], SPEC), (PR, [dict(REVIEW, commit_id=BASE)], SPEC),
        (PR, [REVIEW, dict(REVIEW, state='DISMISSED')], SPEC),
        (PR, [REVIEW, dict(REVIEW, body='withdraw')], SPEC),
        (PR, [REVIEW], dict(SPEC, metadata={'README': BASE})),
        (PR, [REVIEW], dict(SPEC, groups=[[MOD + 'Other']]))]:
        with pytest.raises(ValueError):
            gate.approval(pr, rev, spec)


def test_receipt_only_after_clean_pinned_merge(tmp_path, monkeypatch):
    monkeypatch.setenv('CI_WEB_TOKEN', 'test-only')
    monkeypatch.setattr(gate, 'validate_tip', lambda *_: TIP)
    monkeypatch.setattr(gate, 'fetch', lambda *_: MERGE)
    monkeypatch.setattr(gate, 'git', lambda _, op, *args: f'{TIP} {HEAD}'.encode() if op == 'show' else b'')
    monkeypatch.setattr(gate, 'unchanged', lambda *_: None)
    api = Mock()
    api.main_tip.return_value = TIP
    api.api.return_value = dict(merged=True, sha=MERGE)
    report = dict(exports={MOD: 'a' * 64}, support={}, audit_sha256='b' * 64)
    args = (api, SPEC, tmp_path, [], 8, gate.OWNER, report)
    for pr, decision in [(PR, 9), (dict(PR, mergeable_state='unstable'), 8), (dict(PR, user=dict(id=5)), 8)]:
        monkeypatch.setattr(gate, 'check', Mock(return_value=(pr, decision)))
        with pytest.raises(ValueError):
            gate.merge_and_sign(*args)
        api.api.assert_not_called()
        assert not (tmp_path / 'receipt.signed').exists()
    monkeypatch.setattr(gate, 'check', Mock(return_value=(PR, 8)))
    gate.merge_and_sign(*args)
    api.api.assert_called_once_with('/merge', json={'sha': HEAD, 'merge_method': 'merge'})
    tag, body = (tmp_path / 'receipt.signed').read_bytes().split(b'\n', 1)
    assert tag == hmac.new(b'test-only', b'goldbach-assembly-v1\0' + body, hashlib.sha256).hexdigest().encode()
    assert json.loads(body)['merge'] == MERGE


def test_batch_report_must_cover_every_source(tmp_path, monkeypatch):
    batch = tmp_path / 'batch-0'
    batch.mkdir()
    req = dict(exports=[MOD], sources={MOD: 'd' * 64, 'Conjectures.X.Y': 'c' * 64})
    (batch / 'batch.json').write_bytes(gate.canonical(req))
    monkeypatch.setattr(gate.subprocess, 'run', Mock())
    good = dict(req, verdict='accepted', manifest={'module': MOD})
    for report in [dict(good, verdict='error'), dict(good, sources={}), dict(good, manifest={}), dict(good, exports=[])]:
        (batch / 'verified.json').write_bytes(gate.canonical(report))
        with pytest.raises(ValueError):
            gate.run_batches(tmp_path, SPEC)
    (batch / 'verified.json').write_bytes(gate.canonical(good))
    result = gate.run_batches(tmp_path, SPEC)
    assert result['support'] == {'Conjectures.X.Y': 'c' * 64}
    assert result['exports'] == {MOD: 'd' * 64}


def test_short_review_uses_immutable_commit_and_owner():
    short = dict(REVIEW, body="/approve")
    trailer = gate.plan_trailer(SPEC)
    assert trailer == gate.plan_trailer(dict(SPEC, head=TIP))
    commit = dict(sha=HEAD, message="Add assembly\n\n" + trailer + "\n")
    read = Mock(return_value=commit)
    assert gate.approval(PR, [short], SPEC, read_commit=read) == 8
    read.assert_called_once_with("/git/commits/" + HEAD)
    other = dict(PR, user=dict(id=23))
    assert gate.approval(other, [dict(short, state="APPROVED")], SPEC, read_commit=read) == 8
    stranger = dict(short, user=dict(id=23))
    with pytest.raises(ValueError):
        gate.approval(PR, [stranger], SPEC, read_commit=read)
    assert gate.approval(PR, [short, stranger], SPEC, read_commit=read) == 8
    for item in [dict(short, commit_id=TIP),
                 dict(short, body="/approve ok"), dict(short, state="DISMISSED"),
                 dict(short, body=None), dict(short, body="/approve\n/approve")]:
        with pytest.raises(ValueError):
            gate.approval(PR, [short, item], SPEC, read_commit=read)
    with pytest.raises(ValueError):
        gate.approval(other, [short], SPEC, read_commit=read)
    for spec in [dict(SPEC, base=TIP), dict(SPEC, metadata={"a": TIP}),
                 dict(SPEC, groups=[[MOD, MOD]]), dict(SPEC, assembly_root=ROOT+"Extra")]:
        with pytest.raises(ValueError):
            gate.approval(PR, [short], spec, read_commit=read)
    for bad in [dict(commit, sha=TIP), dict(commit, message=""), dict(commit, message=trailer+"\n"+trailer),
                dict(commit, message=trailer+"\nmore"), dict(commit, message=trailer[:-1])]:
        with pytest.raises(ValueError):
            gate.approval(PR, [short], SPEC, read_commit=Mock(return_value=bad))


def test_short_review_rechecked_after_merge():
    api = Mock()
    api.api.side_effect = [dict(PR, merged=True, merge_commit_sha=MERGE), [dict(REVIEW, body="/approve")],
                           dict(sha=HEAD, message=gate.plan_trailer(SPEC))]
    assert gate.check(api, SPEC, merged=MERGE)[1] == REVIEW["id"]
    api.api.assert_called_with("/git/commits/" + HEAD)
