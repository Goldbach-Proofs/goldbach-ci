from types import SimpleNamespace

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
