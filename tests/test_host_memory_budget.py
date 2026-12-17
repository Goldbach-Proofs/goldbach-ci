"""Tests for host-wide cross-worker memory budget admission coordinator."""

from __future__ import annotations

import asyncio
import multiprocessing
import time
from pathlib import Path
from typing import Any

import pytest

from goldbach_ci.shared.protocol import ResourceLimits
from goldbach_ci.worker.compiler import DagCompiler
from goldbach_ci.worker.host_budget import (
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
    PRIORITY_SHADOW,
    HostMemoryBudget,
    HostPressureSample,
    resolve_slice_cgroup_dir,
)
from goldbach_ci.worker.sandbox import ExecResult


def _mp_race_worker(state_path: str, tier: str, stage: str, barrier: Any, out_q: Any) -> None:
    hb = HostMemoryBudget(
        mode="enforce",
        state_path=state_path,
        budget_mb=16000.0,
        headroom_mb=2000.0,
        min_host_available_mb=0.0,
        pressure_sampler=lambda: HostPressureSample(),
        worker_id=f"w-{tier}",
        tier=tier,
    )
    barrier.wait(timeout=10.0)
    lease, dec = hb.try_acquire(stage=stage, estimated_mb=10000.0, unit_name="m")  # type: ignore[arg-type]
    # Keep lease alive briefly so peer observes the active reservation before release.
    time.sleep(0.15)
    out_q.put((tier, stage, dec.admitted, dec.reason))
    if lease is not None:
        hb.release(lease.lease_id)


