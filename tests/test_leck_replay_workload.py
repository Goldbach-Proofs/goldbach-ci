import io
import json
import runpy
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from goldbach_ci.worker.leck_observation import MAX_BYTES, LeckObservation

TOOL = Path(__file__).resolve().parents[1] / "tools" / "leck_replay_workload.py"
summarize = runpy.run_path(str(TOOL))["summarize"]


def event(*dependencies, shadow=False, elapsed=0.25, legacy=False):
    """Construct real worker projections using only synthetic module and artifact names."""
    entry = "Fixture.Main"
    names = [entry, *(f"Fixture.Dep{i}" for i in range(len(dependencies)))]
    obs = LeckObservation("0.5.4" if legacy else "0.5.8", "4.6.3", None)
    call = obs.start(
        entry=entry,
        goal=None,
        goal_mode=None,
        manifest="example",
        files=None,
        builds=(None, None),
        path="shadow" if shadow else "formal",
        kernel="independent" if shadow else None,
    )
    modules = [{"name": name, "key": f"artifact{i}", "target": i == 0} for i, name in enumerate(names)]
    plan = {"event": "plan", "total": len(modules), "targets": [entry], "lanes": 1, "threads": 1, "prepare_ms": 1}
    if not legacy:
        plan.update(
            {
                "plan_schema": 1,
                "modules": modules,
                "baseline": {"identity": None, "modules": ["Base"]},
                "kernel": "independent" if shadow else "hybrid",
            }
        )
    obs.plan(call, plan, entry, set(names[:2]))
    rows = [
        {**module, "state": "replayed" if count else "reused", "replay_count": count}
        for module, count in zip(modules, (1, *dependencies), strict=True)
    ]
    result = SimpleNamespace(
        returncode=0, cancelled=False, timed_out=False, oom_killed=False, killed_signal=None, stdout="fixture"
    )
    obs.finish(
        call,
        elapsed,
        result,
        {
            "schema_version": 2,
            "module_outcome": None if shadow else "verified",
            "outcome": "verified",
            "matches_goal": None if shadow else True,
            "modules": rows[::-1],
        },
        shadow=shadow,
    )
    if shadow:
        return {"schema_version": 1, "event_type": "leck_observation", "kind": "finished", "call": call}
    obs.adopted = call["invocation_key"]
    return {"event_type": "completed", "verdict": "accepted", "leck_observation": obs.payload()}


def adopted(data):
    return data["leck_observation"]["calls"][0]


def stream(*events):
    return io.BytesIO(b"".join(json.dumps(data).encode() + b"\n" for data in events))


def test_profiles_use_target_flag_and_match_artifacts_not_positions():
    data = event(2, 0, 0)
    result = summarize(stream(data, event(), event(1), event(0), event(0, 0, elapsed=0)))
    groups = {g["dependencies"]: g for g in result["formal"]["groups"]}
    assert set(groups) == {"all_replayed", "all_reused", "mixed", "no_dependencies"}
    assert groups["mixed"] == {
        "kernel": "hybrid",
        "dependencies": "mixed",
        "calls": 1,
        "timed_calls": 1,
        "elapsed_ms_total": 250,
        "target_replayed": 1,
        "target_reused": 0,
        "target_attempts": 1,
        "dependency_replayed": 1,
        "dependency_reused": 2,
        "dependency_attempts": 2,
    }
    assert groups["all_reused"]["dependency_reused"] == 3
    assert groups["all_reused"]["calls"] == groups["all_reused"]["timed_calls"] == 2
    assert groups["all_reused"]["elapsed_ms_total"] == 250
    assert groups["no_dependencies"]["dependency_replayed"] == 0


def test_formal_uses_only_adopted_call_and_shadow_uses_only_finished_even_for_same_id():
    data, other = event(0), event(1, shadow=True)
    call = adopted(data)
    other["call"]["invocation_key"] = call["invocation_key"]
    data["leck_observation"]["calls"].insert(0, adopted(event(1)))
    formal = {**other, "call": call}
    result = summarize(
        stream(
            data,
            formal,
            other,
            {**other, "kind": "started"},
            {**other, "kind": "plan"},
            {**data, "verdict": "rejected"},
            {"event_type": "phase"},
        )
    )
    assert result["ignored"] == 5
    assert result["conflicts"] == result["duplicates"] == 0
    assert [g["dependencies"] for g in result["formal"]["groups"]] == ["all_reused"]
    assert [g["dependencies"] for g in result["shadow"]["groups"]] == ["all_replayed"]
    assert result["shadow"]["groups"][0]["kernel"] == "independent"


