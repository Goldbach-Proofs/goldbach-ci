"""Host-wide cross-worker memory budget admission coordinator.

Uses an advisory ``fcntl.flock`` lockfile and atomic JSON state file so independent
worker processes sharing a parent cgroup v2 slice (across tiers, compile, formal
replay, and shadow checks) coordinate launches without double-counting shared
``.olean`` page cache or child cgroups.

Default mode is ``"off"``. ``"record"`` logs and returns what would be gated without
blocking launches. ``"enforce"`` delays or denies over-budget launches while preserving
a deadlock-free single-formal-lease floor, starvation protection for long waiters, and
a bounded conservative fallback if the lock/state file cannot be accessed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX dev hosts
    fcntl = None  # type: ignore[assignment]

LOG = logging.getLogger(__name__)

BudgetMode = Literal["off", "record", "enforce"]
BudgetStage = Literal["dep_compile", "compile", "replay", "shadow"]

PRIORITY_SHADOW = 0
PRIORITY_NORMAL = 1
PRIORITY_HIGH = 2

_MIB = 1024.0 * 1024.0


@dataclass(frozen=True)
class HostPressureSample:
    """Point-in-time parent-slice / host memory pressure snapshot (MiB and PSI)."""

    parent_current_mb: float | None = None
    parent_anon_mb: float | None = None
    parent_inactive_file_mb: float | None = None
    parent_swap_mb: float | None = None
    parent_memory_max_mb: float | None = None
    host_available_mb: float | None = None
    psi_some_avg10: float | None = None
    psi_some_avg60: float | None = None
    psi_full_avg60: float | None = None

    def parent_working_set_mb(self) -> float | None:
        if self.parent_current_mb is not None and self.parent_inactive_file_mb is not None:
            return max(0.0, self.parent_current_mb - self.parent_inactive_file_mb)
        if self.parent_anon_mb is not None:
            return max(0.0, self.parent_anon_mb)
        if self.parent_current_mb is not None:
            return max(0.0, self.parent_current_mb)
        return None


@dataclass
class BudgetLease:
    """Active host-memory reservation held by one worker subprocess slot."""

    lease_id: str
    worker_id: str
    tier: str
    job_id: str
    stage: str
    unit_name: str
    priority: int
    pid: int
    pid_starttime_ticks: int | None
    estimated_mb: float
    current_mb: float
    frozen: bool
    created_ts: float
    updated_ts: float
    expires_ts: float

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BudgetLease | None:
        try:
            return cls(
                lease_id=str(data["lease_id"]),
                worker_id=str(data.get("worker_id", "")),
                tier=str(data.get("tier", "")),
                job_id=str(data.get("job_id", "")),
                stage=str(data.get("stage", "compile")),
                unit_name=str(data.get("unit_name", "")),
                priority=int(data.get("priority", PRIORITY_NORMAL)),
                pid=int(data["pid"]),
                pid_starttime_ticks=(
                    int(data["pid_starttime_ticks"]) if data.get("pid_starttime_ticks") is not None else None
                ),
                estimated_mb=max(0.0, float(data.get("estimated_mb", 0.0))),
                current_mb=max(0.0, float(data.get("current_mb", 0.0))),
                frozen=bool(data.get("frozen", False)),
                created_ts=float(data.get("created_ts", 0.0)),
                updated_ts=float(data.get("updated_ts", 0.0)),
                expires_ts=float(data.get("expires_ts", 0.0)),
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class BudgetDecision:
    """Result of evaluating a host-memory admission request."""

    admitted: bool
    would_admit: bool
    reason: str
    mode: BudgetMode
    degraded: bool = False
    projected_mb: float = 0.0
    effective_limit_mb: float = 0.0
    parent_used_mb: float = 0.0
    in_flight_growth_mb: float = 0.0
    active_formal_leases: int = 0
    active_shadow_leases: int = 0
    reaped_orphans: int = 0


def read_pid_starttime_ticks(pid: int) -> int | None:
    """Read Linux ``/proc/<pid>/stat`` field 22 (starttime in clock ticks) to detect PID reuse."""
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2 :].split()
    # After `(comm)`, index 0 is field 3 (state), so field 22 is index 19.
    if len(fields) <= 19:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def is_pid_alive(pid: int, expected_starttime_ticks: int | None) -> bool:
    """Return True if ``pid`` is alive (and matches ``expected_starttime_ticks`` when available)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists under another UID.
        pass
    except OSError:
        return False
    if expected_starttime_ticks is not None:
        cur = read_pid_starttime_ticks(pid)
        if cur is not None and cur != expected_starttime_ticks:
            return False
    return True


