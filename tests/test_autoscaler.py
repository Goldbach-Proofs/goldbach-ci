"""Unit tests for the external load-aware GRH autoscaler watchdog."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from goldbach_ci.autoscaler import (
    AutoscalerConfig,
    AutoscalerEngine,
    ManagedWorkerState,
    SignalSample,
    _psi_avg60,
    summarize_signal_log,
)


def _mk_workers(
    count: int,
    *,
    busy_indices: set[int] | None = None,
    stage: str = "compiling",
    draining_indices: set[int] | None = None,
) -> list[ManagedWorkerState]:
    busy = busy_indices or set()
    draining = draining_indices or set()
    out: list[ManagedWorkerState] = []
    for i in range(1, count + 1):
        is_busy = i in busy
        is_drain = i in draining
        out.append(
            ManagedWorkerState(
                worker_id=f"grh-{i}",
                index=i,
                status="draining" if is_drain else "online",
                drain_requested=is_drain,
                active_job_id=f"job-{i}" if is_busy else None,
                active_stage=stage if is_busy else "",
            )
        )
    return out


def _sample(
    ts: float,
    *,
    workers: list[ManagedWorkerState],
    queued: int = 0,
    oldest_wait: float = 0.0,
    load1: float = 5.0,
    cpu_pct: float = 15.0,
    slice_ram: float = 40.0,
    zram_phys: float = 5.0,
    disk_swap: float = 0.0,
    provisioned: list[int] | None = None,
) -> SignalSample:
    return SignalSample(
        ts=ts,
        iso_time=f"2026-12-10T00:00:{int(ts) % 60:02d}Z",
        host_cpus=48,
        load1=load1,
        cpu_busy_pct=cpu_pct,
        mem_avail_gb=251.0 - slice_ram,
        slice_ram_gb=slice_ram,
        slice_swap_gb=zram_phys * 2.5,
        zram_data_gb=zram_phys * 2.5,
        zram_phys_gb=zram_phys,
        zram_ratio=2.5 if zram_phys > 0 else None,
        disk_swap_mb=disk_swap,
        jobs_queued=queued,
        jobs_running=sum(1 for w in workers if w.active_job_id),
        oldest_queue_wait_s=oldest_wait,
        workers=workers,
        provisioned_indices=provisioned if provisioned is not None else list(range(1, 17)),
    )


def test_guarded_scaler_blocks_on_missing_data_and_resets_streak(tmp_path: Path) -> None:
    cfg = AutoscalerConfig(min_workers=2, base_workers=3, max_workers=5, scale_up_sustain_samples=2,
                           scale_up_min_available_gb=36, scale_up_max_io_full_avg60=8,
                           scale_up_max_memory_some_avg60=10, pressure_io_full_avg60=40,
                           pressure_min_available_gb=16, pressure_sustain_samples=2)
    sample = replace(_sample(1000, workers=_mk_workers(3, busy_indices={1, 2, 3}), queued=40),
                     io_full_avg60=0, memory_some_avg60=0)
    for override in [dict(io_full_avg60=None), dict(memory_some_avg60=None), dict(io_full_avg60=9),
                     dict(memory_some_avg60=11), dict(mem_avail_gb=30), dict(zram_phys_gb=36)]:
        engine = AutoscalerEngine(cfg)
        assert engine.evaluate(sample).action == 'noop'
        assert engine.evaluate(replace(sample, ts=1015, **override)).action == 'noop'
        assert engine.evaluate(replace(sample, ts=1030)).action == 'noop'
        assert engine.evaluate(replace(sample, ts=1045)).action == 'scale_up'
    for override in [dict(mem_avail_gb=10), dict(io_full_avg60=90)]:
        engine = AutoscalerEngine(cfg)
        assert engine.evaluate(replace(sample, **override)).action == 'noop'
        assert engine.evaluate(replace(sample, ts=1015, **override)).action == 'pressure_scale_down'
    psi = tmp_path / 'io'
    assert _psi_avg60(psi, 'full') is None
    psi.write_text('some avg60=13.0\nfull avg10=0.1 avg60=41.2 avg300=3\n')
    assert _psi_avg60(psi, 'full') == 41.2
    psi.write_text('full avg60=nan\n')
    assert _psi_avg60(psi, 'full') is None


def test_scale_up_normal_burst_and_cooldown() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6, 7}, stage="replaying")

    # Needs 3 sustained ticks (~45s) before firing
    d1 = eng.evaluate(_sample(1000, workers=w8, queued=10, load1=4.0, slice_ram=50.0))
    d2 = eng.evaluate(_sample(1015, workers=w8, queued=12, load1=4.2, slice_ram=52.0))
    assert d1.action == "noop"
    assert d2.action == "noop"

    # 3rd tick fires normal +2 scale_up (grh-9, grh-10)
    d3 = eng.evaluate(_sample(1030, workers=w8, queued=14, load1=4.5, slice_ram=55.0))
    assert d3.action == "scale_up"
    assert d3.targets == ["grh-9", "grh-10"]

    # During 90s cooldown, even a huge burst cannot re-trigger immediately
    w10 = _mk_workers(10, busy_indices=set(range(1, 10)), stage="replaying")
    for t in (1045, 1060, 1075, 1090):
        dc = eng.evaluate(_sample(t, workers=w10, queued=80, load1=6.0, slice_ram=60.0))
        assert dc.action == "noop"

    # Once cooldown passes (>= 1030 + 90 = 1120) and sustained, burst (+4) fires!
    assert eng.evaluate(_sample(1125, workers=w10, queued=80, load1=6.0, slice_ram=60.0)).action == "scale_up"


def test_scale_up_blocked_when_host_has_no_headroom() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6, 7, 8}, stage="compiling")

    # Queue is huge (40), but host slice_ram is already 170G >= 155G -> MUST NOT scale up
    for t in (1000, 1015, 1030, 1045, 1060):
        d = eng.evaluate(_sample(t, workers=w8, queued=40, load1=35.0, cpu_pct=82.0, slice_ram=170.0))
        assert d.action == "noop"
        assert "blocked by headroom" in d.reason


def test_pressure_scale_down_respects_hard_floor_of_6() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)

    # 8 workers active under severe RAM pressure (195G >= 185G for 4 ticks) -> shed grh-8
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6, 7}, stage="compiling")  # grh-8 is idle
    for t in (1000, 1015, 1030):
        assert eng.evaluate(_sample(t, workers=w8, slice_ram=195.0)).action == "noop"
    d = eng.evaluate(_sample(1045, workers=w8, slice_ram=195.0))
    assert d.action == "pressure_scale_down"
    assert d.targets == ["grh-8"]

    # When already at min_workers=6, NEVER scale down below 6 even under pressure
    w6 = _mk_workers(6, busy_indices={1, 2, 3, 4, 5}, stage="compiling")
    for t in (1300, 1315, 1330, 1345, 1360):
        d6 = eng.evaluate(_sample(t, workers=w6, slice_ram=200.0, zram_phys=70.0))
        assert d6.action == "noop"


def test_idle_scale_down_returns_smoothly_to_base_8_and_never_kills_busy() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=16, dry_run=True)
    eng = AutoscalerEngine(cfg)

    # 10 workers online, grh-10 busy, grh-9 & grh-8 idle, queue empty for >= 300s
    w10 = _mk_workers(10, busy_indices={1, 2, 3, 4, 5, 6, 7, 10}, stage="replaying")
    assert eng.evaluate(_sample(2000, workers=w10, queued=0)).action == "noop"
    assert eng.evaluate(_sample(2150, workers=w10, queued=0)).action == "noop"
    # At 2305 (305s >= 300s), should pick highest-numbered IDLE worker (grh-9), NOT busy grh-10!
    d = eng.evaluate(_sample(2305, workers=w10, queued=0))
    assert d.action == "idle_scale_down"
    assert d.targets == ["grh-9"]

    # At base_workers=8, idle scale-down NEVER triggers even when all 8 are idle
    w8_idle = _mk_workers(8)
    for t in (3000, 3200, 3500, 3800):
        assert eng.evaluate(_sample(t, workers=w8_idle, queued=0)).action == "noop"


def test_summarize_signal_log(tmp_path: Path) -> None:
    log_p = tmp_path / "signals.jsonl"
    rows = [
        {
            "time": "2026-12-10T01:00:00Z",
            "action": "noop",
            "targets": [],
            "reason": "steady",
            "queued": 0,
            "load1": 3.0,
            "cpu_pct": 10.0,
            "slice_ram_gb": 40.0,
            "zram_phys_gb": 5.0,
        },
        {
            "time": "2026-12-10T01:05:00Z",
            "action": "scale_up",
            "targets": ["grh-9", "grh-10"],
            "reason": "normal queue demand",
            "queued": 12,
            "load1": 8.5,
            "cpu_pct": 22.0,
            "slice_ram_gb": 65.0,
            "zram_phys_gb": 9.0,
        },
    ]
    log_p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    report = summarize_signal_log(log_p)
    assert "Samples : 2" in report
    assert "scale_up=1" in report
    assert "grh-9" in report


@pytest.mark.asyncio
async def test_autoscaler_records_per_worker_and_all_tier_telemetry(tmp_path: Path) -> None:
    import httpx2

    from goldbach_ci.autoscaler import AutoscalerWatchdog

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/admin/v1/overview":
            return httpx2.Response(
                200,
                json={
                    "maintenance": {"enabled": False, "reject_new_jobs": False},
                    "tiers": [
                        {"tier": "standard", "workers_online": 2, "workers_busy": 1, "jobs_queued": 12, "jobs_running": 1},
                        {"tier": "grh", "workers_online": 6, "workers_busy": 2, "jobs_queued": 5, "jobs_running": 2},
                        {"tier": "statement", "workers_online": 1, "workers_busy": 0, "jobs_queued": 3, "jobs_running": 0},
                    ],
                },
            )
        if request.url.path == "/api/admin/v1/workers":
            return httpx2.Response(
                200,
                json=[
                    {
                        "worker_id": "std-1",
                        "tier": "standard",
                        "status": "online",
                        "drain_requested": False,
                        "worker_cpu_cores": 2.45,
                        "worker_ram_mb": 4120.3,
                        "worker_swap_mb": 256.0,
                        "worker_mem_mb": 4376.3,
                        "worker_peak_mem_mb": 5100.0,
                        "active_sandboxes": 2,
                        "active_job_id": "job_std_1",
                        "active_job_task_id": "L-small",
                        "active_stage": "compiling",
                        "active_progress": "2/4",
                    },
                    {
                        "worker_id": "grh-1",
                        "tier": "grh",
                        "status": "online",
                        "drain_requested": False,
                        "worker_cpu_cores": 7.8,
                        "worker_ram_mb": 28400.0,
                        "worker_swap_mb": 9100.5,
                        "worker_mem_mb": 37500.5,
                        "worker_peak_mem_mb": 41000.0,
                        "active_sandboxes": 4,
                        "active_job_id": "job_grh_1",
                        "active_job_task_id": "L-big",
                        "active_stage": "compiling",
                        "active_progress": "50/128",
                    },
                ],
            )
        if request.url.path == "/api/admin/v1/jobs":
            return httpx2.Response(200, json={"items": []})
        return httpx2.Response(404)

    jsonl = tmp_path / "autoscaler-signals.jsonl"
    cfg = AutoscalerConfig(
        dry_run=True,
        jsonl_log_path=str(jsonl),
        workers_env_dir=str(tmp_path),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler), base_url="http://test") as client:
        daemon = AutoscalerWatchdog(cfg, http_client=client)
        await daemon.tick_once()

    lines = jsonl.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["maintenance"] is False
    assert rec["tiers"]["standard"] == {"queued": 12, "running": 1, "online": 2, "busy": 1}
    assert rec["tiers"]["grh"] == {"queued": 5, "running": 2, "online": 6, "busy": 2}
    assert rec["tiers"]["statement"] == {"queued": 3, "running": 0, "online": 1, "busy": 0}
    wmap = {w["id"]: w for w in rec["workers"]}
    assert set(wmap.keys()) == {"grh-1", "std-1"}
    assert wmap["std-1"]["ram_mb"] == 4120.3
    assert wmap["std-1"]["swap_mb"] == 256.0
    assert wmap["std-1"]["cpu"] == 2.45
    assert wmap["std-1"]["job"] == "job_std_1"
    assert wmap["grh-1"]["mem_mb"] == 37500.5
    assert wmap["grh-1"]["stage"] == "compiling"


def test_read_cgroup_working_set_bytes_subtracts_inactive_file(tmp_path: Path) -> None:
    from goldbach_ci.autoscaler import _read_cgroup_working_set_bytes

    gib = 1024**3
    (tmp_path / "memory.current").write_text(str(180 * gib), encoding="ascii")
    (tmp_path / "memory.stat").write_text(
        f"anon {70 * gib}\nfile {95 * gib}\ninactive_file {85 * gib}\nactive_file {10 * gib}\n",
        encoding="ascii",
    )
    assert _read_cgroup_working_set_bytes(tmp_path) == 95 * gib

    # Falls back to full memory.current when memory.stat is absent
    (tmp_path / "memory.stat").unlink()
    assert _read_cgroup_working_set_bytes(tmp_path) == 180 * gib


def test_scale_up_prefers_undraining_idle_draining_slots_before_new_units() -> None:
    cfg = AutoscalerConfig(min_workers=6, base_workers=8, max_workers=12, dry_run=True)
    eng = AutoscalerEngine(cfg)

    # Case 1: grh-1..6 busy, grh-7 & grh-8 online+draining+idle (e.g. stale drain_requested after reboot),
    # burst queue wants +4 -> MUST reclaim grh-7, grh-8 first, then start grh-9, grh-10.
    w8 = _mk_workers(8, busy_indices={1, 2, 3, 4, 5, 6}, draining_indices={7, 8}, stage="compiling")
    assert eng.evaluate(_sample(1000, workers=w8, queued=40, load1=5.0, slice_ram=40.0)).action == "noop"
    assert eng.evaluate(_sample(1015, workers=w8, queued=40, load1=5.0, slice_ram=40.0)).action == "noop"
    d = eng.evaluate(_sample(1030, workers=w8, queued=40, load1=5.0, slice_ram=40.0))
    assert d.action == "scale_up"
    assert d.targets == ["grh-7", "grh-8", "grh-9", "grh-10"]

    # Case 2: All 12 slots present, with 10 active + 2 idle draining (grh-7, grh-8).
    # occupied_slots=10 < max_workers=12 -> MUST still reclaim grh-7 & grh-8 instead of deadlocking at max_workers!
    eng2 = AutoscalerEngine(cfg)
    w12 = _mk_workers(
        12,
        busy_indices={1, 2, 3, 4, 5, 6, 9, 10, 11, 12},
        draining_indices={7, 8},
        stage="replaying",
    )
    for t in (2000, 2015):
        assert eng2.evaluate(_sample(t, workers=w12, queued=20, load1=8.0, slice_ram=60.0)).action == "noop"
    d2 = eng2.evaluate(_sample(2030, workers=w12, queued=20, load1=8.0, slice_ram=60.0))
    assert d2.action == "scale_up"
    assert d2.targets == ["grh-7", "grh-8"]

    # Case 3: Busy draining workers MUST still occupy a slot and MUST NOT be picked as undrain targets
    # when max_workers is already reached by active + busy_draining.
    eng3 = AutoscalerEngine(cfg)
    w12_busy_drain = _mk_workers(
        12,
        busy_indices=set(range(1, 13)),
        draining_indices={7, 8},
        stage="replaying",
    )
    for t in (3000, 3015, 3030):
        d3 = eng3.evaluate(_sample(t, workers=w12_busy_drain, queued=20, load1=8.0, slice_ram=60.0))
        assert d3.action == "noop"