@pytest.mark.parametrize("shadow", [True, False])
def test_single_fresh_entry_is_required_on_both_paths(shadow):
    extra, reused = event(1, shadow=shadow), event(1, shadow=shadow)
    for data in (extra, reused):
        call = data["call"] if shadow else adopted(data)
        if data is extra:
            call["plan"]["modules"][1]["target"] = True
        else:
            call["report"]["modules"][-1].update(state="reused", replay_count=0)
    result = summarize(stream(extra, reused))["shadow" if shadow else "formal"]
    assert result["insufficient"] == 2 and not result["groups"]


def test_redeliveries_are_counted_once_and_conflicting_evidence_is_excluded_in_either_order():
    data, independent = event(0), event(0)
    conflict = deepcopy(data)
    adopted(conflict)["plan"]["modules"][1]["artifact"] = "a" * 64
    for a, b in ((data, conflict), (conflict, data)):
        result = summarize(stream(a, b, independent, independent))
        assert result["conflicts"] == 1
        assert result["duplicates"] == 2
        assert result["formal"]["insufficient"] == 1
        assert result["formal"]["groups"][0]["calls"] == 1
        assert result["formal"]["groups"][0]["elapsed_ms_total"] == 250


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("exit_code",), False),
        (("termination",), "timeout"),
        (("report_status",), "invalid"),
        (("elapsed_ms",), True),
        (("elapsed_ms",), -1),
        (("kernel",), "independent"),
        (("plan",), None),
        (("plan", "module_count"), True),
        (("plan", "kernel"), "other"),
        (("plan", "modules", 0, "target"), False),
        (("plan", "modules", 1, "target"), 1),
        (("plan", "modules", 1, "role"), "other"),
        (("entry_key",), "a" * 64),
        (("report",), None),
        (("report", "schema_version"), 2.0),
        (("report", "matches_goal"), 1),
        (("report", "outcome"), "rejected"),
        (("report", "outcome"), None),
        (("report", "module_outcome"), "incomplete"),
        (("report", "modules", 0, "artifact"), None),
        (("report", "modules", 0, "artifact"), "a" * 64),
        (("report", "modules", 1, "key"), "a" * 64),
        (("report", "modules", 0, "state"), "blocked"),
        (("report", "modules", 0, "state"), "unknown"),
        (("report", "modules", 0, "replay_count"), 1),
        (("report", "modules", 0, "replay_count"), False),
        (("report", "modules", 1, "replay_count"), True),
        (("report", "modules", 1, "replay_count"), 0),
        (("report", "modules", 1, "replay_count"), 1025),
    ],
)
def test_partial_or_inconsistent_call_never_becomes_a_cache_sample(path, value):
    data = event(0)
    item = adopted(data)
    for key in path[:-1]:
        item = item[key]
    item[path[-1]] = value
    result = summarize(stream(data))["formal"]
    assert result["insufficient"] == 1 and not result["groups"]


def test_duplicate_or_missing_plan_and_report_rows_are_not_silently_collapsed():
    cases = []
    for side in ("report", "plan"):
        for duplicate in (True, False):
            data = event(1)
            rows = adopted(data)[side]["modules"]
            if duplicate:
                rows[0] = rows[1]
            else:
                rows.pop()
            cases.append(data)
    result = summarize(stream(*cases))["formal"]
    assert result["insufficient"] == 4 and not result["groups"]


def test_invalid_adoption_and_failed_shadow_are_not_counted():
    data = event()
    obs = data["leck_observation"]
    ambiguous = {**data, "leck_observation": {**obs, "calls": obs["calls"] * 2}}
    missing = {**data, "leck_observation": {**obs, "adopted": None}}
    bad_schema = {**data, "leck_observation": {**obs, "schema_version": True}}
    shadow = event(shadow=True)
    shadow["call"]["report"]["outcome"] = "incomplete"
    result = summarize(stream(ambiguous, missing, bad_schema, shadow, {**shadow, "schema_version": True}))
    assert result["invalid"] == 3
    assert result["formal_unavailable_rows"]["missing_adoption"] == 1
    assert result["formal"]["groups"] == []
    assert result["shadow"]["insufficient"] == 1 and not result["shadow"]["groups"]