def _read_cgroup_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="ascii").strip()
        if not raw or raw == "max":
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def _read_cgroup_psi(path: Path) -> tuple[float | None, float | None, float | None]:
    try:
        text = path.read_text(encoding="ascii")
    except OSError:
        return (None, None, None)
    some10 = some60 = full60 = None
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        kind = parts[0]
        kv: dict[str, float] = {}
        for tok in parts[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                try:
                    kv[k] = float(v)
                except ValueError:
                    pass
        if kind == "some":
            some10 = kv.get("avg10")
            some60 = kv.get("avg60")
        elif kind == "full":
            full60 = kv.get("avg60")
    return (some10, some60, full60)


def _read_proc_memavailable_mb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) / 1024.0
    except (OSError, ValueError):
        return None
    return None


def sample_host_pressure(slice_cgroup_dir: Path | None = None) -> HostPressureSample:
    """Read Linux cgroup v2 parent-slice telemetry and host ``MemAvailable``."""
    cur_mb = anon_mb = inact_mb = swap_mb = max_mb = None
    s10 = s60 = f60 = None
    if slice_cgroup_dir is not None and slice_cgroup_dir.is_dir():
        cur_b = _read_cgroup_int(slice_cgroup_dir / "memory.current")
        swap_b = _read_cgroup_int(slice_cgroup_dir / "memory.swap.current")
        max_b = _read_cgroup_int(slice_cgroup_dir / "memory.max")
        cur_mb = cur_b / _MIB if cur_b is not None else None
        swap_mb = swap_b / _MIB if swap_b is not None else None
        max_mb = max_b / _MIB if max_b is not None else None
        try:
            for line in (slice_cgroup_dir / "memory.stat").read_text(encoding="ascii").splitlines():
                parts = line.split()
                if len(parts) == 2:
                    if parts[0] == "anon":
                        anon_mb = int(parts[1]) / _MIB
                    elif parts[0] == "inactive_file":
                        inact_mb = int(parts[1]) / _MIB
        except (OSError, ValueError):
            pass
        s10, s60, f60 = _read_cgroup_psi(slice_cgroup_dir / "memory.pressure")
    return HostPressureSample(
        parent_current_mb=cur_mb,
        parent_anon_mb=anon_mb,
        parent_inactive_file_mb=inact_mb,
        parent_swap_mb=swap_mb,
        parent_memory_max_mb=max_mb,
        host_available_mb=_read_proc_memavailable_mb(),
        psi_some_avg10=s10,
        psi_some_avg60=s60,
        psi_full_avg60=f60,
    )


def resolve_slice_cgroup_dir(sandbox_slice: str) -> Path | None:
    """Resolve a systemd slice name (e.g. ``goldbach-ci-workers.slice``) under ``/sys/fs/cgroup``."""
    name = (sandbox_slice or "").strip()
    if not name or "/" in name or ".." in name or not name.endswith(".slice"):
        return None
    parts: list[str] = []
    acc: list[str] = []
    for seg in name.removesuffix(".slice").split("-"):
        if not seg:
            continue
        acc.append(seg)
        parts.append("-".join(acc) + ".slice")
    if not parts:
        return None
    cand = Path("/sys/fs/cgroup").joinpath(*parts)
    if cand.is_dir():
        return cand
    direct = Path("/sys/fs/cgroup") / name
    return direct if direct.is_dir() else None


