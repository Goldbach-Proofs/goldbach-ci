"""Bounded cgroup v2 freeze, chunked ``memory.reclaim``, and watchdog recovery.

Default disabled (``enabled=False``). Designed as an optional pressure-relief actuator
for an isolated worker sandbox child cgroup — NEVER for a parent slice, root cgroup,
system service, worker daemon, or watchdog process.

Operational invariants:
- Freezing pauses execution only; it does NOT release memory by itself.
- Every ``memory.reclaim`` write is capped to ``<= max_reclaim_anon_ratio * anon``
  (default ``0.80``) in bounded chunks (default ``1024 MiB``) with a hard wall-clock
  timeout (default ``5.0s``) to avoid kernel reclaim spin when non-reclaimable kernel
  memory dominates the cgroup.
- Every error (``EAGAIN``, ``EPERM``, ``ENOENT``, timeout, zero progress) is returned
  explicitly without modifying global sysctls such as ``vm.swappiness``.
- An independent background watchdog enforces ``max_freeze_s``, ``max_freeze_count``,
  and ``max_concurrent_frozen``, and ``unfreeze_all()`` restores every managed cgroup
  on cancel, timeout, exit, or signal.
"""

from __future__ import annotations

import errno
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .host_budget import HostMemoryBudget
from .sandbox import CgroupMemoryTelemetry, read_cgroup_memory_telemetry

LOG = logging.getLogger(__name__)

_MIB = 1024 * 1024

_FORBIDDEN_CGROUP_NAMES = frozenset(
    {
        "",
        "/",
        "system.slice",
        "user.slice",
        "init.scope",
        "machine.slice",
        "goldbach-ci-workers.slice",
    }
)


@dataclass(frozen=True)
class FreezeCapabilities:
    available: bool
    has_freeze: bool
    has_events: bool
    has_reclaim: bool
    has_memory_low: bool
    reason: str = ""


@dataclass(frozen=True)
class ReclaimResult:
    ok: bool
    requested_bytes: int
    reclaimed_bytes: int
    chunks_written: int
    elapsed_s: float
    before_anon_bytes: int | None
    after_anon_bytes: int | None
    before_telemetry: CgroupMemoryTelemetry | None
    after_telemetry: CgroupMemoryTelemetry | None
    error: str = ""


@dataclass
class ManagedFreezeRecord:
    lease_id: str
    cgroup_dir: Path
    frozen: bool = False
    frozen_at: float = 0.0
    freeze_count: int = 0
    total_frozen_s: float = 0.0
    original_memory_low: str | None = None
    last_error: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii")
    except OSError:
        return None


def _read_cgroup_frozen_flag(cg_dir: Path) -> int | None:
    raw = _read_text(cg_dir / "cgroup.events")
    if raw is None:
        return None
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "frozen":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def _read_cgroup_pids(cg_dir: Path) -> set[int]:
    raw = _read_text(cg_dir / "cgroup.procs")
    out: set[int] = set()
    if raw is None:
        return out
    for line in raw.splitlines():
        s = line.strip()
        if s.isdigit():
            out.add(int(s))
    return out


def probe_cgroup_capabilities(cg_dir: Path) -> FreezeCapabilities:
    """Detect whether ``cg_dir`` supports cgroup v2 freeze and reclaim controls."""
    if not cg_dir.is_dir():
        return FreezeCapabilities(False, False, False, False, False, "cgroup_missing")
    has_freeze = (cg_dir / "cgroup.freeze").is_file()
    has_events = (cg_dir / "cgroup.events").is_file()
    has_reclaim = (cg_dir / "memory.reclaim").is_file()
    has_low = (cg_dir / "memory.low").is_file()
    ok = has_freeze and has_events
    return FreezeCapabilities(ok, has_freeze, has_events, has_reclaim, has_low, "" if ok else "freeze_unsupported")