def test_cross_tier_compile_and_replay_last_slot_race(tmp_path: Path) -> None:
    state = tmp_path / "budget.json"
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_race_worker, args=(str(state), "standard", "compile", barrier, q))
    p2 = ctx.Process(target=_mp_race_worker, args=(str(state), "grh", "replay", barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=15.0)
    p2.join(timeout=15.0)
    assert p1.exitcode == 0 and p2.exitcode == 0
    results = [q.get(timeout=5.0), q.get(timeout=5.0)]
    admitted = [r for r in results if r[2] is True]
    denied = [r for r in results if r[2] is False]
    assert len(admitted) == 1
    assert len(denied) == 1 and denied[0][3] == "budget_exceeded"


def test_modes_off_record_enforce_and_deadlock_floor(tmp_path: Path) -> None:
    state = tmp_path / "b.json"
    sample = HostPressureSample(parent_current_mb=12000.0, parent_inactive_file_mb=2000.0, host_available_mb=20000.0)

    off = HostMemoryBudget(mode="off", state_path=state, budget_mb=8000.0, pressure_sampler=lambda: sample)
    l_off, d_off = off.try_acquire(stage="compile", estimated_mb=50000.0)
    assert l_off is None and d_off.admitted is True and d_off.reason == "mode_off"

    # Single formal lease on idle host gets deadlock-free floor even when larger than budget.
    enf = HostMemoryBudget(mode="enforce", state_path=state, budget_mb=16000.0, headroom_mb=2000.0, pressure_sampler=lambda: sample)
    l1, d1 = enf.try_acquire(stage="compile", estimated_mb=30000.0)
    assert l1 is not None and d1.admitted is True and d1.reason == "deadlock_free_floor"

    # Second concurrent lease is denied in enforce mode.
    l2, d2 = enf.try_acquire(stage="replay", estimated_mb=1000.0)
    assert l2 is None and d2.admitted is False and d2.reason == "budget_exceeded"

    # Record mode reports would_admit=False but still admits for observation.
    rec = HostMemoryBudget(mode="record", state_path=state, budget_mb=16000.0, headroom_mb=2000.0, pressure_sampler=lambda: sample)
    l3, d3 = rec.try_acquire(stage="replay", estimated_mb=1000.0)
    assert l3 is not None and d3.admitted is True and d3.would_admit is False
    assert d3.reason == "record_only:budget_exceeded"
    rec.release(l3.lease_id)
    enf.release(l1.lease_id)


def test_shadow_yields_to_formal_waiter_and_ratio(tmp_path: Path) -> None:
    state = tmp_path / "b.json"
    hb = HostMemoryBudget(
        mode="enforce",
        state_path=state,
        budget_mb=20000.0,
        headroom_mb=1000.0,
        shadow_max_ratio=0.65,
        min_host_available_mb=0.0,
        pressure_sampler=lambda: HostPressureSample(),
    )
    # 13000 limit for shadow; 10000 + 1000 + 3000 = 14000 > 13000 -> denied
    l1, _ = hb.try_acquire(stage="compile", estimated_mb=10000.0)
    assert l1 is not None
    ls, ds = hb.try_acquire(stage="shadow", estimated_mb=3000.0, priority=PRIORITY_SHADOW)
    assert ls is None and ds.admitted is False and ds.reason == "shadow_ratio_exceeded"

    # Smaller shadow fits ratio (10000 + 1000 + 1000 = 12000 <= 13000) unless a formal waiter exists.
    l_wait, _ = hb.try_acquire(stage="replay", estimated_mb=12000.0, waiter_id="w-formal", register_waiter=True)
    assert l_wait is None
    ls2, ds2 = hb.try_acquire(stage="shadow", estimated_mb=1000.0, priority=PRIORITY_SHADOW)
    assert ls2 is None and ds2.admitted is False and ds2.reason == "shadow_yield_formal_waiter"
    hb.clear_waiter("w-formal")

    ls3, ds3 = hb.try_acquire(stage="shadow", estimated_mb=1000.0, priority=PRIORITY_SHADOW)
    assert ls3 is not None and ds3.admitted is True
    hb.release(ls3.lease_id)
    hb.release(l1.lease_id)


def test_orphan_reap_ttl_and_pid_reuse_and_frozen_retains_reserve(tmp_path: Path) -> None:
    now = [1000.0]
    alive = [True]
    state = tmp_path / "b.json"
    hb = HostMemoryBudget(
        mode="enforce",
        state_path=state,
        budget_mb=16000.0,
        headroom_mb=0.0,
        lease_ttl_s=30.0,
        min_host_available_mb=0.0,
        pressure_sampler=lambda: HostPressureSample(),
        clock=lambda: now[0],
        pid_alive_fn=lambda pid, st: alive[0],
    )
    l1, _ = hb.try_acquire(stage="compile", estimated_mb=12000.0)
    assert l1 is not None
    # Freezing must NOT release reservation.
    assert hb.set_frozen(l1.lease_id, True) is True
    l2, d2 = hb.try_acquire(stage="compile", estimated_mb=8000.0)
    assert l2 is None and d2.reason == "budget_exceeded"

    # Simulate dead/reused PID -> reaped immediately on next acquire.
    alive[0] = False
    l3, d3 = hb.try_acquire(stage="compile", estimated_mb=8000.0)
    assert l3 is not None and d3.reaped_orphans == 1

    # Simulate TTL expiry.
    alive[0] = True
    now[0] += 35.0
    snap = hb.snapshot()
    assert snap["reaped"] == 1 and snap["leases"] == []


def test_starvation_guard_and_parent_inactive_file_not_double_counted(tmp_path: Path) -> None:
    now = [500.0]
    state = tmp_path / "b.json"
    # 50G page cache (45G inactive_file) + 10G working set; must NOT look like 55G used!
    sample = HostPressureSample(
        parent_current_mb=55000.0,
        parent_inactive_file_mb=45000.0,
        parent_memory_max_mb=64000.0,
        host_available_mb=50000.0,
    )
    hb = HostMemoryBudget(
        mode="enforce",
        state_path=state,
        budget_mb=64000.0,
        headroom_mb=4000.0,
        starvation_guard_s=60.0,
        pressure_sampler=lambda: sample,
        clock=lambda: now[0],
    )
    l1, d1 = hb.try_acquire(stage="compile", estimated_mb=20000.0)
    assert l1 is not None and d1.admitted is True and d1.parent_used_mb == 10000.0
    # Once l1 reports current_mb=10000 already inside parent_used_mb, remaining growth is 10000 (not 20000).
    assert hb.renew(l1.lease_id, current_mb=10000.0) is True
    # Large waiter registers for 45000 -> cannot fit yet (10000 + 10000 + 45000 + 4000 > 64000).
    lb, db = hb.try_acquire(stage="replay", estimated_mb=45000.0, waiter_id="big", register_waiter=True, priority=PRIORITY_NORMAL)
    assert lb is None and db.reason == "budget_exceeded"
    # Before starvation guard, small newcomer fits (10000 + 10000 + 5000 + 4000 = 29000 <= 64000).
    ls, ds = hb.try_acquire(stage="compile", estimated_mb=5000.0, priority=PRIORITY_NORMAL)
    assert ls is not None and ds.admitted is True
    hb.release(ls.lease_id)
    # After 65s waiting (with normal waiter heartbeat refresh keeping enqueued_ts intact),
    # small normal newcomer yields; higher-priority formal request is still checked on capacity.
    now[0] += 35.0
    lb_refresh, _ = hb.try_acquire(stage="replay", estimated_mb=45000.0, waiter_id="big", register_waiter=True, priority=PRIORITY_NORMAL)
    assert lb_refresh is None
    now[0] += 30.0
    ls2, ds2 = hb.try_acquire(stage="compile", estimated_mb=5000.0, priority=PRIORITY_NORMAL)
    assert ls2 is None and ds2.reason == "starvation_guard_yield"
    lh, dh = hb.try_acquire(stage="compile", estimated_mb=5000.0, priority=PRIORITY_HIGH)
    assert lh is not None and dh.admitted is True
    hb.release(lh.lease_id)
    hb.release(l1.lease_id)


def test_degraded_fallback_caps_to_one_local_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hb = HostMemoryBudget(mode="enforce", state_path=tmp_path / "x.json", budget_mb=16000.0)
    monkeypatch.setattr(hb, "_locked_state", lambda: (_ for _ in ()).throw(OSError("lockfs down")))
    l1, d1 = hb.try_acquire(stage="compile", estimated_mb=4000.0)
    assert l1 is not None and d1.degraded is True and d1.admitted is True
    l2, d2 = hb.try_acquire(stage="compile", estimated_mb=4000.0)
    assert l2 is None and d2.degraded is True and d2.admitted is False and d2.reason == "degraded_local_cap"
    ls, ds = hb.try_acquire(stage="shadow", estimated_mb=1000.0)
    assert ls is None and ds.degraded is True and ds.reason == "degraded_deny_shadow"
    hb.release(l1.lease_id)


@pytest.mark.asyncio
async def test_compiler_waits_for_host_budget_and_releases(tmp_path: Path) -> None:
    state = tmp_path / "b.json"
    hb = HostMemoryBudget(
        mode="enforce",
        state_path=state,
        budget_mb=10000.0,
        headroom_mb=0.0,
        min_host_available_mb=0.0,
        pressure_sampler=lambda: HostPressureSample(),
    )
    # Hold 8000 MiB externally so compiler's 4096 MiB must wait briefly.
    held, _ = hb.try_acquire(stage="replay", estimated_mb=8000.0)
    assert held is not None

    src_root = tmp_path / "src"
    out_root = tmp_path / "out"
    p = src_root / "Conjectures" / "T" / "A.lean"
    p.parent.mkdir(parents=True)
    p.write_text("-- stub\n", encoding="utf-8")
    out_root.mkdir()

    class StubSandbox:
        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=1000.0)

    async def _release_soon() -> None:
        await asyncio.sleep(0.08)
        hb.release(held.lease_id)

    compiler = DagCompiler(sandbox=StubSandbox(), lean_bin="lean", max_parallel=1, host_budget=hb)  # type: ignore[arg-type]
    releaser = asyncio.create_task(_release_soon())
    logs: list[str] = []
    res = await compiler.compile_dag(
        dag={"Conjectures.T.A": []},
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=ResourceLimits(cpus=2.0, memory_mb=16000, compile_timeout_s=30, replay_timeout_s=30),
        log_fn=logs.append,
    )
    await releaser
    assert res.ok is True
    assert res.budget_wait_ms > 0
    assert hb.snapshot()["leases"] == []


