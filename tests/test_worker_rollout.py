import json
import runpy
import sqlite3
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def release():
    return runpy.run_path(str(Path(__file__).parents[1] / 'scripts' / 'worker_rollout.py'))


def test_gate_only_accepts_current_successful_push(release):
    match = release['approved']
    sha = 'a' * 40
    run = dict(head_sha=sha, event='push', head_branch='main', status='completed', conclusion='success',
               path='.github/workflows/worker-release.yml', head_repository={'full_name': 'Goldbach-Proofs/goldbach-ci'})
    assert match(run, sha)
    for key in run:
        assert not match({**run, key: 'wrong'}, sha)


def test_audit_evidence(release, controller, monkeypatch, tmp_path):
    valid = release['matches']
    modules = [{'key': 'entry', 'artifact': 'a', 'role': 'entry', 'target': True}]
    plan = {'digest': 'c'*64, 'module_count': 1, 'modules': modules}
    report = dict(schema_version=2, outcome='verified', matches_goal=True, module_outcome='verified',
                  code='matched', modules=[dict(modules[0], state='reused')])
    call = dict(path='formal', invocation_key='key', goal_binding='d'*64, plan=plan, report=report, report_status='captured', exit_code=0,
                checker_build='a', replay_worker_build='b', termination='exit')
    events = {'started': dict(call, plan=None), 'plan': call, 'finished': call}
    assert valid(events, call, ['a', 'b'])
    assert not valid(events, call, ['b', 'a'])
    assert not valid({**events, 'plan': dict(call, plan={})}, call, ['a', 'b'])
    assert not valid({**events, 'started': dict(call, path='shadow')}, call, ['a', 'b'])
    controller.cfg['master_db'] = tmp_path / 'master.db'
    controller.since = 1
    controller.builds = ['a', 'b']
    call['registered_goal_sha256'] = 'a'*64
    audit = dict(admission=dict(adopted='key', registered_goal_sha256='a'*64), checker=dict(calls=[call]))
    monkeypatch.setattr(controller, 'query', lambda job, attempt: json.dumps([audit, events]) if (job, attempt) == ('j', 2) else '')
    with sqlite3.connect(controller.cfg['master_db']) as db:
        db.executescript('''
            CREATE TABLE jobs(job_id,attempt,worker_id,kind,verdict,started_at,finished_at);
            INSERT INTO jobs VALUES ('j',2,'one','verify_proof','accepted','2026-01-01','2026-01-02');
            CREATE TABLE web_outbox(job_id,event_id,event_type,delivered_at,last_error);
        ''')
        db.executemany("INSERT INTO web_outbox VALUES ('j',?,'leck_observation',1,'')", [('key:'+k,) for k in events])
        db.commit()
        assert controller.evidence('std-1')
        db.execute("UPDATE web_outbox SET last_error='permanent' WHERE event_id='key:plan'")
        db.commit()
        assert not controller.evidence('std-1')
    report['modules'] = [dict(modules[0], artifact='b', state='replayed')]
    assert not valid(events, call, ['a', 'b'])


@pytest.fixture
def controller(release, monkeypatch, tmp_path):
    cls = release['Release']
    monkeypatch.setitem(cls.__init__.__globals__, 'ROOT', tmp_path)
    monkeypatch.setitem(cls.__init__.__globals__, 'SYSTEM', tmp_path)
    return cls({'workers': {'std-1': 'one'}, 'builds': ['a'*64, 'b'*64]}, 'f'*40)


@pytest.mark.parametrize('layout', ['standard', 'slice', 'slice-and-managed', 'extra', 'changed-slice', 'symlink'])
def test_preflight_retains_only_known_resource_dropin(controller, monkeypatch, tmp_path, layout):
    target = 'std-1'
    template = tmp_path / 'goldbach-ci-worker@.service'
    template.write_text('[Service]\n')
    candidate = controller.slot / 'deploy/systemd' / template.name
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(template.read_bytes())
    dropin = tmp_path / 'goldbach-ci-worker@.service.d/10-slice.conf'
    dropin.parent.mkdir()
    content = '[Service]\nSlice=goldbach-ci.slice\nMemoryAccounting=yes\nCPUAccounting=yes\nMemoryMin=64M\nCPUWeight=500\n'
    overrides = []
    if layout != 'standard':
        if layout == 'symlink':
            backing = tmp_path / 'other.conf'
            backing.write_text(content)
            dropin.symlink_to(backing)
        else:
            dropin.write_text(content + ('ExecStart=\n' if layout == 'changed-slice' else ''))
        overrides.append(dropin)
    if layout == 'extra':
        overrides.append(tmp_path / '95-unknown.conf')
    if layout == 'slice-and-managed':
        managed = controller.override(target)
        managed.parent.mkdir()
        managed.write_text(controller.definition())
        overrides.append(managed)
    properties = {'FragmentPath': str(template), 'DropInPaths': ' '.join(map(str, overrides)),
                  'NeedDaemonReload': 'no', 'ActiveState': 'active'}
    monkeypatch.setattr(controller, 'show', lambda target, key: properties[key])
    checks = []

    def check(*args, **kwargs):
        checks.append(args)
        return ('worker_id=one tier=standard trust=trusted\n'
                f'plan=1 report=2 leck={controller.builds[0]} leck-worker={controller.builds[1]}')

    monkeypatch.setitem(controller.preflight.__globals__, 'cmd', check)
    if layout in {'extra', 'changed-slice', 'symlink'}:
        with pytest.raises(RuntimeError, match='服务定义'):
            controller.preflight(target)
        assert not checks
    else:
        controller.preflight(target)
        assert len(checks) == 1
        if layout != 'standard':
            assert dropin.read_text() == content


