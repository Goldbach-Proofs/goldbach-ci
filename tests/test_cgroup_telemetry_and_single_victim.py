"""Tests for cgroup v2 memory telemetry, peak-window retention, and single-victim backoff."""

from __future__ import annotations

import asyncio
import platform
from pathlib import Path
from typing import Any

import pytest

from goldbach_ci.master.db import MasterStore, utc_now
from goldbach_ci.shared.protocol import JobKind, JobMetrics, ResourceLimits, Verdict
from goldbach_ci.worker.compiler import DagCompiler
from goldbach_ci.worker.sandbox import (
    SIG_KILL,
    ExecResult,
    PoolMemoryPressure,
    classify_exec_failure,
    read_cgroup_memory_telemetry,
)


def _setup_sources(tmp_path: Path, modules: list[str]) -> tuple[Path, Path]:
    src_root = tmp_path / "src"
    out_root = tmp_path / "out"
    for mod in modules:
        p = src_root / (mod.replace(".", "/") + ".lean")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("-- stub\n", encoding="utf-8")
    out_root.mkdir(parents=True, exist_ok=True)
    return src_root, out_root


def test_read_cgroup_memory_telemetry_full_and_deltas(tmp_path: Path) -> None:
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "memory.current").write_text(str(500 * 1024 * 1024), encoding="ascii")
    (cg / "memory.peak").write_text(str(900 * 1024 * 1024), encoding="ascii")
    (cg / "memory.swap.current").write_text(str(100 * 1024 * 1024), encoding="ascii")
    (cg / "memory.swap.peak").write_text(str(120 * 1024 * 1024), encoding="ascii")
    (cg / "memory.stat").write_text(
        "anon 300000000\nfile 200000000\ninactive_file 150000000\n"
        "pswpin 100\npswpout 400\nworkingset_refault_anon 12\nworkingset_refault_file 5\npgmajfault 7\n",
        encoding="ascii",
    )
    (cg / "memory.events.local").write_text("max 3\noom 1\noom_kill 1\noom_group_kill 0\n", encoding="ascii")
    (cg / "memory.pressure").write_text(
        "some avg10=1.0 avg60=2.0 avg300=0.5 total=1000\nfull avg10=0.5 avg60=0.8 avg300=0.2 total=500\n",
        encoding="ascii",
    )

    t1 = read_cgroup_memory_telemetry(cg, scope="pool_slice", phase="compiling", reused=True, sampled_peak_bytes=400 * 1024 * 1024)
    assert t1 is not None
    assert t1.peak_is_historical is True
    assert t1.anon_bytes == 300_000_000
    assert t1.working_set_bytes == 500 * 1024 * 1024 - 150_000_000
    assert t1.events_delta is None  # reused group with no baseline does not invent delta
    assert t1.psi_full_delta_us is None
    assert t1.unavailable_fields == ()

    # Advance counters
    (cg / "memory.events.local").write_text("max 5\noom 2\noom_kill 2\noom_group_kill 0\n", encoding="ascii")
    (cg / "memory.pressure").write_text(
        "some avg10=1.0 avg60=2.0 avg300=0.5 total=2000\nfull avg10=0.5 avg60=0.8 avg300=0.2 total=950\n",
        encoding="ascii",
    )
    t2 = read_cgroup_memory_telemetry(cg, scope="pool_slice", phase="compiling", reused=True, prev=t1)
    assert t2 is not None
    assert t2.events_delta == {"max": 2, "oom": 1, "oom_kill": 1, "oom_group_kill": 0}
    assert t2.psi_full_delta_us == 450
    assert t2.window_s is not None and t2.window_s >= 0.0

    # Counter reset (e.g. recreated slice) must yield None, not negative delta
    (cg / "memory.pressure").write_text(
        "some avg10=0.0 avg60=0.0 avg300=0.0 total=10\nfull avg10=0.0 avg60=0.0 avg300=0.0 total=10\n",
        encoding="ascii",
    )
    t3 = read_cgroup_memory_telemetry(cg, scope="pool_slice", reused=True, prev=t2)
    assert t3 is not None and t3.psi_full_delta_us is None


def test_read_cgroup_memory_telemetry_missing_and_deleted(tmp_path: Path) -> None:
    assert read_cgroup_memory_telemetry(tmp_path / "gone") is None
    cg = tmp_path / "partial"
    cg.mkdir()
    (cg / "memory.current").write_text("1024\n", encoding="ascii")
    tel = read_cgroup_memory_telemetry(cg, scope="sandbox", reused=False)
    assert tel is not None
    assert tel.current_bytes == 1024
    assert tel.anon_bytes is None
    assert tel.pswpin is None
    assert "memory.stat" in tel.unavailable_fields
    assert "memory.events.local" in tel.unavailable_fields
    assert "memory.pressure" in tel.unavailable_fields


def test_read_live_linux_cgroup_smoke() -> None:
    if platform.system() != "Linux":
        pytest.skip("Linux only")
    root = Path("/sys/fs/cgroup/system.slice")
    if not root.is_dir():
        pytest.skip("cgroup v2 system.slice unavailable")
    tel = read_cgroup_memory_telemetry(root, scope="parent_slice", reused=True)
    assert tel is not None
    assert tel.anon_bytes is not None and tel.file_bytes is not None