def test_resolve_slice_cgroup_dir_rejects_traversal() -> None:
    assert resolve_slice_cgroup_dir("") is None
    assert resolve_slice_cgroup_dir("../etc") is None
    assert resolve_slice_cgroup_dir("foo/bar.slice") is None


@pytest.mark.asyncio
async def test_compiler_overlapping_admission_waits_credit_deadline_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from goldbach_ci.worker import compiler as compiler_mod

    src_root = tmp_path / "src"
    out_root = tmp_path / "out"
    for name in ("A", "B", "C"):
        p = src_root / "Conjectures" / "T" / f"{name}.lean"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("import Init\n", encoding="utf-8")

    now = [100.0]
    live_base_deadline = [160.0]
    monkeypatch.setattr(compiler_mod.time, "monotonic", lambda: now[0])

    waiting = 0
    both_waiting = asyncio.Event()

    class BarrierBudget:
        mode = "enforce"

        async def acquire(self, *, unit_name: str, **kwargs: Any) -> tuple[Any, Any, int]:
            nonlocal waiting
            if unit_name in ("Conjectures.T.A", "Conjectures.T.B"):
                waiting += 1
                if waiting == 2:
                    now[0] = 110.0
                    both_waiting.set()
                await both_waiting.wait()
                return SimpleNamespace(lease_id=unit_name), SimpleNamespace(admitted=True, would_admit=True, mode="enforce"), 10_000
            return SimpleNamespace(lease_id=unit_name), SimpleNamespace(admitted=True, would_admit=True, mode="enforce"), 0

        def release(self, lease_id: str) -> None:
            pass

    deadlines: dict[str, tuple[float, float]] = {}

    class RecordingSandbox:
        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            out_path = Path(cmd[cmd.index("-o") + 1])
            mod_name = out_path.stem
            dl_fn = kwargs["deadline_fn"]
            before_boost = dl_fn()
            live_base_deadline[0] += 5.0
            after_boost = dl_fn()
            live_base_deadline[0] -= 5.0
            deadlines[mod_name] = (before_boost, after_boost)
            out_path.write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=100.0)

    dag = {
        "Conjectures.T.A": [],
        "Conjectures.T.B": [],
        "Conjectures.T.C": ["Conjectures.T.A", "Conjectures.T.B"],
    }
    comp = DagCompiler(sandbox=RecordingSandbox(), lean_bin="lean", max_parallel=2, host_budget=BarrierBudget())  # type: ignore[arg-type]
    res = await comp.compile_dag(
        dag=dag,
        src_root=src_root,
        out_root=out_root,
        base_olean_dirs=[],
        limits=ResourceLimits(cpus=2.0, memory_mb=16000, compile_timeout_s=60, replay_timeout_s=30),
        log_fn=lambda _: None,
        deadline_fn=lambda: live_base_deadline[0],
        compile_profile="2j1t",
    )
    assert res.ok is True
    # Cumulative telemetry keeps both waits (20s), while deadline credits the overlapping 10s span once.
    assert res.budget_wait_ms == 20_000
    assert deadlines["A"] == (170.0, 175.0)
    assert deadlines["B"] == (170.0, 175.0)
    assert deadlines["C"] == (170.0, 175.0)
