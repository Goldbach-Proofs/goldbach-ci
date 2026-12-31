"""External load-aware GRH worker autoscaler watchdog (dry-run & apply modes).

Designed as a decoupled host-side daemon (`goldbach-ci autoscaler run`) that observes:
  - Kernel cgroup v2 slice memory/swap (`goldbach-ci-workers.slice`)
  - Pure-RAM zstd zram physical footprint (`/sys/block/zram*/mm_stat`) & disk swap (`/proc/swaps`)
  - Host CPU utilization (`/proc/stat` delta) & 1-minute load average (`/proc/loadavg`)
  - Master queue depth, oldest queue wait time, and per-worker execution stages

And makes hysteresis + cooldown protected scaling decisions for `grh-1..N` while
enforcing the configured worker floor and never force-killing active Lean jobs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import time
import tomllib
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx2
from pydantic import BaseModel, Field

from .worker.sysinfo import _slice_cgroup_dir

LOG = logging.getLogger("goldbach_ci.autoscaler")

ActionKind = Literal["noop", "scale_up", "pressure_scale_down", "idle_scale_down"]


class AutoscalerConfig(BaseModel):
    master_url: str = "http://127.0.0.1:8780"
    admin_token: str = ""
    admin_token_file: str = "/var/lib/goldbach-ci-v4/.admin_token"

    tier: str = "grh"
    worker_prefix: str = "grh-"
    service_template: str = "goldbach-ci-worker@{worker_id}.service"
    workers_env_dir: str = "/etc/goldbach-ci-v4/workers"
    sandbox_slice: str = "goldbach-ci-workers.slice"

    # Hard bounds
    min_workers: int = Field(default=6, ge=1)
    base_workers: int = Field(default=8, ge=1)
    max_workers: int = Field(default=16, ge=1)

    poll_interval_s: float = Field(default=15.0, ge=2.0)
    window_samples: int = Field(default=4, ge=1, le=60)

    # Scale-up thresholds (queue pressure + host headroom)
    scale_up_queue_min: int = 4
    scale_up_oldest_wait_s: float = 45.0
    scale_up_burst_queue: int = 25
    scale_up_step: int = 2
    scale_up_burst_step: int = 4
    scale_up_max_load1: float = 30.0
    scale_up_max_cpu_pct: float = 65.0
    scale_up_max_slice_ram_gb: float = 155.0
    scale_up_max_zram_phys_gb: float = 35.0
    scale_up_max_disk_swap_mb: float = 16.0
    # Optional on older hosts. Configured PSI thresholds require a valid sample.
    scale_up_min_available_gb: float = Field(default=0, ge=0)
    scale_up_max_io_full_avg60: float = Field(default=0, ge=0, le=100)
    scale_up_max_memory_some_avg60: float = Field(default=0, ge=0, le=100)
    pressure_min_available_gb: float = Field(default=0, ge=0)
    pressure_io_full_avg60: float = Field(default=0, ge=0, le=100)
    pressure_memory_some_avg60: float = Field(default=0, ge=0, le=100)
    scale_up_burst_max_load1: float = 20.0
    scale_up_burst_max_slice_ram_gb: float = 120.0
    scale_up_sustain_samples: int = 3
    scale_up_cooldown_s: float = 90.0
    post_scale_up_hold_s: float = 300.0

    # Pressure scale-down thresholds (shed load down to min_workers=6)
    pressure_slice_ram_gb: float = 185.0
    pressure_zram_phys_gb: float = 55.0
    pressure_disk_swap_mb: float = 100.0
    pressure_load1: float = 44.0
    pressure_min_compiling: int = 6
    pressure_sustain_samples: int = 4
    pressure_cooldown_s: float = 180.0

    # Idle scale-down thresholds (return smoothly toward base_workers=8)
    idle_sustain_s: float = 300.0
    idle_min_free_workers: int = 2
    idle_scale_down_cooldown_s: float = 120.0

    # Safety & telemetry
    dry_run: bool = True
    jsonl_log_path: str = "/var/lib/goldbach-ci-v4/logs/autoscaler-signals.jsonl"
    summary_interval_s: float = 300.0

    @classmethod
    def load(cls, config_path: Path | None = None) -> AutoscalerConfig:
        raw: dict[str, Any] = {}
        if config_path is not None:
            raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        cfg = cls.model_validate(raw)
        if os.environ.get("CI_MASTER_URL"):
            cfg.master_url = os.environ["CI_MASTER_URL"].strip()
        if os.environ.get("CI_ADMIN_TOKEN"):
            cfg.admin_token = os.environ["CI_ADMIN_TOKEN"].strip()
        if not cfg.admin_token and cfg.admin_token_file:
            p = Path(cfg.admin_token_file)
            if p.is_file():
                try:
                    cfg.admin_token = p.read_text(encoding="utf-8").strip()
                except OSError:
                    pass
        cfg.base_workers = max(cfg.min_workers, min(cfg.base_workers, cfg.max_workers))
        return cfg


@dataclass(frozen=True)
class ManagedWorkerState:
    worker_id: str
    index: int
    status: str  # "online" | "draining" | "offline"
    drain_requested: bool
    active_job_id: str | None
    active_stage: str

    @property
    def is_idle(self) -> bool:
        return self.status == "online" and not self.drain_requested and not self.active_job_id

    @property
    def is_draining(self) -> bool:
        return self.status == "draining" or self.drain_requested

    @property
    def is_compiling(self) -> bool:
        return bool(self.active_job_id) and self.active_stage in ("compiling", "compiling_deps")

    @property
    def is_replaying(self) -> bool:
        return bool(self.active_job_id) and self.active_stage == "replaying"


@dataclass(frozen=True)
class SignalSample:
    ts: float
    iso_time: str
    host_cpus: int
    load1: float
    cpu_busy_pct: float
    mem_avail_gb: float
    slice_ram_gb: float
    slice_swap_gb: float
    zram_data_gb: float
    zram_phys_gb: float
    zram_ratio: float | None
    disk_swap_mb: float
    jobs_queued: int
    jobs_running: int
    oldest_queue_wait_s: float
    workers: list[ManagedWorkerState] = field(default_factory=list)
    provisioned_indices: list[int] = field(default_factory=list)
    maintenance_enabled: bool = False
    all_tiers: dict[str, dict[str, int]] = field(default_factory=dict)
    all_workers_telemetry: list[dict[str, Any]] = field(default_factory=list)
    io_full_avg60: float | None = None
    memory_some_avg60: float | None = None


@dataclass(frozen=True)
class ScalingDecision:
    action: ActionKind
    targets: list[str]
    reason: str
    active_count: int
    draining_count: int
    idle_count: int
    compiling_count: int
    replaying_count: int
    avg_load1: float
    avg_cpu_pct: float
    avg_slice_ram_gb: float
    avg_zram_phys_gb: float
    dry_run: bool


class AutoscalerEngine:
    """Pure, deterministic state machine with hysteresis windows and cooldowns."""

    def __init__(self, cfg: AutoscalerConfig) -> None:
        self.cfg = cfg
        self._window: deque[SignalSample] = deque(maxlen=max(1, cfg.window_samples))
        self._scale_up_streak: int = 0
        self._pressure_streak: int = 0
        self._idle_since_ts: float | None = None
        self._last_scale_up_ts: float = 0.0
        self._last_pressure_down_ts: float = 0.0
        self._last_idle_down_ts: float = 0.0

    def evaluate(self, sample: SignalSample) -> ScalingDecision:
        self._window.append(sample)
        n = len(self._window)
        avg_load1 = round(sum(s.load1 for s in self._window) / n, 2)
        avg_cpu = round(sum(s.cpu_busy_pct for s in self._window) / n, 1)
        avg_slice_ram = round(sum(s.slice_ram_gb for s in self._window) / n, 2)
        avg_zram_phys = round(sum(s.zram_phys_gb for s in self._window) / n, 2)

        online_non_draining = [w for w in sample.workers if w.status == "online" and not w.drain_requested]
        draining = [w for w in sample.workers if w.status in ("online", "draining") and w.is_draining]
        idle_draining = [w for w in draining if not w.active_job_id]
        busy_draining_count = len(draining) - len(idle_draining)
        idle_workers = [w for w in online_non_draining if w.is_idle]
        compiling_workers = [w for w in online_non_draining if w.is_compiling]
        replaying_workers = [w for w in online_non_draining if w.is_replaying]

        active_count = len(online_non_draining)
        draining_count = len(draining)
        idle_count = len(idle_workers)
        compiling_count = len(compiling_workers)
        replaying_count = len(replaying_workers)
        # Idle draining workers consume no active job slot and can be reclaimed in-place
        # via undrain during scale-up; busy draining workers still occupy a slot until done.
        occupied_slots = active_count + busy_draining_count

        def _make(action: ActionKind, targets: list[str], reason: str) -> ScalingDecision:
            return ScalingDecision(
                action=action,
                targets=targets,
                reason=reason,
                active_count=active_count,
                draining_count=draining_count,
                idle_count=idle_count,
                compiling_count=compiling_count,
                replaying_count=replaying_count,
                avg_load1=avg_load1,
                avg_cpu_pct=avg_cpu,
                avg_slice_ram_gb=avg_slice_ram,
                avg_zram_phys_gb=avg_zram_phys,
                dry_run=self.cfg.dry_run,
            )

        now = sample.ts

        # ── 0. Maintenance freeze (no scale-up or scale-down during global drain) ──
        if sample.maintenance_enabled:
            self._scale_up_streak = 0
            self._pressure_streak = 0
            self._idle_since_ts = None
            return _make("noop", [], "maintenance_mode_active")

        # ── 1. Pressure scale-down (highest priority; never drops below min_workers) ──
        pressure_reasons: list[str] = []
        if 0 < sample.mem_avail_gb < self.cfg.pressure_min_available_gb:
            pressure_reasons.append(f"available={sample.mem_avail_gb:.1f}G")
        for label, value, threshold in (
            ("io_full", sample.io_full_avg60, self.cfg.pressure_io_full_avg60),
            ("memory_some", sample.memory_some_avg60, self.cfg.pressure_memory_some_avg60),
        ):
            if threshold and value is not None and value >= threshold:
                pressure_reasons.append(f"{label}={value:.1f}%")
        if avg_slice_ram >= self.cfg.pressure_slice_ram_gb:
            pressure_reasons.append(f"slice_ram={avg_slice_ram:.1f}G>={self.cfg.pressure_slice_ram_gb:.0f}G")
        if avg_zram_phys >= self.cfg.pressure_zram_phys_gb:
            pressure_reasons.append(f"zram_phys={avg_zram_phys:.1f}G>={self.cfg.pressure_zram_phys_gb:.0f}G")
        if sample.disk_swap_mb >= self.cfg.pressure_disk_swap_mb:
            pressure_reasons.append(f"disk_swap={sample.disk_swap_mb:.0f}M>={self.cfg.pressure_disk_swap_mb:.0f}M")
        if avg_load1 >= self.cfg.pressure_load1 and compiling_count >= self.cfg.pressure_min_compiling:
            pressure_reasons.append(
                f"load1={avg_load1:.1f}>={self.cfg.pressure_load1:.0f}&compiling={compiling_count}"
            )

        if pressure_reasons:
            self._pressure_streak += 1
            self._scale_up_streak = 0
            self._idle_since_ts = None
            if (
                self._pressure_streak >= self.cfg.pressure_sustain_samples
                and active_count > self.cfg.min_workers
                and (now - self._last_pressure_down_ts) >= self.cfg.pressure_cooldown_s
            ):
                victim = self._pick_scale_down_victim(online_non_draining, idle_only=False)
                if victim is not None:
                    self._last_pressure_down_ts = now
                    self._pressure_streak = 0
                    return _make(
                        "pressure_scale_down",
                        [victim.worker_id],
                        "host pressure (" + ", ".join(pressure_reasons) + ")",
                    )
            return _make(
                "noop",
                [],
                f"pressure observed ({', '.join(pressure_reasons)}; streak={self._pressure_streak}/{self.cfg.pressure_sustain_samples}, active={active_count})",
            )
        else:
            self._pressure_streak = 0

        # ── 2. Scale-up (queue demand AND verified host headroom) ──
        queue_demand = (
            sample.jobs_queued >= self.cfg.scale_up_queue_min
            or (sample.jobs_queued > 0 and sample.oldest_queue_wait_s >= self.cfg.scale_up_oldest_wait_s)
        )
        headroom_blockers: list[str] = []
        if sample.mem_avail_gb < self.cfg.scale_up_min_available_gb:
            headroom_blockers.append(f"available={sample.mem_avail_gb:.1f}G")
        for label, value, threshold in (
            ("io_full", sample.io_full_avg60, self.cfg.scale_up_max_io_full_avg60),
            ("memory_some", sample.memory_some_avg60, self.cfg.scale_up_max_memory_some_avg60),
        ):
            if threshold and (value is None or value >= threshold):
                headroom_blockers.append(f"{label}={value}")
        if avg_load1 >= self.cfg.scale_up_max_load1:
            headroom_blockers.append(f"load1={avg_load1:.1f}>={self.cfg.scale_up_max_load1:.0f}")
        if avg_cpu >= self.cfg.scale_up_max_cpu_pct:
            headroom_blockers.append(f"cpu={avg_cpu:.1f}%>={self.cfg.scale_up_max_cpu_pct:.0f}%")
        if max(sample.slice_ram_gb, avg_slice_ram) >= self.cfg.scale_up_max_slice_ram_gb:
            headroom_blockers.append(f"slice_ram={avg_slice_ram:.1f}G>={self.cfg.scale_up_max_slice_ram_gb:.0f}G")
        if max(sample.zram_phys_gb, avg_zram_phys) >= self.cfg.scale_up_max_zram_phys_gb:
            headroom_blockers.append(f"zram_phys={avg_zram_phys:.1f}G>={self.cfg.scale_up_max_zram_phys_gb:.0f}G")
        if sample.disk_swap_mb > self.cfg.scale_up_max_disk_swap_mb:
            headroom_blockers.append(f"disk_swap={sample.disk_swap_mb:.0f}M>{self.cfg.scale_up_max_disk_swap_mb:.0f}M")

        if queue_demand and not headroom_blockers and occupied_slots < self.cfg.max_workers:
            self._scale_up_streak += 1
            self._idle_since_ts = None
            in_up_cd = (now - self._last_scale_up_ts) < self.cfg.scale_up_cooldown_s
            in_press_cd = (now - self._last_pressure_down_ts) < self.cfg.pressure_cooldown_s
            if self._scale_up_streak >= self.cfg.scale_up_sustain_samples and not in_up_cd and not in_press_cd:
                is_burst = (
                    sample.jobs_queued >= self.cfg.scale_up_burst_queue
                    and avg_load1 < self.cfg.scale_up_burst_max_load1
                    and avg_slice_ram < self.cfg.scale_up_burst_max_slice_ram_gb
                )
                want = self.cfg.scale_up_burst_step if is_burst else self.cfg.scale_up_step
                room = max(0, self.cfg.max_workers - occupied_slots)
                step = min(want, room)
                targets = self._pick_scale_up_targets(sample, step)
                if targets:
                    self._last_scale_up_ts = now
                    self._scale_up_streak = 0
                    mode = "burst" if is_burst else "normal"
                    return _make(
                        "scale_up",
                        targets,
                        f"{mode} queue demand (queued={sample.jobs_queued}, wait={sample.oldest_queue_wait_s:.0f}s, "
                        f"load1={avg_load1:.1f}, slice_ram={avg_slice_ram:.1f}G, replaying={replaying_count})",
                    )
            cd_note = "up_cooldown" if in_up_cd else ("pressure_cooldown" if in_press_cd else f"streak={self._scale_up_streak}/{self.cfg.scale_up_sustain_samples}")
            return _make("noop", [], f"scale_up pending ({cd_note}; queued={sample.jobs_queued})")
        else:
            self._scale_up_streak = 0

        if queue_demand and headroom_blockers:
            self._idle_since_ts = None
            return _make("noop", [], f"queue={sample.jobs_queued} blocked by headroom ({', '.join(headroom_blockers)})")

        # ── 3. Idle scale-down (smoothly return above-base workers back to base_workers=8) ──
        if (
            active_count > self.cfg.base_workers
            and sample.jobs_queued == 0
            and idle_count >= self.cfg.idle_min_free_workers
        ):
            if self._idle_since_ts is None:
                self._idle_since_ts = now
            idle_elapsed = now - self._idle_since_ts
            in_hold = (now - self._last_scale_up_ts) < self.cfg.post_scale_up_hold_s
            in_down_cd = (now - self._last_idle_down_ts) < self.cfg.idle_scale_down_cooldown_s
            if idle_elapsed >= self.cfg.idle_sustain_s and not in_hold and not in_down_cd:
                victim = self._pick_scale_down_victim(online_non_draining, idle_only=True)
                if victim is not None:
                    self._last_idle_down_ts = now
                    return _make(
                        "idle_scale_down",
                        [victim.worker_id],
                        f"idle above base ({active_count}>{self.cfg.base_workers}, idle_for={idle_elapsed:.0f}s, idle_free={idle_count})",
                    )
            return _make(
                "noop",
                [],
                f"idle above base ({active_count}>{self.cfg.base_workers}, idle_for={idle_elapsed:.0f}s/{self.cfg.idle_sustain_s:.0f}s)",
            )
        else:
            self._idle_since_ts = None

        return _make(
            "noop",
            [],
            f"steady (active={active_count}, draining={draining_count}, queued={sample.jobs_queued}, load1={avg_load1:.1f}, slice_ram={avg_slice_ram:.1f}G)",
        )

    def _pick_scale_up_targets(self, sample: SignalSample, count: int) -> list[str]:
        if count <= 0:
            return []
        # 1. Reclaim already-online idle draining slots first (e.g. stale persisted drain_requested=1
        #    after a host reboot or recently drained idle slots) before starting higher-index units.
        idle_draining_indices = sorted(
            w.index
            for w in sample.workers
            if 1 <= w.index <= self.cfg.max_workers
            and w.status in ("online", "draining")
            and w.is_draining
            and not w.active_job_id
        )
        picked: list[int] = list(idle_draining_indices[:count])
        if len(picked) < count:
            present = {w.index for w in sample.workers if w.status in ("online", "draining")}
            offline_candidates = sorted(
                idx
                for idx in sample.provisioned_indices
                if 1 <= idx <= self.cfg.max_workers and idx not in present
            )
            picked.extend(offline_candidates[: count - len(picked)])
        return [f"{self.cfg.worker_prefix}{idx}" for idx in picked]

    def _pick_scale_down_victim(
        self,
        online_non_draining: list[ManagedWorkerState],
        *,
        idle_only: bool,
    ) -> ManagedWorkerState | None:
        # Never touch the protected base floor grh-1..min_workers
        eligible = [w for w in online_non_draining if w.index > self.cfg.min_workers]
        if not eligible:
            return None
        idle_eligible = [w for w in eligible if w.is_idle]
        if idle_eligible:
            return max(idle_eligible, key=lambda w: w.index)
        if idle_only:
            return None
        # Under severe host pressure, drain the highest-numbered active worker gracefully (never kill job)
        return max(eligible, key=lambda w: w.index)


# ── Host kernel metrics readers (0ms local /proc and /sys) ────────────


class _CpuDeltaSampler:
    def __init__(self) -> None:
        self._prev: tuple[int, int] | None = None

    def sample_pct(self) -> float:
        try:
            first = Path("/proc/stat").read_text(encoding="ascii").splitlines()[0]
            parts = [int(x) for x in first.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
        except Exception:
            return 0.0
        prev = self._prev
        self._prev = (total, idle)
        if prev is None:
            return 0.0
        dt = total - prev[0]
        di = idle - prev[1]
        if dt <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (dt - di) * 100.0 / dt)), 1)


def _read_load1() -> float:
    try:
        return round(float(Path("/proc/loadavg").read_text(encoding="ascii").split()[0]), 2)
    except Exception:
        return 0.0


def _psi_avg60(path: Path, row: str) -> float | None:
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            if line.startswith(row + " "):
                fields = dict(item.split("=", 1) for item in line.split()[1:])
                value = float(fields["avg60"])
                return value if 0 <= value <= 100 else None
    except (OSError, ValueError, KeyError):
        pass
    return None


def _read_mem_avail_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                kb = int(line.split()[1])
                return round(kb / (1024 * 1024), 2)
    except Exception:
        pass
    return 0.0


def _read_cgroup_working_set_bytes(sdir: Path) -> int:
    """Return cgroup v2 Working Set memory: max(0, memory.current - inactive_file).

    Large sequential `.olean` / `.leck.tar.gz` reads & writes can inflate `memory.current`
    with 60-80+ GiB of immediately reclaimable cold page cache (`inactive_file`) while host
    available RAM is still plentiful. Subtracting `inactive_file` matches Kubernetes/cAdvisor
    Working Set semantics and avoids false memory-pressure scale-downs.
    """
    raw = (sdir / "memory.current").read_text(encoding="ascii").strip()
    if not raw.isdigit():
        return 0
    current = int(raw)
    inactive_file = 0
    try:
        for line in (sdir / "memory.stat").read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "inactive_file" and parts[1].isdigit():
                inactive_file = int(parts[1])
                break
    except OSError:
        pass
    return max(0, current - inactive_file)


def _read_slice_mem_gb(slice_name: str) -> tuple[float, float]:
    if not slice_name:
        return 0.0, 0.0
    sdir = _slice_cgroup_dir(slice_name)
    if sdir is None or not sdir.is_dir():
        return 0.0, 0.0
    ram_gb = 0.0
    swap_gb = 0.0
    try:
        ws_bytes = _read_cgroup_working_set_bytes(sdir)
        ram_gb = round(ws_bytes / (1024**3), 2)
    except OSError:
        pass
    try:
        raw = (sdir / "memory.swap.current").read_text(encoding="ascii").strip()
        if raw.isdigit():
            swap_gb = round(int(raw) / (1024**3), 2)
    except OSError:
        pass
    return ram_gb, swap_gb


def _read_zram_gb() -> tuple[float, float, float | None]:
    orig_total = 0
    phys_total = 0
    sys_block = Path("/sys/block")
    if sys_block.is_dir():
        for zdir in sorted(sys_block.glob("zram*")):
            mm = zdir / "mm_stat"
            if not mm.is_file():
                continue
            try:
                parts = mm.read_text(encoding="ascii").split()
                if len(parts) >= 3:
                    orig_total += int(parts[0])
                    phys_total += int(parts[2])
            except Exception:
                continue
    data_gb = round(orig_total / (1024**3), 2)
    phys_gb = round(phys_total / (1024**3), 2)
    ratio = round(orig_total / phys_total, 2) if phys_total > 0 and orig_total > 0 else None
    return data_gb, phys_gb, ratio


def _read_disk_swap_mb() -> float:
    used_kb = 0
    try:
        lines = Path("/proc/swaps").read_text(encoding="ascii").splitlines()[1:]
        for line in lines:
            parts = line.split()
            if len(parts) >= 4 and not parts[0].startswith("/dev/zram"):
                used_kb += int(parts[3])
    except Exception:
        return 0.0
    return round(used_kb / 1024.0, 1)


def _discover_provisioned_indices(env_dir: Path, prefix: str) -> list[int]:
    if not env_dir.is_dir():
        return []
    pat = re.compile(rf"^{re.escape(prefix)}(\d+)\.env$")
    out: list[int] = []
    for p in env_dir.iterdir():
        m = pat.match(p.name)
        if m:
            out.append(int(m.group(1)))
    return sorted(out)


def _parse_worker_index(worker_id: str, prefix: str) -> int | None:
    if not worker_id.startswith(prefix):
        return None
    tail = worker_id[len(prefix) :]
    return int(tail) if tail.isdigit() else None


# ── Watchdog daemon runner ────────────────────────────────────────────


class AutoscalerWatchdog:
    def __init__(self, cfg: AutoscalerConfig, *, http_client: httpx2.AsyncClient | None = None) -> None:
        self.cfg = cfg
        self.engine = AutoscalerEngine(cfg)
        self._cpu = _CpuDeltaSampler()
        self._stop = asyncio.Event()
        self._external_client = http_client is not None
        self._client = http_client or httpx2.AsyncClient(
            base_url=cfg.master_url.rstrip("/"),
            timeout=httpx2.Timeout(10.0),
        )
        self._last_summary_ts: float = 0.0

    def request_stop(self) -> None:
        self._stop.set()

    def _admin_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.admin_token}"} if self.cfg.admin_token else {}

    async def collect_sample(self) -> SignalSample:
        now = time.time()
        iso = datetime.fromtimestamp(now, tz=UTC).isoformat()

        ov_resp = await self._client.get("/api/admin/v1/overview", headers=self._admin_headers())
        ov_resp.raise_for_status()
        ov = ov_resp.json()
        maint_info = ov.get("maintenance") or {}
        maintenance_enabled = bool(maint_info.get("enabled")) if isinstance(maint_info, dict) else False

        jobs_queued = 0
        jobs_running = 0
        all_tiers: dict[str, dict[str, int]] = {}
        for t in ov.get("tiers", []):
            t_name = str(t.get("tier") or "")
            tq = int(t.get("jobs_queued") or 0)
            tr = int(t.get("jobs_running") or 0)
            if t_name:
                all_tiers[t_name] = {
                    "queued": tq,
                    "running": tr,
                    "online": int(t.get("workers_online") or 0),
                    "busy": int(t.get("workers_busy") or 0),
                }
            if t_name == self.cfg.tier:
                jobs_queued = tq
                jobs_running = tr

        oldest_wait = 0.0
        if jobs_queued > 0:
            q_resp = await self._client.get(
                "/api/admin/v1/jobs",
                params={"status": "queued", "tier": self.cfg.tier, "sort": "created_asc", "limit": 1},
                headers=self._admin_headers(),
            )
            if q_resp.status_code == 200:
                items = q_resp.json().get("items") or []
                if items and items[0].get("created_at"):
                    try:
                        dt = datetime.fromisoformat(str(items[0]["created_at"]).replace("Z", "+00:00"))
                        oldest_wait = round(max(0.0, now - dt.timestamp()), 1)
                    except ValueError:
                        oldest_wait = 0.0

        w_resp = await self._client.get("/api/admin/v1/workers", headers=self._admin_headers())
        w_resp.raise_for_status()
        workers: list[ManagedWorkerState] = []
        all_workers_telemetry: list[dict[str, Any]] = []
        for w in w_resp.json():
            wid = str(w.get("worker_id") or "")
            w_tier = str(w.get("tier") or "")
            if wid:
                all_workers_telemetry.append(
                    {
                        "id": wid,
                        "tier": w_tier,
                        "status": str(w.get("status") or "offline"),
                        "drain": bool(w.get("drain_requested")),
                        "cpu": round(float(w.get("worker_cpu_cores") or 0.0), 2),
                        "ram_mb": round(float(w.get("worker_ram_mb") or 0.0), 1),
                        "swap_mb": round(float(w.get("worker_swap_mb") or 0.0), 1),
                        "mem_mb": round(float(w.get("worker_mem_mb") or 0.0), 1),
                        "peak_mb": round(float(w.get("worker_peak_mem_mb") or 0.0), 1),
                        "sandboxes": int(w.get("active_sandboxes") or 0),
                        "job": w.get("active_job_id") or None,
                        "task": w.get("active_job_task_id") or None,
                        "stage": str(w.get("active_stage") or ""),
                        "progress": str(w.get("active_progress") or ""),
                    }
                )
            if w_tier != self.cfg.tier:
                continue
            idx = _parse_worker_index(wid, self.cfg.worker_prefix)
            if idx is None:
                continue
            workers.append(
                ManagedWorkerState(
                    worker_id=wid,
                    index=idx,
                    status=str(w.get("status") or "offline"),
                    drain_requested=bool(w.get("drain_requested")),
                    active_job_id=w.get("active_job_id"),
                    active_stage=str(w.get("active_stage") or ""),
                )
            )
        workers.sort(key=lambda w: w.index)
        all_workers_telemetry.sort(key=lambda item: (item["tier"], item["id"]))

        slice_ram_gb, slice_swap_gb = _read_slice_mem_gb(self.cfg.sandbox_slice)
        zram_data_gb, zram_phys_gb, zram_ratio = _read_zram_gb()
        provisioned = _discover_provisioned_indices(Path(self.cfg.workers_env_dir), self.cfg.worker_prefix)

        return SignalSample(
            ts=now,
            iso_time=iso,
            host_cpus=os.cpu_count() or 1,
            load1=_read_load1(),
            cpu_busy_pct=self._cpu.sample_pct(),
            mem_avail_gb=_read_mem_avail_gb(),
            io_full_avg60=_psi_avg60(Path("/proc/pressure/io"), "full"),
            memory_some_avg60=_psi_avg60(Path("/proc/pressure/memory"), "some"),
            slice_ram_gb=slice_ram_gb,
            slice_swap_gb=slice_swap_gb,
            zram_data_gb=zram_data_gb,
            zram_phys_gb=zram_phys_gb,
            zram_ratio=zram_ratio,
            disk_swap_mb=_read_disk_swap_mb(),
            jobs_queued=jobs_queued,
            jobs_running=jobs_running,
            oldest_queue_wait_s=oldest_wait,
            workers=workers,
            provisioned_indices=provisioned,
            maintenance_enabled=maintenance_enabled,
            all_tiers=all_tiers,
            all_workers_telemetry=all_workers_telemetry,
        )

    async def apply_decision(self, decision: ScalingDecision, sample: SignalSample) -> list[str]:
        executed: list[str] = []
        if decision.dry_run:
            return executed

        if decision.action == "scale_up":
            idle_draining_ids = {
                w.worker_id
                for w in sample.workers
                if w.status in ("online", "draining") and w.is_draining and not w.active_job_id
            }
            for wid in decision.targets:
                # Clear stale drain flag if worker row still exists in Master DB
                await self._client.post(
                    f"/api/admin/v1/workers/{wid}/drain",
                    json={"drain": False},
                    headers=self._admin_headers(),
                )
                unit = self.cfg.service_template.format(worker_id=wid)
                subprocess.run(["systemctl", "start", unit], check=False, capture_output=True)
                tag = "undrain+start" if wid in idle_draining_ids else "start"
                executed.append(f"{tag}:{unit}")

        elif decision.action in ("pressure_scale_down", "idle_scale_down"):
            for wid in decision.targets:
                await self._client.post(
                    f"/api/admin/v1/workers/{wid}/drain",
                    json={"drain": True},
                    headers=self._admin_headers(),
                )
                unit = self.cfg.service_template.format(worker_id=wid)
                subprocess.run(["systemctl", "stop", "--no-block", unit], check=False, capture_output=True)
                executed.append(f"drain+stop:{unit}")

        # Opportunistically clean up offline managed workers above base_workers whose unit is inactive
        for w in sample.workers:
            if w.status == "offline" and w.index > self.cfg.min_workers:
                unit = self.cfg.service_template.format(worker_id=w.worker_id)
                st = subprocess.run(["systemctl", "is-active", unit], check=False, capture_output=True, text=True)
                if st.stdout.strip() in ("inactive", "failed", "dead", ""):
                    r = await self._client.delete(
                        f"/api/admin/v1/workers/{w.worker_id}",
                        headers=self._admin_headers(),
                    )
                    if r.status_code == 200:
                        executed.append(f"delete_offline:{w.worker_id}")
        return executed

    def _append_jsonl(self, sample: SignalSample, decision: ScalingDecision, executed: list[str]) -> None:
        if not self.cfg.jsonl_log_path:
            return
        rec = {
            "ts": round(sample.ts, 1),
            "time": sample.iso_time,
            "dry_run": decision.dry_run,
            "action": decision.action,
            "targets": decision.targets,
            "executed": executed,
            "reason": decision.reason,
            "queued": sample.jobs_queued,
            "running": sample.jobs_running,
            "oldest_wait_s": sample.oldest_queue_wait_s,
            "active_workers": decision.active_count,
            "draining_workers": decision.draining_count,
            "idle_workers": decision.idle_count,
            "compiling_workers": decision.compiling_count,
            "replaying_workers": decision.replaying_count,
            "load1": sample.load1,
            "avg_load1": decision.avg_load1,
            "cpu_pct": sample.cpu_busy_pct,
            "avg_cpu_pct": decision.avg_cpu_pct,
            "mem_avail_gb": sample.mem_avail_gb,
            "io_full_avg60": sample.io_full_avg60,
            "memory_some_avg60": sample.memory_some_avg60,
            "slice_ram_gb": sample.slice_ram_gb,
            "avg_slice_ram_gb": decision.avg_slice_ram_gb,
            "slice_swap_gb": sample.slice_swap_gb,
            "zram_data_gb": sample.zram_data_gb,
            "zram_phys_gb": sample.zram_phys_gb,
            "avg_zram_phys_gb": decision.avg_zram_phys_gb,
            "zram_ratio": sample.zram_ratio,
            "disk_swap_mb": sample.disk_swap_mb,
            "maintenance": sample.maintenance_enabled,
            "tiers": sample.all_tiers,
            "workers": sample.all_workers_telemetry,
        }
        try:
            p = Path(self.cfg.jsonl_log_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            LOG.warning("Failed to append autoscaler JSONL record: %s", exc)

    async def tick_once(self) -> ScalingDecision:
        sample = await self.collect_sample()
        decision = self.engine.evaluate(sample)
        executed = await self.apply_decision(decision, sample)
        self._append_jsonl(sample, decision, executed)

        mode_tag = "DRY-RUN" if decision.dry_run else "APPLY"
        if decision.action != "noop":
            LOG.info(
                "[%s] ACTION=%s targets=%s reason=%s | q=%d wait=%.0fs active=%d(idle=%d,cmp=%d,rep=%d) "
                "load1=%.1f cpu=%.1f%% slice_ram=%.1fG zram_phys=%.1fG",
                mode_tag,
                decision.action,
                decision.targets,
                decision.reason,
                sample.jobs_queued,
                sample.oldest_queue_wait_s,
                decision.active_count,
                decision.idle_count,
                decision.compiling_count,
                decision.replaying_count,
                decision.avg_load1,
                decision.avg_cpu_pct,
                decision.avg_slice_ram_gb,
                decision.avg_zram_phys_gb,
            )
        elif (sample.ts - self._last_summary_ts) >= self.cfg.summary_interval_s:
            self._last_summary_ts = sample.ts
            LOG.info(
                "[%s] HEARTBEAT %s | q=%d active=%d(idle=%d,cmp=%d,rep=%d) load1=%.1f cpu=%.1f%% "
                "slice_ram=%.1fG zram=%.1fG->%.1fG disk_swap=%.0fM",
                mode_tag,
                decision.reason,
                sample.jobs_queued,
                decision.active_count,
                decision.idle_count,
                decision.compiling_count,
                decision.replaying_count,
                decision.avg_load1,
                decision.avg_cpu_pct,
                decision.avg_slice_ram_gb,
                sample.zram_data_gb,
                sample.zram_phys_gb,
                sample.disk_swap_mb,
            )
        return decision

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):
                pass

        # Prime initial CPU counter so the first tick has a valid delta
        self._cpu.sample_pct()
        LOG.info(
            "Starting Goldbach CI Autoscaler Watchdog (mode=%s, tier=%s, min=%d, base=%d, max=%d, poll=%.0fs, log=%s)",
            "DRY-RUN" if self.cfg.dry_run else "APPLY",
            self.cfg.tier,
            self.cfg.min_workers,
            self.cfg.base_workers,
            self.cfg.max_workers,
            self.cfg.poll_interval_s,
            self.cfg.jsonl_log_path,
        )
        try:
            while not self._stop.is_set():
                try:
                    await self.tick_once()
                except Exception as exc:
                    LOG.warning("Autoscaler tick failed (will retry): %s", exc)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.poll_interval_s)
                except TimeoutError:
                    pass
        finally:
            if not self._external_client:
                await self._client.aclose()


def summarize_signal_log(log_path: Path, *, max_events: int = 30) -> str:
    """Summarize a recorded autoscaler JSONL signal log for dry-run review."""
    if not log_path.is_file():
        return f"Signal log not found: {log_path}"
    total = 0
    action_counts: dict[str, int] = {"scale_up": 0, "pressure_scale_down": 0, "idle_scale_down": 0}
    max_q = 0
    max_load = 0.0
    max_cpu = 0.0
    max_slice_ram = 0.0
    max_zram_phys = 0.0
    first_t = ""
    last_t = ""
    events: list[dict[str, Any]] = []

    with open(log_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            t = str(rec.get("time") or "")
            if not first_t:
                first_t = t
            last_t = t
            max_q = max(max_q, int(rec.get("queued") or 0))
            max_load = max(max_load, float(rec.get("load1") or 0.0))
            max_cpu = max(max_cpu, float(rec.get("cpu_pct") or 0.0))
            max_slice_ram = max(max_slice_ram, float(rec.get("slice_ram_gb") or 0.0))
            max_zram_phys = max(max_zram_phys, float(rec.get("zram_phys_gb") or 0.0))
            act = str(rec.get("action") or "noop")
            if act in action_counts:
                action_counts[act] += 1
                events.append(rec)

    lines = [
        f"Autoscaler Signal Summary ({log_path}):",
        f"  Samples : {total} ({first_t or '-'} -> {last_t or '-'})",
        f"  Peaks   : queued={max_q}, load1={max_load:.1f}, cpu={max_cpu:.1f}%, "
        f"slice_ram={max_slice_ram:.1f} GiB, zram_phys={max_zram_phys:.1f} GiB",
        f"  Signals : scale_up={action_counts['scale_up']}, "
        f"pressure_scale_down={action_counts['pressure_scale_down']}, "
        f"idle_scale_down={action_counts['idle_scale_down']}",
    ]
    if events:
        lines.append(f"  Recent non-noop events (last {min(len(events), max_events)}):")
        for ev in events[-max_events:]:
            lines.append(
                f"    - {ev.get('time')} [{ev.get('action')}] targets={ev.get('targets')} "
                f"({ev.get('reason')})"
            )
    return "\n".join(lines)


__all__ = [
    "ActionKind",
    "AutoscalerConfig",
    "AutoscalerEngine",
    "AutoscalerWatchdog",
    "ManagedWorkerState",
    "ScalingDecision",
    "SignalSample",
    "asdict",
    "summarize_signal_log",
]
