import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest

from goldbach_ci.cli import main
from goldbach_ci.shared.config import WorkerConfig
from goldbach_ci.worker import preflight
from goldbach_ci.worker.leck_observation import LeckObservation, observe_report, resolve_plan


def test_unknown_goal_and_checker_version_do_not_prevent_shadow_recording():
    observation = LeckObservation(None, "4.6.3", None)
    call = observation.start(entry="M", goal=None, goal_mode=None, manifest="m", files=None,
                             builds=(None, None), path="shadow", kernel="independent")
    assert call["checker_version"] is None
    assert call["registered_goal_sha256"] is None
    assert call["submission_files"] is None


def test_nonzero_report_keeps_only_audit_fields():
    result = SimpleNamespace(returncode=1, cancelled=False, timed_out=False, oom_killed=False,
                             killed_signal=None, stdout='json')
    observed = observe_report(result, {
        'schema_version': 2, 'stage': 'match', 'module_outcome': 'verified',
        'matches_goal': False, 'outcome': 'rejected', 'code': 'goal_mismatch',
        'reason': 'private', 'modules': [{'name': 'Private.Module', 'state': 'replayed',
                                         'replay_count': 1, 'reason': 'private'}],
    }, b'test-key')
    assert observed['exit_code'] == 1
    assert observed['report']['matches_goal'] is False
    assert observed['report']['modules'][0]['replay_count'] == 1
    assert 'private' not in str(observed).lower()


def test_unresolved_plan_is_not_inferred_from_totals():
    assert resolve_plan({'total': 1, 'targets': ['M']}, b'test-key', 'M', {'M'}) is None


def test_resolved_plan_and_report_share_pseudonymized_module_and_artifact_keys():
    plan = resolve_plan({
        'plan_schema': 1, 'total': 1, 'kernel': 'official',
        'baseline': {'identity': None, 'modules': ['Private.Baseline']},
        'modules': [{'name': 'Private.Main', 'key': 'artifact', 'target': True}],
    }, b'test-key', 'Private.Main', {'Private.Main'})
    result = SimpleNamespace(returncode=1, cancelled=False, timed_out=False, oom_killed=False,
                             killed_signal=None, stdout='json')
    report = observe_report(result, {'schema_version': 2, 'modules': [
        {'name': 'Private.Main', 'key': 'artifact', 'state': 'replayed', 'replay_count': 1},
    ]}, b'test-key')['report']
    assert plan['kernel'] == 'official'
    assert plan['modules'][0]['role'] == 'entry'
    assert plan['baseline_count'] == len(plan['baseline_modules']) == 1
    assert len(plan['baseline_modules'][0]) == 64
    assert plan['modules'][0]['key'] == report['modules'][0]['key']
    assert plan['modules'][0]['artifact'] == report['modules'][0]['artifact']
    assert 'Private' not in str(plan)


def test_timeout_is_not_a_goal_mismatch():
    result = SimpleNamespace(returncode=-9, cancelled=False, timed_out=True, oom_killed=False,
                             killed_signal=9, stdout='')
    assert observe_report(result, None, b'test-key') == {
        'exit_code': -9, 'termination': 'timeout', 'report_status': 'missing', 'report': None,
    }


@pytest.mark.parametrize('flag', [None, '0', 'yes'])
def test_trusted_worker_cannot_boot_without_observation_even_with_skip_preflight(monkeypatch, capsys, flag):
    monkeypatch.setenv('CI_WORKER_JWT', jwt.encode({'sub': 'std-test', 'trust': 'trusted'}, 'x' * 32))
    if flag is None:
        monkeypatch.delenv('GOLDBACH_LECK_OBSERVATION', raising=False)
    else:
        monkeypatch.setenv('GOLDBACH_LECK_OBSERVATION', flag)
    monkeypatch.setattr('goldbach_ci.cli.WorkerAgent', lambda cfg: pytest.fail('Worker must not start'))
    assert main(['worker', 'run', '--skip-preflight']) == 1
    assert 'GOLDBACH_LECK_OBSERVATION=1' in capsys.readouterr().out


@pytest.mark.parametrize('trust,sandbox,tier,mock', [
    ('untrusted', 'systemd', 'standard', False),
    ('trusted', 'subprocess', 'standard', False),
    ('trusted', 'systemd', 'background_build', False),
    ('trusted', 'systemd', 'standard', True),
])
async def test_non_formal_worker_does_not_require_audit(monkeypatch, trust, sandbox, tier, mock):
    monkeypatch.delenv('GOLDBACH_LECK_OBSERVATION', raising=False)
    cfg = WorkerConfig(worker_jwt=jwt.encode({'trust': trust, 'tier': tier}, 'x' * 32),
                       sandbox=sandbox, mock_executor=mock)
    assert await preflight.check_formal_observation(cfg) is None


async def test_formal_observation_requires_two_absolute_executable_paths(monkeypatch):
    monkeypatch.setenv('GOLDBACH_LECK_OBSERVATION', '1')
    cfg = WorkerConfig(worker_jwt=jwt.encode({'trust': 'trusted'}, 'x' * 32))
    item = await preflight.check_formal_observation(cfg)
    assert not item.ok and item.fatal
    assert 'absolute' in item.detail