def test_legacy_totals_only_plan_and_missing_timing_are_never_inferred():
    legacy, supported = event(1, shadow=True, legacy=True), event(1, shadow=True)
    assert legacy["call"]["plan"] is None
    del supported["call"]["elapsed_ms"]
    result = summarize(stream(legacy, legacy, supported))
    assert result["shadow_event_rows"]["finished"] == 3
    assert result["shadow"]["missing_plan"] == result["shadow"]["insufficient"] == 1
    (group,) = result["shadow"]["groups"]
    assert group["calls"] == 1 and group["timed_calls"] == 0 and group["elapsed_ms_total"] is None


def test_shadow_report_work_is_not_a_worker_replay_verdict():
    wrong, missing = event(1, shadow=True), event(1, shadow=True)
    wrong["call"]["kernel"] = wrong["call"]["plan"]["kernel"] = "official"
    del missing["call"]["kernel"]
    result = summarize(stream(wrong, missing, *(event(n, shadow=True) for n in (0, 1, 2))))["shadow"]
    assert result["insufficient"] == 2
    groups = {g["dependencies"]: g for g in result["groups"]}
    assert groups["all_replayed"]["calls"] == 2
    assert groups["all_replayed"]["worker_incompatible_calls"] == 1
    assert groups["all_reused"]["worker_incompatible_calls"] == 1


def test_formal_oversize_after_retry_and_missing_capture_are_counted_as_rows():
    data = event(*([1] * 1199))
    call = adopted(data)
    obs = LeckObservation("0.5.8", "4.6.3", None)
    obs.adopted = call["invocation_key"]
    obs.calls = [{**call, "invocation_key": "a" * 32, "report": None, "termination": "oom_or_sigkill"}, call]
    dropped = obs.payload()
    assert dropped["status"] == "oversize" and dropped["calls"] == []
    failed = {"schema_version": 1, "status": "capture_failed", "calls": [], "adopted": None}
    result = summarize(stream(*({**data, "leck_observation": payload} for payload in (dropped, failed, None))))
    assert result["ignored"] == 3 and result["invalid"] == 0
    assert result["formal_unavailable_rows"] == {
        "oversize": 1,
        "capture_failed": 1,
        "missing_observation": 1,
        "missing_adoption": 0,
    }
    assert not result["formal"]["groups"]


def test_shadow_phase_rows_are_visible_even_if_finished_does_not_fit():
    data = event(*([1] * 1399), shadow=True)
    call = data["call"]
    assert len(json.dumps(call, separators=(",", ":"))) > MAX_BYTES
    planned = {**call, "report": None}
    assert len(json.dumps(planned, separators=(",", ":"))) < MAX_BYTES
    result = summarize(
        stream(
            {**data, "kind": "started", "call": {**planned, "plan": None}}, {**data, "kind": "plan", "call": planned}
        )
    )
    assert result["shadow_event_rows"] == {"started": 1, "plan": 1, "finished": 0}
    assert not result["shadow"]["groups"] and result["shadow"]["insufficient"] == 0


def test_cli_bounds_input_recovers_from_damage_and_never_prints_identifiers_or_input():
    data = event(1)
    call = adopted(data)
    data["diagnostic"] = "PRIVATE_SENTINEL"
    malformed = b'{"a":1,"a":2}\n\xff\nNaN\n' + b"[" * 3000 + b"\n" + b"x" * (2 << 20) + b"\n"
    source = malformed + stream(data).getvalue() + b'{"PRIVATE_SENTINEL":'
    process = subprocess.run([sys.executable, "-I", str(TOOL)], input=source, capture_output=True, check=True)
    assert not process.stderr
    for secret in ("PRIVATE_SENTINEL", call["invocation_key"], call["entry_key"], call["plan"]["digest"]):
        assert secret.encode() not in process.stdout
    result = json.loads(process.stdout)
    assert result["rows"] == 7 and result["invalid"] == 6
    assert result["formal"]["groups"][0]["calls"] == 1


def test_absent_shadow_timing_does_not_erase_a_real_zero_or_combine_kernels():
    shadow, untimed = event(1, shadow=True, elapsed=0), event(1, shadow=True)
    del untimed["call"]["elapsed_ms"]
    official = event(1)
    adopted(official)["plan"]["kernel"] = "official"
    invalid = event()
    adopted(invalid)["plan"]["module_count"] = True
    result = summarize(stream(shadow, untimed, official, event(1), invalid))
    assert result["formal"]["insufficient"] == 1
    assert {g["kernel"] for g in result["formal"]["groups"]} == {"hybrid", "official"}
    (group,) = result["shadow"]["groups"]
    assert group["dependencies"] == "all_replayed"
    assert group["target_replayed"] == group["dependency_replayed"] == 2
    assert group["timed_calls"] == 1 and group["elapsed_ms_total"] == 0
