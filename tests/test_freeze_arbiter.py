"""Tests for bounded cgroup v2 freeze, chunked memory.reclaim, and watchdog recovery."""

from __future__ import annotations

import os
from pathlib import Path

from goldbach_ci.worker.freeze_arbiter import (
    CgroupFreezeArbiter,
    probe_cgroup_capabilities,
    validate_sandbox_cgroup_target,
)
from goldbach_ci.worker.host_budget import HostMemoryBudget, HostPressureSample


def _make_fake_cg(parent: Path, name: str, *, anon_bytes: int = 512 * 1024 * 1024, pids: list[int] | None = None) -> Path:
    cg = parent / name
    cg.mkdir(parents=True)
    (cg / "cgroup.freeze").write_text("0\n", encoding="ascii")
    (cg / "cgroup.events").write_text("populated 1\nfrozen 0\n", encoding="ascii")
    (cg / "cgroup.procs").write_text("\n".join(str(p) for p in (pids or [999999])) + "\n", encoding="ascii")
    (cg / "memory.current").write_text(str(anon_bytes + 32 * 1024 * 1024), encoding="ascii")
    (cg / "memory.stat").write_text(f"anon {anon_bytes}\nfile 33554432\ninactive_file 16777216\npswpin 0\npswpout 0\n", encoding="ascii")
    (cg / "memory.reclaim").write_text("", encoding="ascii")
    (cg / "memory.low").write_text("0\n", encoding="ascii")
    (cg / "memory.pressure").write_text(
        "some avg10=0.0 avg60=0.0 avg300=0.0 total=0\nfull avg10=0.0 avg60=0.0 avg300=0.0 total=0\n",
        encoding="ascii",
    )
    return cg


def test_allowlist_rejects_parent_slice_outside_and_protected_pids(tmp_path: Path) -> None:
    parent = tmp_path / "workers.slice"
    parent.mkdir()
    outside = tmp_path / "other.slice" / "child.service"
    outside.mkdir(parents=True)
    sub_slice = parent / "nested.slice"
    sub_slice.mkdir()
    child = _make_fake_cg(parent, "gbci-sandbox-1.service", pids=[424242])
    self_child = _make_fake_cg(parent, "gbci-self.service", pids=[os.getpid()])

    assert validate_sandbox_cgroup_target(parent, allowed_parent_dir=parent)[0] is False
    assert validate_sandbox_cgroup_target(outside, allowed_parent_dir=parent)[0] is False
    assert validate_sandbox_cgroup_target(sub_slice, allowed_parent_dir=parent)[0] is False
    assert validate_sandbox_cgroup_target(self_child, allowed_parent_dir=parent)[1] == "contains_protected_pid"
    assert validate_sandbox_cgroup_target(child, allowed_parent_dir=parent, protected_pids={424242})[1] == "contains_protected_pid"
    assert validate_sandbox_cgroup_target(child, allowed_parent_dir=parent) == (True, "ok")