class HostMemoryBudget:
    """Atomic cross-process admission controller backed by ``flock`` + JSON state."""

    def __init__(
        self,
        *,
        mode: BudgetMode = "off",
        state_path: str | Path = "/run/lock/goldbach-ci-host-budget.json",
        budget_mb: float = 0.0,
        headroom_mb: float = 4096.0,
        min_host_available_mb: float = 4096.0,
        shadow_max_ratio: float = 0.65,
        shadow_max_psi_some_avg60: float = 5.0,
        max_psi_some_avg60: float = 25.0,
        max_psi_full_avg60: float = 10.0,
        lease_ttl_s: float = 300.0,
        starvation_guard_s: float = 120.0,
        lock_timeout_s: float = 2.0,
        slice_cgroup_dir: Path | None = None,
        pressure_sampler: Callable[[], HostPressureSample] | None = None,
        clock: Callable[[], float] | None = None,
        pid_alive_fn: Callable[[int, int | None], bool] | None = None,
        worker_id: str = "",
        tier: str = "",
    ) -> None:
        self.mode: BudgetMode = mode
        self.state_path = Path(state_path)
        self.lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        self.budget_mb = max(0.0, float(budget_mb))
        self.headroom_mb = max(0.0, float(headroom_mb))
        self.min_host_available_mb = max(0.0, float(min_host_available_mb))
        self.shadow_max_ratio = min(1.0, max(0.1, float(shadow_max_ratio)))
        self.shadow_max_psi_some_avg60 = max(0.0, float(shadow_max_psi_some_avg60))
        self.max_psi_some_avg60 = max(0.1, float(max_psi_some_avg60))
        self.max_psi_full_avg60 = max(0.1, float(max_psi_full_avg60))
        self.lease_ttl_s = max(5.0, float(lease_ttl_s))
        self.starvation_guard_s = max(1.0, float(starvation_guard_s))
        self.lock_timeout_s = max(0.05, float(lock_timeout_s))
        self.slice_cgroup_dir = slice_cgroup_dir
        self._pressure_sampler = pressure_sampler or (lambda: sample_host_pressure(self.slice_cgroup_dir))
        self._clock = clock or time.time
        self._pid_alive = pid_alive_fn or is_pid_alive
        self.worker_id = worker_id or f"pid-{os.getpid()}"
        self.tier = tier
        self._local_lock = threading.Lock()
        self._degraded_local_leases: set[str] = set()

    @contextmanager
    def _locked_state(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd: int | None = None
        with self._local_lock:
            if fcntl is not None:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o644)
                deadline = time.monotonic() + self.lock_timeout_s
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            os.close(fd)
                            fd = None
                            raise TimeoutError(f"timed out acquiring host budget lock {self.lock_path}") from None
                        time.sleep(0.01)
            try:
                state = self._read_state_unlocked()
                yield state
                self._write_state_unlocked(state)
            finally:
                if fd is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)

    def _read_state_unlocked(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"version": 1, "leases": {}, "waiters": {}}
        raw = self.state_path.read_text(encoding="utf-8")
        if not raw.strip():
            return {"version": 1, "leases": {}, "waiters": {}}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"version": 1, "leases": {}, "waiters": {}}
        data.setdefault("version", 1)
        if not isinstance(data.get("leases"), dict):
            data["leases"] = {}
        if not isinstance(data.get("waiters"), dict):
            data["waiters"] = {}
        return data

    def _write_state_unlocked(self, state: dict[str, Any]) -> None:
        payload = json.dumps(state, separators=(",", ":"), sort_keys=True)
        fd, tmp = tempfile.mkstemp(prefix=".budget-", suffix=".tmp", dir=str(self.state_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _reap_unlocked(self, state: dict[str, Any], now: float) -> tuple[list[BudgetLease], int]:
        reaped = 0
        alive_leases: list[BudgetLease] = []
        raw_leases: dict[str, Any] = state.get("leases", {})
        for lid in list(raw_leases.keys()):
            lease = BudgetLease.from_dict(raw_leases[lid]) if isinstance(raw_leases[lid], dict) else None
            if lease is None or lease.expires_ts <= now or not self._pid_alive(lease.pid, lease.pid_starttime_ticks):
                raw_leases.pop(lid, None)
                reaped += 1
            else:
                alive_leases.append(lease)
        raw_waiters: dict[str, Any] = state.get("waiters", {})
        for wid in list(raw_waiters.keys()):
            w = raw_waiters[wid]
            if not isinstance(w, dict):
                raw_waiters.pop(wid, None)
                continue
            exp = float(w.get("expires_ts", 0.0) or 0.0)
            wpid = int(w.get("pid", 0) or 0)
            wst = w.get("pid_starttime_ticks")
            if exp <= now or (wpid > 0 and not self._pid_alive(wpid, int(wst) if wst is not None else None)):
                raw_waiters.pop(wid, None)
        return alive_leases, reaped

    def _effective_limit_mb(self, sample: HostPressureSample, fallback_limit_mb: float) -> float:
        candidates: list[float] = []
        if self.budget_mb > 0:
            candidates.append(self.budget_mb)
        if sample.parent_memory_max_mb is not None and sample.parent_memory_max_mb > 0:
            candidates.append(sample.parent_memory_max_mb)
        if candidates:
            return min(candidates)
        return max(0.0, fallback_limit_mb)

    def _evaluate(
        self,
        *,
        leases: list[BudgetLease],
        waiters: dict[str, Any],
        waiter_id: str | None,
        stage: str,
        priority: int,
        estimated_mb: float,
        sample: HostPressureSample,
        fallback_limit_mb: float,
        now: float,
        reaped: int,
    ) -> BudgetDecision:
        parent_ws = sample.parent_working_set_mb()
        if parent_ws is not None:
            parent_used_mb = parent_ws
            # Remaining growth above observed current_mb avoids double-counting parent slice RSS.
            # Frozen leases intentionally keep their full estimated_mb reservation until resumed/released.
            in_flight_growth_mb = sum(
                max(0.0, lease.estimated_mb - lease.current_mb) for lease in leases
            )
        else:
            parent_used_mb = sum(lease.current_mb for lease in leases)
            in_flight_growth_mb = sum(max(0.0, lease.estimated_mb - lease.current_mb) for lease in leases)

        eff_limit = self._effective_limit_mb(sample, fallback_limit_mb)
        projected_mb = parent_used_mb + in_flight_growth_mb + estimated_mb + self.headroom_mb
        formal_leases = [x for x in leases if x.stage != "shadow"]
        shadow_leases = [x for x in leases if x.stage == "shadow"]
        is_shadow = stage == "shadow" or priority <= PRIORITY_SHADOW

        def _dec(would: bool, reason: str) -> BudgetDecision:
            if self.mode == "record":
                return BudgetDecision(
                    admitted=True,
                    would_admit=would,
                    reason=f"record_only:{reason}" if not would else reason,
                    mode=self.mode,
                    projected_mb=round(projected_mb, 1),
                    effective_limit_mb=round(eff_limit, 1),
                    parent_used_mb=round(parent_used_mb, 1),
                    in_flight_growth_mb=round(in_flight_growth_mb, 1),
                    active_formal_leases=len(formal_leases),
                    active_shadow_leases=len(shadow_leases),
                    reaped_orphans=reaped,
                )
            return BudgetDecision(
                admitted=would,
                would_admit=would,
                reason=reason,
                mode=self.mode,
                projected_mb=round(projected_mb, 1),
                effective_limit_mb=round(eff_limit, 1),
                parent_used_mb=round(parent_used_mb, 1),
                in_flight_growth_mb=round(in_flight_growth_mb, 1),
                active_formal_leases=len(formal_leases),
                active_shadow_leases=len(shadow_leases),
                reaped_orphans=reaped,
            )

        # Shadow checks are strictly lowest priority.
        if is_shadow:
            has_formal_waiter = any(
                wid != waiter_id and str(w.get("stage", "")) != "shadow" for wid, w in waiters.items()
            )
            if has_formal_waiter:
                return _dec(False, "shadow_yield_formal_waiter")
            if sample.psi_some_avg60 is not None and sample.psi_some_avg60 > self.shadow_max_psi_some_avg60:
                return _dec(False, "shadow_psi_high")
            if eff_limit > 0 and projected_mb > self.shadow_max_ratio * eff_limit:
                return _dec(False, "shadow_ratio_exceeded")
            if sample.host_available_mb is not None and sample.host_available_mb < self.min_host_available_mb + estimated_mb:
                return _dec(False, "shadow_host_avail_low")
            return _dec(True, "ok")

        # Starvation guard: if another formal waiter with >= priority (or aged past guard) is waiting longer,
        # do not let smaller newcomers bypass it forever.
        for wid, w in waiters.items():
            if wid == waiter_id or str(w.get("stage", "")) == "shadow":
                continue
            w_enq = float(w.get("enqueued_ts", now))
            w_pri = int(w.get("priority", PRIORITY_NORMAL))
            if (now - w_enq) >= self.starvation_guard_s and w_pri >= priority:
                return _dec(False, "starvation_guard_yield")

        # Deadlock-free floor: always allow at least 1 formal slot when the host is otherwise idle,
        # even if its estimate exceeds the configured budget; downstream cgroup/RSS limits decide failure.
        if len(formal_leases) == 0:
            return _dec(True, "ok" if (eff_limit <= 0 or projected_mb <= eff_limit) else "deadlock_free_floor")

        if sample.psi_full_avg60 is not None and sample.psi_full_avg60 >= self.max_psi_full_avg60:
            return _dec(False, "psi_full_high")
        if sample.psi_some_avg60 is not None and sample.psi_some_avg60 >= self.max_psi_some_avg60:
            return _dec(False, "psi_some_high")
        if sample.host_available_mb is not None and sample.host_available_mb - estimated_mb < self.min_host_available_mb:
            return _dec(False, "host_available_low")
        if eff_limit > 0 and projected_mb > eff_limit:
            return _dec(False, "budget_exceeded")
        return _dec(True, "ok")

    def _degraded_try_acquire(
        self,
        *,
        stage: str,
        priority: int,
        estimated_mb: float,
        job_id: str,
        unit_name: str,
        err: Exception,
    ) -> tuple[BudgetLease | None, BudgetDecision]:
        LOG.warning("Host memory budget coordinator degraded (%s); applying local single-slot floor", err)
        now = self._clock()
        is_shadow = stage == "shadow" or priority <= PRIORITY_SHADOW
        if is_shadow:
            return None, BudgetDecision(
                admitted=False,
                would_admit=False,
                reason="degraded_deny_shadow",
                mode=self.mode,
                degraded=True,
            )
        with self._local_lock:
            if len(self._degraded_local_leases) >= 1 and self.mode == "enforce":
                return None, BudgetDecision(
                    admitted=False,
                    would_admit=False,
                    reason="degraded_local_cap",
                    mode=self.mode,
                    degraded=True,
                    active_formal_leases=len(self._degraded_local_leases),
                )
            lid = f"degraded-{uuid.uuid4().hex[:12]}"
            self._degraded_local_leases.add(lid)
        pid = os.getpid()
        lease = BudgetLease(
            lease_id=lid,
            worker_id=self.worker_id,
            tier=self.tier,
            job_id=job_id,
            stage=stage,
            unit_name=unit_name,
            priority=priority,
            pid=pid,
            pid_starttime_ticks=read_pid_starttime_ticks(pid),
            estimated_mb=max(0.0, estimated_mb),
            current_mb=0.0,
            frozen=False,
            created_ts=now,
            updated_ts=now,
            expires_ts=now + self.lease_ttl_s,
        )
        return lease, BudgetDecision(
            admitted=True,
            would_admit=True,
            reason="degraded_single_slot",
            mode=self.mode,
            degraded=True,
            active_formal_leases=1,
        )

    def try_acquire(
        self,
        *,
        stage: BudgetStage,
        estimated_mb: float,
        job_id: str = "",
        unit_name: str = "",
        tier: str | None = None,
        priority: int | None = None,
        fallback_limit_mb: float = 0.0,
        waiter_id: str | None = None,
        register_waiter: bool = False,
    ) -> tuple[BudgetLease | None, BudgetDecision]:
        """Attempt one atomic non-blocking reservation."""
        if self.mode == "off":
            return None, BudgetDecision(admitted=True, would_admit=True, reason="mode_off", mode="off")
        eff_pri = priority if priority is not None else (PRIORITY_SHADOW if stage == "shadow" else PRIORITY_NORMAL)
        est = max(0.0, float(estimated_mb))
        try:
            sample = self._pressure_sampler()
            with self._locked_state() as state:
                now = self._clock()
                leases, reaped = self._reap_unlocked(state, now)
                dec = self._evaluate(
                    leases=leases,
                    waiters=state["waiters"],
                    waiter_id=waiter_id,
                    stage=stage,
                    priority=eff_pri,
                    estimated_mb=est,
                    sample=sample,
                    fallback_limit_mb=fallback_limit_mb,
                    now=now,
                    reaped=reaped,
                )
                if dec.admitted:
                    if waiter_id is not None:
                        state["waiters"].pop(waiter_id, None)
                    pid = os.getpid()
                    lease = BudgetLease(
                        lease_id=uuid.uuid4().hex,
                        worker_id=self.worker_id,
                        tier=tier if tier is not None else self.tier,
                        job_id=job_id,
                        stage=stage,
                        unit_name=unit_name,
                        priority=eff_pri,
                        pid=pid,
                        pid_starttime_ticks=read_pid_starttime_ticks(pid),
                        estimated_mb=est,
                        current_mb=0.0,
                        frozen=False,
                        created_ts=now,
                        updated_ts=now,
                        expires_ts=now + self.lease_ttl_s,
                    )
                    state["leases"][lease.lease_id] = asdict(lease)
                    return lease, dec
                if register_waiter and waiter_id is not None and stage != "shadow":
                    existing = state["waiters"].get(waiter_id)
                    enq = float(existing["enqueued_ts"]) if isinstance(existing, dict) and "enqueued_ts" in existing else now
                    pid = os.getpid()
                    state["waiters"][waiter_id] = {
                        "worker_id": self.worker_id,
                        "stage": stage,
                        "priority": eff_pri,
                        "estimated_mb": est,
                        "enqueued_ts": enq,
                        "expires_ts": now + min(self.lease_ttl_s, 60.0),
                        "pid": pid,
                        "pid_starttime_ticks": read_pid_starttime_ticks(pid),
                    }
                return None, dec
        except Exception as exc:
            return self._degraded_try_acquire(
                stage=stage,
                priority=eff_pri,
                estimated_mb=est,
                job_id=job_id,
                unit_name=unit_name,
                err=exc,
            )

    def clear_waiter(self, waiter_id: str) -> None:
        if self.mode == "off" or not waiter_id:
            return
        try:
            with self._locked_state() as state:
                state["waiters"].pop(waiter_id, None)
        except Exception:
            pass

    def renew(
        self,
        lease_id: str,
        *,
        current_mb: float | None = None,
        estimated_mb: float | None = None,
    ) -> bool:
        if self.mode == "off" or not lease_id:
            return True
        if lease_id.startswith("degraded-"):
            with self._local_lock:
                return lease_id in self._degraded_local_leases
        try:
            with self._locked_state() as state:
                now = self._clock()
                self._reap_unlocked(state, now)
                raw = state["leases"].get(lease_id)
                if not isinstance(raw, dict):
                    return False
                raw["updated_ts"] = now
                raw["expires_ts"] = now + self.lease_ttl_s
                if current_mb is not None and current_mb >= 0:
                    raw["current_mb"] = float(current_mb)
                if estimated_mb is not None and estimated_mb >= 0:
                    raw["estimated_mb"] = float(estimated_mb)
                return True
        except Exception:
            return False

    def set_frozen(self, lease_id: str, frozen: bool) -> bool:
        """Mark a lease frozen/unfrozen without releasing its memory reservation."""
        if self.mode == "off" or not lease_id:
            return True
        if lease_id.startswith("degraded-"):
            return True
        try:
            with self._locked_state() as state:
                raw = state["leases"].get(lease_id)
                if not isinstance(raw, dict):
                    return False
                raw["frozen"] = bool(frozen)
                raw["updated_ts"] = self._clock()
                return True
        except Exception:
            return False

    def release(self, lease_id: str | None) -> None:
        if self.mode == "off" or not lease_id:
            return
        if lease_id.startswith("degraded-"):
            with self._local_lock:
                self._degraded_local_leases.discard(lease_id)
            return
        try:
            with self._locked_state() as state:
                state["leases"].pop(lease_id, None)
        except Exception:
            LOG.warning("Failed releasing host budget lease %s", lease_id, exc_info=True)

    def snapshot(self) -> dict[str, Any]:
        """Return a reaped snapshot of active leases and waiters."""
        if self.mode == "off":
            return {"mode": "off", "leases": [], "waiters": {}, "reaped": 0}
        with self._locked_state() as state:
            now = self._clock()
            leases, reaped = self._reap_unlocked(state, now)
            return {
                "mode": self.mode,
                "leases": [asdict(x) for x in leases],
                "waiters": dict(state["waiters"]),
                "reaped": reaped,
            }

    async def acquire(
        self,
        *,
        stage: BudgetStage,
        estimated_mb: float,
        job_id: str = "",
        unit_name: str = "",
        tier: str | None = None,
        priority: int | None = None,
        fallback_limit_mb: float = 0.0,
        max_wait_s: float = 1800.0,
        poll_interval_s: float = 0.5,
        cancel_event: asyncio.Event | None = None,
        on_wait: Callable[[BudgetDecision, float], None] | None = None,
    ) -> tuple[BudgetLease | None, BudgetDecision, int]:
        """Asynchronously wait until admitted, cancelled, or ``max_wait_s`` elapses."""
        if self.mode == "off":
            return None, BudgetDecision(admitted=True, would_admit=True, reason="mode_off", mode="off"), 0
        t0 = time.monotonic()
        waiter_id = uuid.uuid4().hex if stage != "shadow" else None
        last_log_s = -10.0
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return (
                        None,
                        BudgetDecision(admitted=False, would_admit=False, reason="cancelled", mode=self.mode),
                        int((time.monotonic() - t0) * 1000),
                    )
                lease, dec = await asyncio.to_thread(
                    self.try_acquire,
                    stage=stage,
                    estimated_mb=estimated_mb,
                    job_id=job_id,
                    unit_name=unit_name,
                    tier=tier,
                    priority=priority,
                    fallback_limit_mb=fallback_limit_mb,
                    waiter_id=waiter_id,
                    register_waiter=stage != "shadow",
                )
                elapsed_s = time.monotonic() - t0
                if dec.admitted or stage == "shadow" or elapsed_s >= max_wait_s:
                    return lease, dec, int(elapsed_s * 1000)
                if on_wait is not None and (elapsed_s == 0.0 or elapsed_s - last_log_s >= 10.0):
                    on_wait(dec, elapsed_s)
                    last_log_s = elapsed_s
                sleep_s = min(max(0.02, poll_interval_s) * random.uniform(0.85, 1.15), max(0.01, max_wait_s - elapsed_s))
                if cancel_event is not None:
                    try:
                        await asyncio.wait_for(cancel_event.wait(), timeout=sleep_s)
                        return (
                            None,
                            BudgetDecision(admitted=False, would_admit=False, reason="cancelled", mode=self.mode),
                            int((time.monotonic() - t0) * 1000),
                        )
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(sleep_s)
        finally:
            if waiter_id is not None:
                await asyncio.to_thread(self.clear_waiter, waiter_id)