def validate_sandbox_cgroup_target(
    cg_dir: Path,
    *,
    allowed_parent_dir: Path,
    protected_pids: set[int] | None = None,
) -> tuple[bool, str]:
    """Ensure ``cg_dir`` is a strict child of ``allowed_parent_dir`` and holds no protected PIDs."""
    try:
        parent = allowed_parent_dir.resolve(strict=True)
        target = cg_dir.resolve(strict=True)
    except OSError:
        return False, "path_not_found"
    if not target.is_dir():
        return False, "not_a_directory"
    if target == parent:
        return False, "cannot_target_parent_slice"
    try:
        rel = target.relative_to(parent)
    except ValueError:
        return False, "outside_allowed_parent"
    if not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        return False, "invalid_relative_path"
    if target.name in _FORBIDDEN_CGROUP_NAMES or target.name.endswith(".slice"):
        return False, "forbidden_cgroup_name"
    # Reject root cgroup explicitly even if allowed_parent_dir were misconfigured.
    if str(target) in ("/", "/sys", "/sys/fs", "/sys/fs/cgroup"):
        return False, "forbidden_root_cgroup"
    pids = set(protected_pids or ())
    pids.add(os.getpid())
    pids.add(os.getppid())
    pids.add(1)
    cg_pids = _read_cgroup_pids(target)
    if cg_pids & pids:
        return False, "contains_protected_pid"
    return True, "ok"