def test_classify_exec_failure_distinguishes_causes() -> None:
    raw_kill = ExecResult(returncode=137, stdout="", stderr="", wall_s=1.0, peak_mem_mb=100.0, killed_signal=SIG_KILL, oom_killed=True, confirmed_oom=False)
    assert classify_exec_failure(raw_kill)[0] == "unknown_termination"

    conf_oom = ExecResult(returncode=137, stdout="", stderr="", wall_s=1.0, peak_mem_mb=100.0, killed_signal=SIG_KILL, oom_killed=True, confirmed_oom=True, oom_evidence="cgroup_memory_events")
    assert classify_exec_failure(conf_oom) == ("cgroup_oom", "cgroup_memory_events")

    lean_mem = ExecResult(returncode=-6, stdout="", stderr="lean::memory_exception: excessive memory consumption detected at 'interpreter'", wall_s=2.0, peak_mem_mb=8000.0)
    assert classify_exec_failure(lean_mem)[0] == "lean_mem_limit"

    hb = ExecResult(returncode=1, stdout="", stderr="error: (deterministic) timeout at 'whnf', maximum number of heartbeats (200000) has been reached", wall_s=5.0, peak_mem_mb=500.0)
    assert classify_exec_failure(hb)[0] == "heartbeat_exhausted"

    # Backward-compatible JobMetrics deserialization
    m_old = JobMetrics.model_validate({"peak_mem_mb": 1234.0})
    assert m_old.peak_anon_mb is None and m_old.failure_category is None and m_old.confirmed_single_oom is None


@pytest.mark.asyncio
async def test_single_victim_backoff_preserves_healthy_sibling(tmp_path: Path) -> None:
    """When one module hits OOM at 2j/1t, a healthy sibling already running finishes without being cancelled."""
    dag = {"Conjectures.T.A": [], "Conjectures.T.B": []}
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    limits = ResourceLimits(cpus=4.0, memory_mb=32768, compile_timeout_s=60, replay_timeout_s=60)
    starts: dict[str, int] = {}
    cancelled_mods: list[str] = []

    class FakeSandbox:
        mode = "subprocess"
        sandbox_swap_mb = 0

        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            name = Path(cmd[-1]).stem
            olean = Path(cmd[cmd.index("-o") + 1])
            cev: asyncio.Event | None = kwargs.get("cancel_event")
            starts[name] = starts.get(name, 0) + 1
            if name == "A" and starts[name] == 1:
                await asyncio.sleep(0.01)
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.01, peak_mem_mb=32768.0, oom_killed=True, confirmed_oom=True, oom_evidence="cgroup_memory_events")
            # B takes longer and must NOT be cancelled when A OOMs!
            if cev is not None:
                try:
                    await asyncio.wait_for(cev.wait(), timeout=0.06)
                    cancelled_mods.append(name)
                    return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.02, peak_mem_mb=1000.0, cancelled=True)
                except TimeoutError:
                    pass
            olean.write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.06, peak_mem_mb=12000.0)

    compiler = DagCompiler(sandbox=FakeSandbox(), lean_bin="lean", max_parallel=2)  # type: ignore[arg-type]
    res = await compiler.compile_dag(dag=dag, src_root=src_root, out_root=out_root, base_olean_dirs=[], limits=limits, log_fn=lambda _: None)
    assert res.ok is True
    assert "B" not in cancelled_mods
    assert starts["B"] == 1
    assert starts["A"] == 2
    assert res.backoff_steps == 1


@pytest.mark.asyncio
async def test_peak_window_prevents_premature_stepup_after_single_light_module(tmp_path: Path) -> None:
    """One 20G module after a 60G module at 1j/1t must NOT trigger step-up back to 2j/1t on a 64G pool."""
    dag2 = {
        "Conjectures.T.H1": [],
        "Conjectures.T.H2": [],
        "Conjectures.T.LightOne": ["Conjectures.T.H1", "Conjectures.T.H2"],
        "Conjectures.T.NextA": ["Conjectures.T.LightOne"],
        "Conjectures.T.NextB": ["Conjectures.T.LightOne"],
    }
    src_root, out_root = _setup_sources(tmp_path, list(dag2.keys()))
    limits = ResourceLimits(cpus=4.0, memory_mb=65536, compile_timeout_s=60, replay_timeout_s=60)
    seen: dict[str, int] = {}
    logs: list[str] = []

    class FakeSandbox:
        mode = "subprocess"
        sandbox_swap_mb = 0

        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            name = Path(cmd[-1]).stem
            olean = Path(cmd[cmd.index("-o") + 1])
            seen[name] = seen.get(name, 0) + 1
            if name == "H1" and seen[name] == 1:
                await asyncio.sleep(0.01)
                return ExecResult(returncode=137, stdout="", stderr="", wall_s=0.01, peak_mem_mb=65536.0, oom_killed=True, confirmed_oom=True)
            await asyncio.sleep(0.02)
            olean.write_bytes(b"ok")
            if name in ("H1", "H2"):
                return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.02, peak_mem_mb=60000.0)
            if name == "LightOne":
                return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.02, peak_mem_mb=20000.0)
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.02, peak_mem_mb=40000.0)

    compiler = DagCompiler(sandbox=FakeSandbox(), lean_bin="lean", max_parallel=2)  # type: ignore[arg-type]
    res = await compiler.compile_dag(dag=dag2, src_root=src_root, out_root=out_root, base_olean_dirs=[], limits=limits, log_fn=logs.append)
    assert res.ok is True
    assert res.stepup_steps == 0
    assert not any("[OOM-STEPUP]" in ln for ln in logs)