def test_disabled_by_default_and_freeze_unfreeze_keeps_budget_reserve(tmp_path: Path) -> None:
    parent = tmp_path / "workers.slice"
    parent.mkdir()
    cg1 = _make_fake_cg(parent, "sb1.service")
    cg2 = _make_fake_cg(parent, "sb2.service")
    now = [100.0]

    def _fake_write(path: Path, payload: str, timeout_s: float) -> tuple[bool, str]:
        path.write_text(payload + "\n", encoding="ascii")
        if path.name == "cgroup.freeze":
            val = payload.strip()
            (path.parent / "cgroup.events").write_text(f"populated 1\nfrozen {val}\n", encoding="ascii")
        return True, "ok"

    hb = HostMemoryBudget(
        mode="enforce",
        state_path=tmp_path / "b.json",
        budget_mb=16000.0,
        headroom_mb=0.0,
        min_host_available_mb=0.0,
        pressure_sampler=lambda: HostPressureSample(),
    )
    lease1, _ = hb.try_acquire(stage="compile", estimated_mb=12000.0)
    assert lease1 is not None

    arb = CgroupFreezeArbiter(
        enabled=False,
        allowed_parent_dir=parent,
        max_freeze_s=30.0,
        max_freeze_count=2,
        max_concurrent_frozen=1,
        host_budget=hb,
        clock=lambda: now[0],
        write_timeout_runner=_fake_write,
    )
    assert arb.register(lease1.lease_id, cg1) == (True, "ok")
    assert arb.register("l2", cg2) == (True, "ok")
    assert arb.freeze(lease1.lease_id) == (False, "disabled")

    arb.enabled = True
    assert arb.freeze(lease1.lease_id) == (True, "ok")
    # Concurrent frozen cap = 1
    assert arb.freeze("l2") == (False, "max_concurrent_frozen_reached")
    # Budget reserve MUST still be held while frozen
    peer, pdec = hb.try_acquire(stage="compile", estimated_mb=8000.0)
    assert peer is None and pdec.reason == "budget_exceeded"

    # Watchdog thaws after max_freeze_s
    now[0] += 35.0
    thawed = arb.enforce_watchdog_once()
    assert thawed == [lease1.lease_id]
    assert (cg1 / "cgroup.freeze").read_text(encoding="ascii").strip() == "0"

    # Second freeze OK; third hits max_freeze_count=2
    assert arb.freeze(lease1.lease_id) == (True, "ok")
    # One-switch emergency disable unfreezes all and blocks subsequent freezes
    res_map = arb.disable_and_recover()
    assert res_map[lease1.lease_id] == "ok"
    arb.enabled = True
    assert arb.freeze(lease1.lease_id) == (False, "max_freeze_count_reached")
    hb.release(lease1.lease_id)


def test_reclaim_caps_at_anon_ratio_and_handles_eagain_and_no_progress(tmp_path: Path) -> None:
    parent = tmp_path / "workers.slice"
    parent.mkdir()
    mib = 1024 * 1024
    cg = _make_fake_cg(parent, "sb1.service", anon_bytes=1000 * mib)
    writes: list[str] = []
    anon_state = [1000 * mib]

    def _reclaim_writer(path: Path, payload: str, timeout_s: float) -> tuple[bool, str]:
        writes.append(payload)
        if path.name == "memory.reclaim":
            nbytes = int(payload.split()[0])
            if len(writes) == 2:
                return False, "EAGAIN"
            anon_state[0] = max(0, anon_state[0] - nbytes // 2)
            (cg / "memory.stat").write_text(f"anon {anon_state[0]}\nfile 0\ninactive_file 0\n", encoding="ascii")
        return True, "ok"

    arb = CgroupFreezeArbiter(
        enabled=True,
        allowed_parent_dir=parent,
        reclaim_chunk_mb=300,
        max_reclaim_anon_ratio=0.80,
        reclaim_min_progress_mb=16.0,
        write_timeout_runner=_reclaim_writer,
    )
    arb.register("l1", cg)
    # Requesting 10 GiB on 1000 MiB anon is capped to 800 MiB (0.80 * 1000 MiB).
    rr = arb.reclaim("l1", target_bytes=10 * 1024 * mib, swappiness=200)
    assert rr.requested_bytes == 800 * mib
    assert rr.reclaimed_bytes == 150 * mib
    assert rr.chunks_written == 2
    assert rr.error == "EAGAIN"
    assert writes[0] == f"{300 * mib} swappiness=200"

    # Winner memory.low boost is restored on unregister.
    assert arb.boost_winner_memory_low("l1", 256 * mib) == (True, "ok")
    arb.unregister("l1")
    assert any(w == "0" for w in writes)


def test_freeze_confirm_timeout_rolls_back_and_probe_missing(tmp_path: Path) -> None:
    assert probe_cgroup_capabilities(tmp_path / "missing").available is False
    parent = tmp_path / "workers.slice"
    parent.mkdir()
    cg = _make_fake_cg(parent, "sb1.service")
    writes: list[str] = []

    def _never_confirms(path: Path, payload: str, timeout_s: float) -> tuple[bool, str]:
        writes.append(payload)
        return True, "ok"

    arb = CgroupFreezeArbiter(
        enabled=True,
        allowed_parent_dir=parent,
        freeze_confirm_timeout_s=0.05,
        write_timeout_runner=_never_confirms,
    )
    arb.register("l1", cg)
    assert arb.freeze("l1") == (False, "freeze_confirm_timeout")
    assert writes == ["1", "0"]