class CgroupFreezeArbiter:
    """Bounded, allowlisted cgroup v2 freeze/reclaim controller with watchdog."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        allowed_parent_dir: Path = Path("/sys/fs/cgroup/goldbach-ci-workers.slice"),
        max_freeze_s: float = 120.0,
        max_freeze_count: int = 3,
        max_concurrent_frozen: int = 1,
        freeze_confirm_timeout_s: float = 2.0,
        reclaim_chunk_mb: int = 1024,
        max_reclaim_anon_ratio: float = 0.80,
        reclaim_chunk_timeout_s: float = 5.0,
        reclaim_min_progress_mb: float = 16.0,
        watchdog_interval_s: float = 1.0,
        host_budget: HostMemoryBudget | None = None,
        protected_pids: set[int] | None = None,
        clock: Callable[[], float] | None = None,
        write_timeout_runner: Callable[[Path, str, float], tuple[bool, str]] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.allowed_parent_dir = Path(allowed_parent_dir)
        self.max_freeze_s = max(0.5, float(max_freeze_s))
        self.max_freeze_count = max(1, int(max_freeze_count))
        self.max_concurrent_frozen = max(1, int(max_concurrent_frozen))
        self.freeze_confirm_timeout_s = max(0.05, float(freeze_confirm_timeout_s))
        self.reclaim_chunk_bytes = max(4 * _MIB, int(reclaim_chunk_mb) * _MIB)
        self.max_reclaim_anon_ratio = min(0.85, max(0.05, float(max_reclaim_anon_ratio)))
        self.reclaim_chunk_timeout_s = max(0.1, float(reclaim_chunk_timeout_s))
        self.reclaim_min_progress_bytes = max(0, int(reclaim_min_progress_mb * _MIB))
        self.watchdog_interval_s = max(0.05, float(watchdog_interval_s))
        self.host_budget = host_budget
        self.protected_pids = set(protected_pids or ())
        self._clock = clock or time.monotonic
        self._write_timeout_runner = write_timeout_runner or self._default_write_with_timeout
        self._lock = threading.Lock()
        self._records: dict[str, ManagedFreezeRecord] = {}
        self._stop_watchdog = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    @staticmethod
    def _default_write_with_timeout(path: Path, payload: str, timeout_s: float) -> tuple[bool, str]:
        result: list[tuple[bool, str]] = []

        def _worker() -> None:
            try:
                fd = os.open(str(path), os.O_WRONLY)
                try:
                    os.write(fd, payload.encode("ascii"))
                finally:
                    os.close(fd)
                result.append((True, "ok"))
            except OSError as exc:
                if exc.errno == errno.EAGAIN:
                    result.append((False, "EAGAIN"))
                elif exc.errno in (errno.EPERM, errno.EACCES):
                    result.append((False, "EPERM"))
                elif exc.errno == errno.ENOENT:
                    result.append((False, "ENOENT"))
                elif exc.errno == errno.EINVAL:
                    result.append((False, "EINVAL"))
                else:
                    result.append((False, f"OSError:{exc.errno}"))

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        th.join(timeout=timeout_s)
        if th.is_alive():
            return False, "write_timeout"
        return result[0] if result else (False, "unknown")

    def register(self, lease_id: str, cgroup_dir: Path) -> tuple[bool, str]:
        """Register an active sandbox child cgroup for bounded freeze management."""
        ok, reason = validate_sandbox_cgroup_target(
            cgroup_dir,
            allowed_parent_dir=self.allowed_parent_dir,
            protected_pids=self.protected_pids,
        )
        if not ok:
            return False, reason
        with self._lock:
            self._records[lease_id] = ManagedFreezeRecord(lease_id=lease_id, cgroup_dir=cgroup_dir.resolve())
        return True, "ok"

    def unregister(self, lease_id: str) -> None:
        """Unfreeze (best effort) and drop tracking for a finished lease."""
        self.unfreeze(lease_id, reason="unregister")
        with self._lock:
            self._records.pop(lease_id, None)

    def start_watchdog(self) -> None:
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._stop_watchdog.clear()
        self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="cgroup-freeze-watchdog", daemon=True)
        self._watchdog_thread.start()

    def stop_watchdog(self, *, unfreeze_managed: bool = True) -> None:
        self._stop_watchdog.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=max(1.0, self.watchdog_interval_s * 3))
            self._watchdog_thread = None
        if unfreeze_managed:
            self.unfreeze_all(reason="watchdog_stop")

    def _watchdog_loop(self) -> None:
        while not self._stop_watchdog.wait(self.watchdog_interval_s):
            self.enforce_watchdog_once()

    def enforce_watchdog_once(self) -> list[str]:
        """Thaw any managed cgroup whose continuous freeze duration reached ``max_freeze_s``."""
        now = self._clock()
        expired: list[str] = []
        with self._lock:
            for lid, rec in self._records.items():
                if rec.frozen and (now - rec.frozen_at) >= self.max_freeze_s:
                    expired.append(lid)
        for lid in expired:
            LOG.warning("Freeze watchdog thawing lease=%s after >= %.1fs", lid, self.max_freeze_s)
            self.unfreeze(lid, reason="watchdog_max_freeze_s")
        return expired

    def freeze(self, lease_id: str, *, reason: str = "pressure") -> tuple[bool, str]:
        """Freeze a registered sandbox child cgroup and confirm ``cgroup.events`` ``frozen 1``."""
        if not self.enabled:
            return False, "disabled"
        with self._lock:
            rec = self._records.get(lease_id)
            if rec is None:
                return False, "unregistered_lease"
            if rec.frozen:
                return True, "already_frozen"
            if rec.freeze_count >= self.max_freeze_count:
                return False, "max_freeze_count_reached"
            active_frozen = sum(1 for r in self._records.values() if r.frozen)
            if active_frozen >= self.max_concurrent_frozen:
                return False, "max_concurrent_frozen_reached"
            cg_dir = rec.cgroup_dir

        ok, why = validate_sandbox_cgroup_target(
            cg_dir,
            allowed_parent_dir=self.allowed_parent_dir,
            protected_pids=self.protected_pids,
        )
        if not ok:
            return False, why
        caps = probe_cgroup_capabilities(cg_dir)
        if not caps.available:
            return False, caps.reason

        t0 = self._clock()
        wrote, werr = self._write_timeout_runner(cg_dir / "cgroup.freeze", "1", self.freeze_confirm_timeout_s)
        if not wrote:
            return False, f"freeze_write_{werr}"

        deadline = t0 + self.freeze_confirm_timeout_s
        confirmed = False
        while True:
            flag = _read_cgroup_frozen_flag(cg_dir)
            if flag == 1:
                confirmed = True
                break
            if self._clock() >= deadline:
                break
            time.sleep(0.01)

        if not confirmed:
            # Roll back immediately if kernel did not confirm frozen state within timeout.
            self._write_timeout_runner(cg_dir / "cgroup.freeze", "0", self.freeze_confirm_timeout_s)
            return False, "freeze_confirm_timeout"

        now = self._clock()
        with self._lock:
            rec2 = self._records.get(lease_id)
            if rec2 is not None:
                rec2.frozen = True
                rec2.frozen_at = now
                rec2.freeze_count += 1
                rec2.history.append({"action": "freeze", "reason": reason, "ts": now, "latency_s": round(now - t0, 4)})
        if self.host_budget is not None:
            self.host_budget.set_frozen(lease_id, True)
        return True, "ok"

    def unfreeze(self, lease_id: str, *, reason: str = "release") -> tuple[bool, str, float]:
        """Thaw a managed cgroup and restore any saved ``memory.low``. Returns ``(ok, reason, latency_s)``."""
        with self._lock:
            rec = self._records.get(lease_id)
            if rec is None:
                return False, "unregistered_lease", 0.0
            cg_dir = rec.cgroup_dir
            was_frozen = rec.frozen
            orig_low = rec.original_memory_low

        t0 = self._clock()
        if not (cg_dir / "cgroup.freeze").is_file():
            with self._lock:
                if lease_id in self._records:
                    self._records[lease_id].frozen = False
            if self.host_budget is not None:
                self.host_budget.set_frozen(lease_id, False)
            return True, "cgroup_gone", 0.0

        wrote, werr = self._write_timeout_runner(cg_dir / "cgroup.freeze", "0", self.freeze_confirm_timeout_s)
        if not wrote:
            return False, f"unfreeze_write_{werr}", round(self._clock() - t0, 4)

        if orig_low is not None and (cg_dir / "memory.low").is_file():
            self._write_timeout_runner(cg_dir / "memory.low", orig_low, 1.0)

        now = self._clock()
        lat = round(now - t0, 4)
        with self._lock:
            rec2 = self._records.get(lease_id)
            if rec2 is not None:
                if was_frozen and rec2.frozen_at > 0:
                    rec2.total_frozen_s += max(0.0, now - rec2.frozen_at)
                rec2.frozen = False
                rec2.original_memory_low = None
                rec2.history.append({"action": "unfreeze", "reason": reason, "ts": now, "latency_s": lat})
        if self.host_budget is not None:
            self.host_budget.set_frozen(lease_id, False)
        return True, "ok", lat

    def unfreeze_all(self, *, reason: str = "unfreeze_all") -> dict[str, str]:
        """Thaw all currently registered cgroups."""
        with self._lock:
            lids = list(self._records.keys())
        out: dict[str, str] = {}
        for lid in lids:
            _, r, _ = self.unfreeze(lid, reason=reason)
            out[lid] = r
        return out

    def disable_and_recover(self) -> dict[str, str]:
        """One-switch emergency disable: stop accepting freezes and unfreeze every managed cgroup."""
        self.enabled = False
        return self.unfreeze_all(reason="emergency_disable")

    def reclaim(self, lease_id: str, *, target_bytes: int, swappiness: int | None = None) -> ReclaimResult:
        """Write chunked ``memory.reclaim`` capped at ``<= max_reclaim_anon_ratio * anon``."""
        t0 = self._clock()
        with self._lock:
            rec = self._records.get(lease_id)
            cg_dir = rec.cgroup_dir if rec is not None else None
        if cg_dir is None:
            return ReclaimResult(False, 0, 0, 0, 0.0, None, None, None, None, "unregistered_lease")
        if not self.enabled:
            return ReclaimResult(False, 0, 0, 0, 0.0, None, None, None, None, "disabled")
        reclaim_path = cg_dir / "memory.reclaim"
        if not reclaim_path.is_file():
            return ReclaimResult(False, 0, 0, 0, 0.0, None, None, None, None, "reclaim_unsupported")

        before = read_cgroup_memory_telemetry(cg_dir, scope="sandbox", phase="pre_reclaim", reused=True)
        before_anon = before.anon_bytes if before is not None else None
        if before_anon is None or before_anon <= 0:
            return ReclaimResult(False, 0, 0, 0, round(self._clock() - t0, 4), before_anon, before_anon, before, before, "anon_unavailable_or_zero")

        cap = int(before_anon * self.max_reclaim_anon_ratio)
        want = max(0, min(int(target_bytes), cap))
        if want <= 0:
            return ReclaimResult(True, 0, 0, 0, 0.0, before_anon, before_anon, before, before, "")

        remaining = want
        chunks = 0
        last_err = ""
        prev_anon = before_anon
        while remaining > 0 and self.enabled:
            chunk = min(remaining, self.reclaim_chunk_bytes)
            payload = f"{chunk} swappiness={int(swappiness)}" if swappiness is not None else str(chunk)
            ok, err = self._write_timeout_runner(reclaim_path, payload, self.reclaim_chunk_timeout_s)
            chunks += 1
            if not ok:
                last_err = err
                # EAGAIN / write_timeout / EPERM / ENOENT all terminate bounded reclaim cleanly.
                break
            cur_tel = read_cgroup_memory_telemetry(cg_dir, scope="sandbox", phase="mid_reclaim", reused=True, prev=before)
            cur_anon = cur_tel.anon_bytes if cur_tel is not None else None
            if cur_anon is not None and (prev_anon - cur_anon) < self.reclaim_min_progress_bytes:
                last_err = "no_progress"
                break
            if cur_anon is not None:
                prev_anon = cur_anon
            remaining -= chunk

        after = read_cgroup_memory_telemetry(cg_dir, scope="sandbox", phase="post_reclaim", reused=True, prev=before)
        after_anon = after.anon_bytes if after is not None else None
        reclaimed = max(0, before_anon - after_anon) if after_anon is not None else 0
        return ReclaimResult(
            ok=(reclaimed > 0 or last_err == ""),
            requested_bytes=want,
            reclaimed_bytes=reclaimed,
            chunks_written=chunks,
            elapsed_s=round(self._clock() - t0, 4),
            before_anon_bytes=before_anon,
            after_anon_bytes=after_anon,
            before_telemetry=before,
            after_telemetry=after,
            error=last_err,
        )

    def boost_winner_memory_low(self, winner_lease_id: str, low_bytes: int) -> tuple[bool, str]:
        """Temporarily raise ``memory.low`` on a non-victim winner cgroup (restored on unregister/unfreeze)."""
        if not self.enabled:
            return False, "disabled"
        with self._lock:
            rec = self._records.get(winner_lease_id)
            if rec is None:
                return False, "unregistered_lease"
            cg_dir = rec.cgroup_dir
        low_path = cg_dir / "memory.low"
        if not low_path.is_file():
            return False, "memory_low_unsupported"
        orig = (_read_text(low_path) or "0").strip()
        ok, err = self._write_timeout_runner(low_path, str(max(0, int(low_bytes))), 1.0)
        if not ok:
            return False, err
        with self._lock:
            rec2 = self._records.get(winner_lease_id)
            if rec2 is not None and rec2.original_memory_low is None:
                rec2.original_memory_low = orig
        return True, "ok"

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "managed": len(self._records),
                "frozen": sum(1 for r in self._records.values() if r.frozen),
                "records": {
                    lid: {
                        "frozen": r.frozen,
                        "freeze_count": r.freeze_count,
                        "total_frozen_s": round(r.total_frozen_s, 3),
                        "history_len": len(r.history),
                    }
                    for lid, r in self._records.items()
                },
            }