def test_compiler_passes_lean_mem_limit_and_no_async(tmp_path: Path) -> None:
    dag = {"Conjectures.T.One": []}
    src_root, out_root = _setup_sources(tmp_path, list(dag.keys()))
    limits = ResourceLimits(cpus=2.0, memory_mb=16384, compile_timeout_s=30, replay_timeout_s=30)
    captured: list[tuple[list[str], dict[str, str]]] = []

    class Cap:
        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            captured.append((list(cmd), dict(kwargs["env"])))
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=100.0)

    compiler = DagCompiler(
        sandbox=Cap(),  # type: ignore[arg-type]
        lean_bin="lean",
        max_parallel=1,
        lean_memory_mb=12288,
        elab_async=False,
        mimalloc_purge_delay_ms=0,
    )
    res = asyncio.run(compiler.compile_dag(dag=dag, src_root=src_root, out_root=out_root, base_olean_dirs=[], limits=limits, log_fn=lambda _: None))
    assert res.ok is True
    cmd, env = captured[0]
    assert "-M" in cmd and cmd[cmd.index("-M") + 1] == "12288"
    assert "-DElab.async=false" in cmd
    assert env["MIMALLOC_PURGE_DELAY"] == "0"


def test_pool_pressure_accepts_extended_fields() -> None:
    p = PoolMemoryPressure(ram_mb=100.0, swap_mb=50.0, psi_some_avg60=5.0, anon_mb=80.0, pswpin=12, refault_anon=3)
    assert p.anon_mb == 80.0 and p.pswpin == 12 and p.refault_anon == 3


def test_job_metrics_extended_telemetry_roundtrip(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "master.sqlite", tmp_path / "logs")
    try:
        store.create_job(
            job_id="job_tel_1",
            task_id="T-tel-1",
            kind=JobKind.VERIFY_PROOF,
            tier="standard",
            module="Conjectures.Tel",
            entry_file="lean/Conjectures/Tel.lean",
            frozen_statement="True",
            statement_sha256="a" * 64,
            statement_imports=[],
            submission_dag={"Conjectures.Tel": []},
            external_dag={},
            external_sources_sha256={},
            submitter="alice",
            submitter_github_id=1,
            submitted_at=utc_now(),
            model="",
            harness="",
            harness_version="",
            callback_url=None,
            bundle_key=None,
            bundle_sha256="b" * 64,
            file_count=1,
        )
        leased = store.lease_next_job(worker_id="std-1", tier="standard", base_snapshot_id=None, lease_timeout_s=300)
        assert leased is not None
        expected = JobMetrics(
            failure_phase="compiling",
            failure_category="cgroup_oom",
            failure_evidence="memory.events.oom_kill=1",
            confirmed_single_oom=True,
            compile_peak_mem_mb=12000.5,
            compile_peak_ram_mb=11000.25,
            compile_peak_swap_mb=1000.25,
            replay_peak_mem_mb=512.0,
            replay_peak_ram_mb=480.0,
            replay_peak_swap_mb=32.0,
            peak_anon_mb=10500.0,
            peak_file_mb=500.25,
            pswpin_delta=10,
            pswpout_delta=2048,
            refault_anon_delta=7,
            refault_file_delta=3,
            psi_full_delta_us=125000,
            memory_events_delta={"oom_kill": 1, "high": 2},
            budget_wait_ms=4321,
        )
        _row, err, transitioned = store.record_job_result(
            job_id="job_tel_1",
            worker_id="std-1",
            lease_token=str(leased["lease_token"]),
            verdict=Verdict.REJECTED,
            error_code="oom_killed",
            diagnostic="oom",
            manifest=None,
            metrics=expected,
        )
        assert err is None and transitioned is True
        detail = store.get_job_detail("job_tel_1")
        assert detail is not None and detail.metrics is not None
        for field in (
            "failure_phase",
            "failure_category",
            "failure_evidence",
            "confirmed_single_oom",
            "compile_peak_mem_mb",
            "compile_peak_ram_mb",
            "compile_peak_swap_mb",
            "replay_peak_mem_mb",
            "replay_peak_ram_mb",
            "replay_peak_swap_mb",
            "peak_anon_mb",
            "peak_file_mb",
            "pswpin_delta",
            "pswpout_delta",
            "refault_anon_delta",
            "refault_file_delta",
            "psi_full_delta_us",
            "memory_events_delta",
            "budget_wait_ms",
        ):
            assert getattr(detail.metrics, field) == getattr(expected, field), field
    finally:
        store.close()