def test_restore_preserves_previous_slot(controller, monkeypatch):
    target = 'std-1'
    path = controller.override(target)
    path.parent.mkdir()
    path.write_text('old')
    history = []
    monkeypatch.setattr(controller, 'heartbeat', lambda t: True)
    monkeypatch.setattr(controller, 'set_drain', lambda t, flag: history.append(flag))
    monkeypatch.setattr(controller, 'restart', lambda t: history.append(path.read_text()))
    controller.drain(target)
    controller.switch(target)
    assert str(controller.slot) in path.read_text()
    assert 'EnvironmentFile=' in path.read_text()
    controller.restore(target)
    assert history == [True, history[1], True, 'old', False]
    assert not controller.pending.exists()


def test_failed_restore_preserves_journal(controller, monkeypatch):
    monkeypatch.setattr(controller, 'set_drain', lambda t, flag: None)
    controller.drain('std-1')
    monkeypatch.setattr(controller, 'restart', lambda t: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):
        controller.switch('std-1')
    with pytest.raises(RuntimeError):
        controller.restore('std-1')
    assert controller.pending.exists()
    with pytest.raises(RuntimeError):
        controller.restore('std-1')


def test_worker_service_preserves_graceful_stop_contract():
    unit = (Path(__file__).parents[1] / 'deploy' / 'systemd' / 'goldbach-ci-worker@.service').read_text()
    assert 'KillMode=process' in unit
    assert 'TimeoutStopSec=61200' in unit


def test_restart_timeout_restores_and_does_not_complete_rollout(release):
    rollout = release['rollout']
    calls = []

    def run(step, *args):
        calls.append(':'.join((step, *args)))
        if step == 'inventory':
            return ['a']
        if step == 'switch':
            raise subprocess.TimeoutExpired('systemctl restart', 180)
        return True

    with pytest.raises(subprocess.TimeoutExpired):
        rollout(run)
    assert calls[-1] == 'restore:a'
    assert 'commit:a' not in calls


def test_remote_release_does_not_send_master_config(controller, monkeypatch):
    controller.cfg.update(hosts={'std-1': 'node'}, master_db='local-only')
    def transport(*args, data, **kwargs):
        assert 'local-only' not in data and 'StrictHostKeyChecking=yes' in args
        assert args[0] == 'ssh' and 'node' in args
        return '"active"'
    monkeypatch.setitem(controller.show.__globals__, 'cmd', transport)
    assert controller.show('std-1', 'ActiveState') == 'active'


def test_blocked_release_never_checks_github(controller, tmp_path, monkeypatch):
    env = controller.run.__globals__
    (tmp_path / 'blocked').touch()
    (tmp_path / 'config').write_text('')
    monkeypatch.setitem(env, 'CONFIG', tmp_path / 'config')
    monkeypatch.setitem(env, 'candidate', lambda: pytest.fail('blocked'))
    with pytest.raises(RuntimeError, match='阻断'):
        env['main']()


def test_capacity_budget(controller, monkeypatch):
    monkeypatch.setattr(controller, 'api', lambda p: {'pending_bytes': 16, 'limit_bytes': 32})
    with pytest.raises(RuntimeError, match='预算'):
        controller.master()


@pytest.fixture
def rollout():
    return runpy.run_path(str(Path(__file__).parents[1] / 'scripts' / 'worker_rollout.py'))['rollout']


@pytest.mark.parametrize('failure', ['master', 'prepare:b', 'drain:a', 'switch:a', 'health:a', 'audit:a', None])
def test_rollout_stops_at_first_failure(rollout, failure):
    calls = []

    def run(step, *args):
        name = ':'.join((step, *args))
        calls.append(name)
        if name == failure:
            raise RuntimeError(name)
        if step == 'inventory':
            return ['a', 'b']
        return True

    if failure:
        with pytest.raises(RuntimeError):
            rollout(run)
        assert 'switch:b' not in calls
        if failure in ('master', 'prepare:b'):
            assert 'drain:a' not in calls
        else:
            assert calls[-1] == 'restore:a'
    else:
        rollout(run)
        assert calls.index('prepare:b') < calls.index('drain:a')
        assert calls.index('resume:a') < calls.index('audit:a') < calls.index('commit:a') < calls.index('drain:b')
        assert calls.count('master') >= 2
        assert not any(call.startswith('restore') for call in calls)


@pytest.mark.parametrize('inventory', [[], ['a', 'a'], ['--all'], ['../a'], 'all', None])
def test_reject_unknown_targets(rollout, inventory):
    def run(step, *args):
        assert step in ('inventory', 'master')
        return inventory if step == 'inventory' else True

    with pytest.raises(ValueError):
        rollout(run)