@pytest.mark.parametrize('events', [['started', 'finished'], ['started', 'plan', 'finished']])
async def test_formal_observation_requires_actual_plan_and_report(monkeypatch, tmp_path, events):
    monkeypatch.setenv('GOLDBACH_LECK_OBSERVATION', '1')
    executable = str(Path(os.sys.executable).resolve())
    cfg = WorkerConfig(worker_jwt=jwt.encode({'trust': 'trusted'}, 'x' * 32),
                       work_dir=str(tmp_path), leck_bin=executable, leck_worker_bin=executable)

    async def replay(*args, **kwargs):
        if os.name == 'posix':
            assert kwargs['work_dir'].stat().st_mode & 0o003 == 0o003
        obs = kwargs['observation']
        call = obs.start(entry='GoldbachAuditProbe', goal=None, goal_mode='expect', manifest='fixture', files=None,
                         builds=['a' * 64, 'b' * 64])
        if 'plan' in events:
            obs.plan(call, {'plan_schema': 1, 'total': 1, 'kernel': 'official',
                           'baseline': {'identity': None, 'modules': []},
                           'modules': [{'name': 'GoldbachAuditProbe', 'key': 'probe', 'target': True}]},
                     'GoldbachAuditProbe', {'GoldbachAuditProbe'})
        obs.finish(call, 0, SimpleNamespace(returncode=1, stdout='json', cancelled=False, timed_out=False,
                                            oom_killed=False, killed_signal=None), {
            'schema_version': 2, 'matches_goal': False, 'code': 'goal_mismatch',
            'modules': [{'name': 'GoldbachAuditProbe', 'key': 'probe', 'state': 'replayed', 'replay_count': 1}],
        })
        obs.adopted = call['invocation_key']
        return SimpleNamespace(error_code='goal_mismatch')

    monkeypatch.setattr(preflight.LeckRunner, 'verify_submission', replay)

    async def compile_probe(*args, **kwargs):
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(preflight.SandboxRunner, 'run', compile_probe)
    item = await preflight.check_formal_observation(cfg)
    assert item.ok is ('plan' in events)


@pytest.mark.skipif(os.name != 'posix' or not shutil.which('bash'), reason='requires Linux-style deployment tools')
@pytest.mark.parametrize('failing', ['', 'std-b', 'drop-in', 'fragment', 'live', 'unloaded'])
def test_update_preflights_every_worker_before_any_restart(tmp_path, failing):
    script = tmp_path / 'scripts' / 'update.sh'
    script.parent.mkdir()
    original = Path(__file__).resolve().parents[1] / 'scripts' / script.name
    script.write_bytes(original.read_bytes())
    fragment = tmp_path / 'deploy/systemd/goldbach-ci-worker@.service'
    fragment.parent.mkdir(parents=True)
    fragment.write_bytes((original.parents[1] / 'deploy/systemd' / fragment.name).read_bytes())
    overridden = tmp_path / 'overridden.service'
    overridden.write_bytes(fragment.read_bytes() + b'\n[Service]\nProtectHome=yes\n')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    log = tmp_path / 'calls'
    shim = bindir / 'shim'
    shim.write_text('''#!/usr/bin/env bash
case "${0##*/}" in
  git|uv) echo 'disk' >> "$CALLS"; exit 0 ;;
  sudo) exec "$@" ;;
  systemctl)
    case "$1" in
      list-units)
        [[ "$FAILING" == unloaded ]] && exit 0
        printf 'goldbach-ci-worker@std-a.service loaded active running\\ngoldbach-ci-worker@std-b.service loaded active running\\n' ;;
      list-dependencies)
        printf 'multi-user.target\\n  goldbach-ci-worker@std-a.service\\n  goldbach-ci-worker@std-b.service\\n' ;;
      show)
        case "$*" in
          *MainPID*) if [[ "$FAILING" == live ]]; then echo 123; else echo 0; fi ;;
          *ActiveState*) if [[ "$FAILING" == live ]]; then echo active; else echo inactive; fi ;;
          *DropInPaths*) if [[ "$FAILING" == drop-in ]]; then echo /etc/systemd/system/unverified.conf; fi ;;
          *FragmentPath*) if [[ "$FAILING" == fragment ]]; then echo "$APP/overridden.service"; else echo "$APP/deploy/systemd/goldbach-ci-worker@.service"; fi ;;
          *NeedDaemonReload*|*DynamicUser*) echo no ;;
          *ExecStartPre*) ;;
          *ExecStart*) echo "{ path=$APP/.venv/bin/goldbach-ci ; argv[]=$APP/.venv/bin/goldbach-ci worker run --config /etc/goldbach-ci-v4/worker.toml ; ignore_errors=no ; }" ;;
          *WorkingDirectory*) echo "$APP" ;;
          *EnvironmentFiles*) echo "/etc/goldbach-ci-v4/workers/${2%.service}.env (ignore_errors=no)" ;;
        esac ;;
      restart) echo "restart ${*:2}" >> "$CALLS" ;;
    esac ;;
  systemd-run)
    echo "check $*" >> "$CALLS"
    [[ -z "$FAILING" || "$*" != *"$FAILING"* ]] ;;
esac
''', encoding='utf-8')
    shim.chmod(0o755)
    for name in ['git', 'uv', 'sudo', 'systemctl', 'systemd-run']:
        (bindir / name).symlink_to(shim)

    result = subprocess.run(['bash', script, '--role', 'workers'], capture_output=True, text=True, check=False,
                            env={**os.environ, 'PATH': f"{bindir}:{os.environ['PATH']}", 'APP': str(tmp_path),
                                 'CALLS': str(log), 'FAILING': failing})
    if failing == 'live':
        assert result.returncode != 0
        assert not log.exists(), (result.stdout, result.stderr)
        return
    calls = [line for line in log.read_text(encoding='utf-8').splitlines() if line != 'disk']
    if failing in {'drop-in', 'fragment'}:
        assert result.returncode != 0
        assert not calls
        return
    expect_failure = failing == 'std-b'
    assert [line.split()[0] for line in calls] == (['check', 'check'] if expect_failure else ['check', 'check', 'restart'])
    assert 'std-a' in calls[0] and 'std-b' in calls[1]
    assert (result.returncode != 0) is expect_failure
