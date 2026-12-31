"""Regression coverage for operator compile ceilings and per-worker I/O stalls."""

import asyncio
from pathlib import Path

import pytest

from goldbach_ci.shared.config import WorkerConfig
from goldbach_ci.shared.protocol import ResourceLimits
from goldbach_ci.worker.compiler import DagCompiler
from goldbach_ci.worker.sandbox import ExecResult, PoolMemoryPressure, SandboxRunner


def test_hz_grh_lease_matches_enforced_pool(monkeypatch):
    profile = Path(__file__).resolve().parents[1] / "deploy" / "grh-stability.env"
    for line in profile.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            monkeypatch.setenv(*line.split("=", 1))
    cfg = WorkerConfig.load(None)
    sandbox = SandboxRunner(worker_id="grh-2", sandbox_swap_mb=cfg.sandbox_swap_mb)
    ram, swap, strict = sandbox.pool_limits(65536)
    assert strict and ram == cfg.max_memory_mb == 28672
    assert swap == cfg.sandbox_swap_mb == 8192
    assert cfg.max_parallel_modules == 2


def test_worker_operator_overrides(tmp_path, monkeypatch):
    config = tmp_path / "worker.toml"
    config.write_text("max_parallel_modules=8\nthrash_io_full_avg60=90\n")
    monkeypatch.setenv("CI_WORKER_MAX_PARALLEL_MODULES", "2")
    monkeypatch.setenv("CI_WORKER_THRASH_IO_FULL_AVG60", "37.5")
    monkeypatch.setenv("CI_WORKER_THRASH_SWAP_MB", "4096")
    cfg = WorkerConfig.load(config)
    assert (cfg.max_parallel_modules, cfg.thrash_io_full_avg60, cfg.thrash_swap_mb) == (2, 37.5, 4096)
    monkeypatch.setenv("CI_WORKER_MAX_PARALLEL_MODULES", "0")
    with pytest.raises(ValueError, match="max_parallel_modules"):
        WorkerConfig.load(config)


class Sandbox:
    sandbox_swap_mb = 8192

    def __init__(self, *, stall_calls=0):
        self.stall_calls = stall_calls
        self.calls = self.active = self.peak = 0

    async def run(self, cmd, *, cancel_event, **kwargs):
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.calls += 1
        try:
            if self.calls <= self.stall_calls:
                await asyncio.wait_for(cancel_event.wait(), 2)
                return ExecResult(returncode=-15, stdout="", stderr="", peak_mem_mb=128, wall_s=0.1, cancelled=True)
            await asyncio.sleep(0.01)
            assert not cancel_event.is_set()
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", peak_mem_mb=128, wall_s=0.01)
        finally:
            self.active -= 1


async def run_compile(tmp_path, sandbox, *, profile, dependency=False, io=90, swap=4096):
    compiler = DagCompiler(
        sandbox=sandbox, lean_bin="lean", max_parallel=2, thrash_poll_interval_s=0.005,
        thrash_backoff_sustain_s=0.03, thrash_abort_sustain_s=0.05,
        thrash_sampler=lambda: PoolMemoryPressure(
            ram_mb=20000, swap_mb=swap, psi_some_avg60=0.1, io_full_avg60=io,
        ),
    )
    logs = []
    result = await compiler.compile_dag(
        dag={f"Conjectures.Hz.M{i}": [] for i in range(6)}, src_root=tmp_path,
        out_root=tmp_path / "out", base_olean_dirs=[], compile_profile=profile,
        limits=ResourceLimits(cpus=8, memory_mb=28672, compile_timeout_s=300, replay_timeout_s=300),
        log_fn=logs.append, is_dependency_phase=dependency,
    )
    return result, logs


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", [False, True])
@pytest.mark.parametrize(("profile", "expected"), [(None, 2), ("8j1t", 2), ("4j2t", 2), ("1j1t", 1)])
async def test_operator_ceiling_across_profiles_and_phases(tmp_path, dependency, profile, expected):
    sandbox = Sandbox()
    result, _ = await run_compile(tmp_path, sandbox, profile=profile, dependency=dependency, swap=0)
    assert result.ok and sandbox.peak == expected and result.backoff_steps == 0


@pytest.mark.asyncio
async def test_io_stall_cancels_blocked_wave_then_retries(tmp_path):
    sandbox = Sandbox(stall_calls=2)
    result, logs = await run_compile(tmp_path, sandbox, profile="8j1t")
    assert result.ok and result.backoff_steps == 1 and len(result.compiled) == 6
    assert any("ZRAM-THRASH-BACKOFF" in line and "IO PSI full avg60=90.0%" in line for line in logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", [False, True])
async def test_single_io_stall_is_not_proof_of_oom(tmp_path, dependency):
    result, _ = await run_compile(tmp_path, Sandbox(stall_calls=1), profile="1j1t", dependency=dependency)
    assert not result.ok and not result.confirmed_single_oom
    assert result.error_code == "io_pressure_abort"
    assert "io_full_avg60=90.0" in result.failure_evidence
