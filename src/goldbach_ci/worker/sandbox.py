"""Single-job sandbox execution via Linux systemd-run transient service (cgroup v2) or dev subprocess."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psutil

from ..shared.protocol import ResourceLimits

LOG = logging.getLogger("goldbach_ci.worker.sandbox")
sandbox_cpu_observer: ContextVar[Callable[[int], None] | None] = ContextVar("sandbox_cpu_observer", default=None)

FORWARDED_ENV_KEYS = (
    "PATH",
    "ELAN_HOME",
    "LEAN_PATH",
    "LEAN_NUM_THREADS",
    "LECK_WORKER",
    "LECK_PROGRESS_PLAN",
    "RUST_MIN_STACK",
    "TMPDIR",
    "HOME",
    "MIMALLOC_SHOW_STATS",
    "MIMALLOC_PURGE_DELAY",
    "MIMALLOC_PURGE_DECOMMITS",
    "MIMALLOC_ARENA_EAGER_COMMIT",
)

# 512 MiB stack ceiling (lazily demand-paged on Linux: untouched pages cost 0 RSS, supports Lean --tstack=400000)
DEFAULT_STACK_LIMIT_BYTES = 512 * 1024 * 1024

# Linux x86_64/arm64 canonical POSIX signal names (kept explicit so Windows test hosts match Linux workers)
_POSIX_SIGNAL_NAMES: dict[int, str] = {
    1: "SIGHUP",
    2: "SIGINT",
    3: "SIGQUIT",
    4: "SIGILL",
    5: "SIGTRAP",
    6: "SIGABRT",
    7: "SIGBUS",
    8: "SIGFPE",
    9: "SIGKILL",
    11: "SIGSEGV",
    13: "SIGPIPE",
    14: "SIGALRM",
    15: "SIGTERM",
    24: "SIGXCPU",
    25: "SIGXFSZ",
}

SIG_KILL = 9
SIG_XFSZ = 25

# systemd.exec(5) reserves exit codes 200-243 for pre-exec service setup failures (e.g. 203/EXEC, 226/NAMESPACE).
SYSTEMD_EXEC_EXIT_MIN = 200
SYSTEMD_EXEC_EXIT_MAX = 243
_SYSTEMD_LAUNCH_ERR_PREFIXES = (
    "Failed to start transient service unit",
    "Failed to connect to bus",
)


def signal_name(sig: int) -> str:
    """Resolve a POSIX signal number to its canonical name (e.g. 25 -> 'SIGXFSZ')."""
    if sig in _POSIX_SIGNAL_NAMES:
        return _POSIX_SIGNAL_NAMES[sig]
    try:
        return signal.Signals(sig).name
    except ValueError:
        return f"SIG{sig}"


@dataclass(frozen=True)
class CgroupMemoryTelemetry:
    """Structured Linux cgroup v2 memory, swap, event, and PSI snapshot (never falls back to host counters)."""

    scope: str  # "parent_slice", "pool_slice", or "sandbox"
    phase: str = ""
    monotonic_ts: float = 0.0
    window_s: float | None = None
    reused: bool = False
    current_bytes: int | None = None
    peak_bytes: int | None = None
    sampled_peak_bytes: int | None = None
    peak_is_historical: bool = False
    swap_current_bytes: int | None = None
    swap_peak_bytes: int | None = None
    anon_bytes: int | None = None
    file_bytes: int | None = None
    inactive_file_bytes: int | None = None
    working_set_bytes: int | None = None
    pswpin: int | None = None
    pswpout: int | None = None
    refault_anon: int | None = None
    refault_file: int | None = None
    pgmajfault: int | None = None
    events_local: dict[str, int] | None = None
    events_delta: dict[str, int] | None = None
    psi_some_avg10: float | None = None
    psi_some_avg60: float | None = None
    psi_full_avg60: float | None = None
    psi_full_total_us: int | None = None
    psi_full_delta_us: int | None = None
    unavailable_fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "phase": self.phase,
            "monotonic_ts": self.monotonic_ts,
            "window_s": self.window_s,
            "reused": self.reused,
            "units": {"memory": "bytes", "psi_total": "usec", "counters": "pages_or_events"},
            "current_bytes": self.current_bytes,
            "peak_bytes": self.peak_bytes,
            "sampled_peak_bytes": self.sampled_peak_bytes,
            "peak_is_historical": self.peak_is_historical,
            "swap_current_bytes": self.swap_current_bytes,
            "swap_peak_bytes": self.swap_peak_bytes,
            "anon_bytes": self.anon_bytes,
            "file_bytes": self.file_bytes,
            "inactive_file_bytes": self.inactive_file_bytes,
            "working_set_bytes": self.working_set_bytes,
            "pswpin": self.pswpin,
            "pswpout": self.pswpout,
            "refault_anon": self.refault_anon,
            "refault_file": self.refault_file,
            "pgmajfault": self.pgmajfault,
            "events_local": dict(self.events_local) if self.events_local is not None else None,
            "events_delta": dict(self.events_delta) if self.events_delta is not None else None,
            "psi_some_avg10": self.psi_some_avg10,
            "psi_some_avg60": self.psi_some_avg60,
            "psi_full_avg60": self.psi_full_avg60,
            "psi_full_total_us": self.psi_full_total_us,
            "psi_full_delta_us": self.psi_full_delta_us,
            "unavailable_fields": list(self.unavailable_fields),
        }


@dataclass
class ExecResult:
    returncode: int
    stdout: str
    stderr: str
    wall_s: float
    peak_mem_mb: float
    peak_ram_mb: float = 0.0
    peak_swap_mb: float = 0.0
    timed_out: bool = False
    oom_killed: bool = False
    cancelled: bool = False
    killed_signal: int | None = None
    killed_signal_name: str = ""
    systemd_result: str = ""
    fsize_limit_mb: int = 0
    launch_failed: bool = False
    confirmed_oom: bool = False
    oom_evidence: str = ""
    peak_anon_mb: float | None = None
    peak_file_mb: float | None = None
    pswpin_delta: int | None = None
    pswpout_delta: int | None = None
    refault_anon_delta: int | None = None
    refault_file_delta: int | None = None
    psi_full_delta_us: int | None = None
    memory_events_delta: dict[str, int] | None = None
    cpu_usage_usec: int | None = None
    telemetry: CgroupMemoryTelemetry | None = None


def _has_systemd_launch_stderr(stderr: str) -> bool:
    for line in (stderr or "").splitlines():
        stripped = line.lstrip()
        if any(stripped.startswith(prefix) for prefix in _SYSTEMD_LAUNCH_ERR_PREFIXES):
            return True
    return False


def is_sandbox_launch_failure(res: ExecResult, *, sandbox_mode: str | None = "systemd") -> bool:
    """Return True when systemd-run failed before the sandboxed tool could execute."""
    if res.launch_failed:
        return True
    if sandbox_mode != "systemd":
        return False
    if res.returncode == 0 or res.timed_out or res.oom_killed or res.cancelled or res.killed_signal is not None:
        return False
    if SYSTEMD_EXEC_EXIT_MIN <= res.returncode <= SYSTEMD_EXEC_EXIT_MAX:
        return True
    return _has_systemd_launch_stderr(res.stderr)


def format_exec_failure(res: ExecResult, tool: str = "process") -> str:
    """Render a high-signal failure explanation when a sandboxed command dies from a signal or resource limit."""
    sig = res.killed_signal
    name = res.killed_signal_name or (signal_name(sig) if sig is not None else "")
    if sig == SIG_XFSZ:
        lim = res.fsize_limit_mb or 1024
        return (
            f"{tool} killed by SIGXFSZ (signal 25, exit {res.returncode}): "
            f"output file exceeded sandbox LimitFSIZE={lim} MiB "
            f"(e.g. single .olean > {lim} MiB); split the module or shrink proof terms"
        )
    if sig == 11:
        stack_mb = DEFAULT_STACK_LIMIT_BYTES // (1024 * 1024)
        return (
            f"{tool} killed by SIGSEGV (signal 11, exit {res.returncode}; "
            f"possible stack overflow exceeding LimitSTACK={stack_mb} MiB or native crash)"
        )
    if sig == 6:
        return (
            f"{tool} killed by SIGABRT (signal 6, exit {res.returncode}; "
            "possible assertion failure or C++ std::bad_alloc)"
        )
    if sig == 7:
        return f"{tool} killed by SIGBUS (signal 7, exit {res.returncode})"
    if sig == 24:
        return f"{tool} killed by SIGXCPU (signal 24, exit {res.returncode})"
    if sig is not None:
        detail = f", systemd result={res.systemd_result}" if res.systemd_result else ""
        return f"{tool} killed by {name} (signal {sig}{detail}, exit {res.returncode})"
    if res.systemd_result and res.systemd_result not in ("success", "exit-code"):
        return f"{tool} exited {res.returncode} (systemd result={res.systemd_result})"
    return f"{tool} exited {res.returncode}"


def format_mem_peak(peak_mem_mb: float, peak_ram_mb: float = 0.0, peak_swap_mb: float = 0.0) -> str:
    """Format total memory peak, expanding (ram+zram) breakdown whenever ZRAM swap was materially used."""
    total_gib = peak_mem_mb / 1024.0
    if peak_swap_mb >= 16.0:
        ram_gib = (peak_ram_mb if peak_ram_mb > 0 else max(0.0, peak_mem_mb - peak_swap_mb)) / 1024.0
        swap_gib = peak_swap_mb / 1024.0
        return f"{total_gib:.2f}GiB (ram={ram_gib:.2f}+zram={swap_gib:.2f})"
    return f"{total_gib:.2f}GiB"


def _derive_pool_slice(sandbox_slice: str, worker_id: str) -> str:
    """Build a single-level nested per-worker shared pool slice under sandbox_slice."""
    clean_id = re.sub(r"[^a-zA-Z0-9]+", "_", (worker_id or "").strip()).strip("_")
    if not clean_id:
        return ""
    parent = (sandbox_slice or "").strip()
    if parent:
        base = parent[:-6] if parent.endswith(".slice") else parent
        return f"{base}-{clean_id}.slice"
    return f"gbci-{clean_id}.slice"


@dataclass
class _LiveSandboxStats:
    cpu_cores: float = 0.0
    cur_mem_bytes: int = 0
    cur_ram_bytes: int = 0
    cur_swap_bytes: int = 0
    peak_mem_bytes: int = 0


@dataclass
class LiveSandboxUsage:
    cpu_cores: float = 0.0
    mem_mb: float = 0.0
    ram_mb: float = 0.0
    swap_mb: float = 0.0
    peak_mem_mb: float = 0.0
    active_count: int = 0


@dataclass(frozen=True)
class PoolMemoryPressure:
    """Point-in-time cgroup v2 memory, ZRAM swap, and PSI pressure snapshot for a worker's pool slice."""

    ram_mb: float = 0.0
    swap_mb: float = 0.0
    psi_some_avg10: float = 0.0
    psi_some_avg60: float = 0.0
    psi_full_avg60: float = 0.0
    anon_mb: float | None = None
    file_mb: float | None = None
    inactive_file_mb: float | None = None
    pswpin: int | None = None
    pswpout: int | None = None
    refault_anon: int | None = None
    refault_file: int | None = None
    psi_full_total_us: int | None = None
    events_local: dict[str, int] | None = None
    io_full_avg60: float = 0.0


class SandboxRunner:
    """Runs lean / leck inside a per-command cgroup v2 transient service (systemd-run) or subprocess."""

    def __init__(
        self,
        *,
        mode: Literal["systemd", "subprocess"] = "systemd",
        sandbox_user: str = "goldbach-sandbox",
        sandbox_slice: str = "",
        sandbox_swap_mb: int = 0,
        worker_id: str = "",
        background: bool = False,
    ) -> None:
        self.mode = mode
        self.background = background
        self.sandbox_user = sandbox_user
        self.sandbox_slice = sandbox_slice.strip()
        self.sandbox_swap_mb = max(0, int(sandbox_swap_mb))
        self.worker_id = worker_id.strip()
        self.pool_slice = _derive_pool_slice(self.sandbox_slice, self.worker_id)
        self._pool_lock = threading.Lock()
        self._configured_pool_key: tuple[float, int, int] | None = None
        self._active_sandboxes: dict[str, _LiveSandboxStats] = {}

    @property
    def effective_slice(self) -> str:
        """The slice that child transient sandbox units attach to (per-worker shared pool if configured)."""
        return self.pool_slice or self.sandbox_slice

    def ensure_pool_limits(self, limits: ResourceLimits) -> None:
        """Configure the per-worker shared cgroup v2 slice (RAM + ZRAM + CPU pool) via systemd runtime properties."""
        # Several DAG modules may enter via to_thread concurrently. Serialize
        # the check and apply so a failed update cannot leave a valid cache key.
        with self._pool_lock:
            self._apply_pool_limits(limits)

    def pool_limits(self, ram_mb: int | None) -> tuple[int | None, int, bool]:
        """Apply operator ceilings consistently to local enforcement and telemetry."""
        swap_mb = self.sandbox_swap_mb
        # Per-worker policy does not apply to standalone probes / background projects.
        strict = False
        if self.worker_id and not self.background:
            ram_cap = os.getenv("CI_WORKER_POOL_MEMORY_MAX_MB")
            swap_cap = os.getenv("CI_WORKER_POOL_SWAP_MAX_MB")
            strict = ram_cap is not None or swap_cap is not None
            if ram_cap is not None:
                if int(ram_cap) <= 0:
                    raise ValueError("CI_WORKER_POOL_MEMORY_MAX_MB must be positive")
                ram_mb = min(ram_mb, int(ram_cap)) if ram_mb is not None else int(ram_cap)
            if swap_cap is not None:
                if int(swap_cap) < 0:
                    raise ValueError("CI_WORKER_POOL_SWAP_MAX_MB must be nonnegative")
                swap_mb = min(swap_mb, int(swap_cap))
        return ram_mb, swap_mb, strict

    def _apply_pool_limits(self, limits: ResourceLimits) -> None:
        ram_mb, swap_mb, strict = self.pool_limits(int(limits.memory_mb))
        assert ram_mb is not None
        if not self.pool_slice or self.mode != "systemd" or platform.system() != "Linux":
            if strict:
                raise RuntimeError("Worker pool caps require an isolated Linux systemd slice")
            return
        pool_key = (float(limits.cpus), ram_mb, swap_mb)
        if self._configured_pool_key == pool_key:
            return
        self._configured_pool_key = None
        cpu_quota = max(25, int(limits.cpus * 100))
        swap_prop = f"MemorySwapMax={swap_mb}M" if swap_mb > 0 else "MemorySwapMax=0"
        cmd = [
            "systemctl",
            "set-property",
            "--runtime",
            self.pool_slice,
            "MemoryAccounting=yes",
            f"CPUQuota={cpu_quota}%",
            f"MemoryMax={ram_mb}M",
            swap_prop,
        ]
        try:
            res = subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=10)
            if res.returncode == 0:
                self._configured_pool_key = pool_key
            elif strict:
                raise RuntimeError(f"Pool cap rejected by systemd (rc={res.returncode})")
            else:
                LOG.warning("Failed to set shared pool slice %s limits (rc=%s): %s", self.pool_slice, res.returncode, res.stderr.strip())
        except Exception as exc:
            if strict:
                raise RuntimeError(f"Refusing uncapped sandbox on {self.pool_slice}") from exc
            LOG.warning("Error configuring shared pool slice %s: %s", self.pool_slice, exc)

    def get_live_usage_detail(self) -> LiveSandboxUsage:
        """Return live CPU, total/RAM/ZRAM memory, peak memory, and active sandbox count."""
        if not self._active_sandboxes:
            return LiveSandboxUsage()
        items = list(self._active_sandboxes.values())
        cpu_cores = round(sum(s.cpu_cores for s in items), 2)
        ram_mb = round(sum(s.cur_ram_bytes for s in items) / (1024 * 1024), 1)
        swap_mb = round(sum(s.cur_swap_bytes for s in items) / (1024 * 1024), 1)
        cur_mb = round(sum(s.cur_mem_bytes for s in items) / (1024 * 1024), 1)
        peak_mb = round(sum(s.peak_mem_bytes for s in items) / (1024 * 1024), 1)
        return LiveSandboxUsage(
            cpu_cores=cpu_cores,
            mem_mb=cur_mb,
            ram_mb=ram_mb,
            swap_mb=swap_mb,
            peak_mem_mb=peak_mb,
            active_count=len(items),
        )

    def get_live_usage(self) -> tuple[float, float, float, int]:
        """Return (live_cpu_cores, live_mem_mb, peak_mem_mb, active_count) across all running sandboxes."""
        u = self.get_live_usage_detail()
        return u.cpu_cores, u.mem_mb, u.peak_mem_mb, u.active_count

    def sample_pool_pressure(self) -> PoolMemoryPressure | None:
        """Read per-worker pool slice RAM, ZRAM swap, and cgroup v2 PSI (`memory.pressure`).

        Only samples the isolated per-worker `pool_slice` (never a shared host slice) so one
        worker's thrashing can never falsely trigger backoff or abort on sibling workers.
        Returns `None` on non-Linux, subprocess mode, or when cgroup v2 PSI is unavailable.
        """
        if self.mode != "systemd" or platform.system() != "Linux" or not self.pool_slice:
            return None
        cg_dir = _slice_cgroup_dir(self.pool_slice)
        if not cg_dir.is_dir():
            return None
        psi = _read_cgroup_psi(cg_dir / "memory.pressure")
        if psi is None:
            return None
        ram_bytes = _read_int(cg_dir / "memory.current")
        swap_bytes = _read_int(cg_dir / "memory.swap.current")
        some_avg10, some_avg60, full_avg60 = psi
        io_psi = _read_cgroup_psi(cg_dir / "io.pressure")
        stat = _read_cgroup_kv(cg_dir / "memory.stat")
        events_local = _read_cgroup_events_local(cg_dir)
        psi_full_total = _read_cgroup_psi_full_total_us(cg_dir / "memory.pressure")
        mib = 1024.0 * 1024.0
        return PoolMemoryPressure(
            ram_mb=round(ram_bytes / mib, 2),
            swap_mb=round(swap_bytes / mib, 2),
            psi_some_avg10=some_avg10,
            psi_some_avg60=some_avg60,
            psi_full_avg60=full_avg60,
            io_full_avg60=io_psi[2] if io_psi is not None else 0.0,
            anon_mb=round(stat["anon"] / mib, 2) if "anon" in stat else None,
            file_mb=round(stat["file"] / mib, 2) if "file" in stat else None,
            inactive_file_mb=round(stat["inactive_file"] / mib, 2) if "inactive_file" in stat else None,
            pswpin=stat.get("pswpin"),
            pswpout=stat.get("pswpout"),
            refault_anon=stat.get("workingset_refault_anon"),
            refault_file=stat.get("workingset_refault_file"),
            psi_full_total_us=psi_full_total,
            events_local=events_local,
        )

    def build_command(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        limits: ResourceLimits,
        readonly_paths: list[Path],
        readwrite_paths: list[Path],
        unit_name: str | None = None,
        cpus_override: float | None = None,
        memory_mb_override: int | None = None,
        scratch_mb: int = 0,
        runtime_max_s: int = 0,
    ) -> tuple[list[str], str | None]:
        if self.mode != "systemd" or platform.system() != "Linux":
            return cmd, None
        unit = unit_name or f"gbci-job-{uuid.uuid4().hex[:12]}"
        cpus = cpus_override if cpus_override is not None else limits.cpus
        mem_mb = max(256, int(memory_mb_override)) if memory_mb_override is not None else limits.memory_mb
        cpu_quota = max(25, int(cpus * 100))
        fsize_bytes = limits.fsize_mb * 1024 * 1024
        swap_prop = f"--property=MemorySwapMax={self.sandbox_swap_mb}M" if self.sandbox_swap_mb > 0 else "--property=MemorySwapMax=0"
        wrapped = [
            "systemd-run",
            f"--unit={unit}",
            "--pipe",
            "--wait",
            "--quiet",
            f"--working-directory={cwd}",
            "--property=MemoryAccounting=yes",
            f"--property=CPUQuota={cpu_quota}%",
            f"--property=MemoryMax={mem_mb}M",
            swap_prop,
            "--property=TasksMax=4096",
            f"--property=LimitFSIZE={fsize_bytes}",
            f"--property=LimitSTACK={DEFAULT_STACK_LIMIT_BYTES}",
            "--property=LimitCORE=0",
            "--property=PrivateNetwork=yes",
            f"--property=PrivateTmp={'no' if scratch_mb else 'yes'}",
            "--property=ProtectSystem=strict",
            "--property=NoNewPrivileges=yes",
        ]
        if scratch_mb:
            wrapped += [
                f"--property=TemporaryFileSystem=/tmp:size={scratch_mb}M,mode=1777",
                "--property=InaccessiblePaths=/var/tmp",
                "--property=Nice=10",
            ]
        if self.background:
            wrapped += [
                "--property=Nice=19", "--property=CPUWeight=10",
                "--property=IOWeight=10", "--property=IOSchedulingClass=idle",
            ]
        if runtime_max_s:
            wrapped += [f"--property=RuntimeMaxSec={runtime_max_s}", "--property=TimeoutStopSec=5"]
        target_slice = self.effective_slice
        if target_slice:
            wrapped.insert(2, f"--slice={target_slice}")
        if self.sandbox_user:
            wrapped.append(f"--uid={self.sandbox_user}")
        env_keys = (*FORWARDED_ENV_KEYS, "LECK_KERNEL", "LEAN_SYSROOT") if scratch_mb else FORWARDED_ENV_KEYS
        for key in env_keys:
            val = env.get(key)
            if val:
                wrapped.append(f"--setenv={key}={val}")
        seen_ro: set[str] = set()
        for ro in readonly_paths:
            s = str(ro)
            if ro.exists() and s not in seen_ro:
                seen_ro.add(s)
                wrapped.append(f"--property=ReadOnlyPaths={s}")
        seen_rw: set[str] = set()
        for rw in readwrite_paths:
            s = str(rw)
            if s not in seen_rw:
                seen_rw.add(s)
                wrapped.append(f"--property=ReadWritePaths={s}")
        wrapped.append("--")
        wrapped.extend(cmd)
        return wrapped, unit

    async def run(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        limits: ResourceLimits,
        timeout_s: float,
        readonly_paths: list[Path] | None = None,
        readwrite_paths: list[Path] | None = None,
        cancel_event: asyncio.Event | None = None,
        cpus_override: float | None = None,
        memory_mb_override: int | None = None,
        deadline_fn: Callable[[], float] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
        on_stderr_line: Callable[[str], None] | None = None,
        scratch_mb: int = 0,
        runtime_max_s: int = 0,
        capture_limit: int = 0,
    ) -> ExecResult:
        observe_cpu = sandbox_cpu_observer.get()
        await asyncio.to_thread(self.ensure_pool_limits, limits)
        if cancel_event is not None and cancel_event.is_set():
            return ExecResult(-1, "", "", 0.0, 0.0, cancelled=True)
        full_cmd, unit = self.build_command(
            cmd,
            cwd=cwd,
            env=env,
            limits=limits,
            readonly_paths=readonly_paths or [],
            readwrite_paths=(readwrite_paths or []) if scratch_mb else (readwrite_paths or [cwd]),
            cpus_override=cpus_override,
            memory_mb_override=memory_mb_override,
            scratch_mb=scratch_mb,
            runtime_max_s=runtime_max_s,
        )
        t0 = time.monotonic()
        parent_slice_cg = _slice_cgroup_dir(self.effective_slice or "system.slice") if unit else None
        parent_oom_before = _read_cgroup_oom_count(parent_slice_cg / "memory.events") if parent_slice_cg else 0
        proc = await asyncio.create_subprocess_exec(
            *full_cmd,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        peak_total_bytes = 0
        peak_ram_bytes = 0
        peak_swap_bytes = 0
        peak_anon_bytes: int | None = None
        peak_file_bytes: int | None = None
        first_cg_tel: CgroupMemoryTelemetry | None = None
        last_cg_tel: CgroupMemoryTelemetry | None = None
        oom_detected = False
        timed_out = False
        cancelled = False
        cgroup_dir = (parent_slice_cg / f"{unit}.service") if (unit and parent_slice_cg is not None) else None
        run_key = unit or f"proc-{proc.pid}-{uuid.uuid4().hex[:6]}"
        live_stats = _LiveSandboxStats()
        self._active_sandboxes[run_key] = live_stats

        observed_cpu_us: int | None = None

        def sample_cpu(cpu_stat: Path) -> int | None:
            nonlocal observed_cpu_us
            usage_us = _read_cgroup_cpu_usec(cpu_stat)
            if usage_us is not None and (observed_cpu_us is None or usage_us > observed_cpu_us):
                observed_cpu_us = usage_us
            return usage_us

        async def monitor_proc() -> None:
            nonlocal peak_total_bytes, peak_ram_bytes, peak_swap_bytes, peak_anon_bytes, peak_file_bytes, first_cg_tel, last_cg_tel, oom_detected, timed_out, cancelled
            deadline = t0 + timeout_s
            prev_cpu_us: int | None = None
            prev_cpu_ts: float | None = None
            prev_proc_cpu_s: float | None = None
            while proc.returncode is None:
                now_mono = time.monotonic()
                if cgroup_dir is not None:
                    # Read exact kernel cgroup v2 RAM + ZRAM swap & CPU accounting
                    cg_ram_peak = _read_int(cgroup_dir / "memory.peak")
                    cg_ram_cur = _read_int(cgroup_dir / "memory.current")
                    cg_swap_peak = _read_int(cgroup_dir / "memory.swap.peak")
                    cg_swap_cur = _read_int(cgroup_dir / "memory.swap.current")
                    best_ram = max(cg_ram_peak, cg_ram_cur)
                    best_swap = max(cg_swap_peak, cg_swap_cur)
                    cur_total = cg_ram_cur + cg_swap_cur
                    if best_ram > peak_ram_bytes:
                        peak_ram_bytes = best_ram
                    if best_swap > peak_swap_bytes:
                        peak_swap_bytes = best_swap
                    best_total = max(cur_total, best_ram, best_swap)
                    if best_total > peak_total_bytes:
                        peak_total_bytes = best_total
                    live_stats.cur_mem_bytes = cur_total
                    live_stats.cur_ram_bytes = cg_ram_cur
                    live_stats.cur_swap_bytes = cg_swap_cur
                    live_stats.peak_mem_bytes = peak_total_bytes

                    usage_us = sample_cpu(cgroup_dir / "cpu.stat")
                    if usage_us is not None:
                        if prev_cpu_us is not None and prev_cpu_ts is not None:
                            dt = now_mono - prev_cpu_ts
                            if dt > 0.01:
                                live_stats.cpu_cores = max(0.0, (usage_us - prev_cpu_us) / (dt * 1_000_000.0))
                        prev_cpu_us = usage_us
                        prev_cpu_ts = now_mono

                    if _check_cgroup_oom(cgroup_dir / "memory.events"):
                        oom_detected = True
                    tel = read_cgroup_memory_telemetry(
                        cgroup_dir,
                        scope="sandbox",
                        reused=False,
                        prev=first_cg_tel,
                        sampled_peak_bytes=peak_ram_bytes,
                    )
                    if tel is not None:
                        if first_cg_tel is None:
                            first_cg_tel = tel
                        last_cg_tel = tel
                        if tel.anon_bytes is not None and (peak_anon_bytes is None or tel.anon_bytes > peak_anon_bytes):
                            peak_anon_bytes = tel.anon_bytes
                        if tel.file_bytes is not None and (peak_file_bytes is None or tel.file_bytes > peak_file_bytes):
                            peak_file_bytes = tel.file_bytes
                else:
                    try:
                        p = psutil.Process(proc.pid)
                        rss = p.memory_info().rss
                        ct = p.cpu_times()
                        cpu_s = ct.user + ct.system
                        for child in p.children(recursive=True):
                            try:
                                rss += child.memory_info().rss
                                cct = child.cpu_times()
                                cpu_s += cct.user + cct.system
                            except psutil.Error:
                                pass
                        if rss > peak_ram_bytes:
                            peak_ram_bytes = rss
                        if rss > peak_total_bytes:
                            peak_total_bytes = rss
                        live_stats.cur_mem_bytes = rss
                        live_stats.cur_ram_bytes = rss
                        live_stats.cur_swap_bytes = 0
                        live_stats.peak_mem_bytes = peak_total_bytes
                        if prev_proc_cpu_s is not None and prev_cpu_ts is not None:
                            dt = now_mono - prev_cpu_ts
                            if dt > 0.01:
                                live_stats.cpu_cores = max(0.0, (cpu_s - prev_proc_cpu_s) / dt)
                        prev_proc_cpu_s = cpu_s
                        prev_cpu_ts = now_mono
                    except psutil.Error:
                        pass

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    await asyncio.to_thread(_terminate, proc.pid, unit)
                    return
                cur_deadline = deadline_fn() if deadline_fn is not None else deadline
                if now_mono >= cur_deadline:
                    timed_out = True
                    await asyncio.to_thread(_terminate, proc.pid, unit)
                    return
                await asyncio.sleep(0.15)

        async def _drain_stream(
            stream: asyncio.StreamReader | None,
            on_line: Callable[[str], None] | None,
        ) -> bytes:
            if stream is None:
                return b""
            chunks: list[bytes] = []
            pending = bytearray()
            captured = 0
            while True:
                data = await stream.read(65536)
                if not data:
                    break
                kept = data[:max(0, capture_limit + 1 - captured)] if capture_limit else data
                if kept:
                    chunks.append(kept)
                    captured += len(kept)
                if on_line is not None:
                    pending.extend(data)
                    while True:
                        nl = pending.find(b"\n")
                        if nl < 0:
                            break
                        raw_line = bytes(pending[:nl])
                        del pending[: nl + 1]
                        if raw_line.endswith(b"\r"):
                            raw_line = raw_line[:-1]
                        try:
                            on_line(raw_line.decode("utf-8", errors="replace"))
                        except Exception:
                            LOG.debug("Sandbox stream callback error", exc_info=True)
            if on_line is not None and pending:
                raw_line = bytes(pending[:-1] if pending.endswith(b"\r") else pending)
                try:
                    on_line(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    LOG.debug("Sandbox stream callback error", exc_info=True)
            return b"".join(chunks)

        mon = asyncio.create_task(monitor_proc())
        try:
            if not capture_limit and on_stdout_line is None and on_stderr_line is None:
                out_b, err_b = await proc.communicate()
            else:
                out_b, err_b, _ = await asyncio.gather(
                    _drain_stream(proc.stdout, on_stdout_line),
                    _drain_stream(proc.stderr, on_stderr_line),
                    proc.wait(),
                )
        except asyncio.CancelledError:
            if proc.returncode is None:
                await asyncio.to_thread(_terminate, proc.pid, unit)
                await proc.communicate()
            raise
        finally:
            self._active_sandboxes.pop(run_key, None)
            mon.cancel()
            if observe_cpu is not None and cgroup_dir is not None:
                sample_cpu(cgroup_dir / "cpu.stat")
                if observed_cpu_us is not None:
                    observe_cpu(observed_cpu_us)
            try:
                await mon
            except asyncio.CancelledError:
                pass

        rc = proc.returncode if proc.returncode is not None else -1
        wall_s = round(time.monotonic() - t0, 3)

        systemd_result = ""
        killed_signal: int | None = None
        killed_signal_name = ""
        if unit and (rc != 0 or timed_out or cancelled):
            systemd_result, killed_signal = await asyncio.to_thread(_inspect_and_cleanup_systemd_unit, unit)
        elif not unit and rc != 0:
            if rc < 0:
                killed_signal = -rc
            elif 128 < rc < 165:
                killed_signal = rc - 128
        if killed_signal is not None and killed_signal > 0:
            killed_signal_name = signal_name(killed_signal)
        else:
            killed_signal = None

        stdout_text = out_b.decode("utf-8", errors="replace")
        stderr_text = err_b.decode("utf-8", errors="replace")
        systemd_launch_err = (
            bool(unit)
            and rc != 0
            and not timed_out
            and not cancelled
            and killed_signal is None
            and (SYSTEMD_EXEC_EXIT_MIN <= rc <= SYSTEMD_EXEC_EXIT_MAX or _has_systemd_launch_stderr(stderr_text))
        )
        non_kill_signal = killed_signal is not None and killed_signal != SIG_KILL and systemd_result != "oom-kill"
        parent_oom = (
            parent_slice_cg is not None
            and rc != 0
            and not non_kill_signal
            and not systemd_launch_err
            and _read_cgroup_oom_count(parent_slice_cg / "memory.events") > parent_oom_before
        )
        if cgroup_dir is not None and cgroup_dir.is_dir():
            final_tel = read_cgroup_memory_telemetry(
                cgroup_dir,
                scope="sandbox",
                reused=False,
                prev=first_cg_tel,
                sampled_peak_bytes=peak_ram_bytes,
            )
            if final_tel is not None:
                last_cg_tel = final_tel
        confirmed_oom = (oom_detected or parent_oom or systemd_result == "oom-kill") and not timed_out and not cancelled
        if oom_detected:
            oom_evidence = "cgroup_memory_events"
        elif systemd_result == "oom-kill":
            oom_evidence = "systemd_oom_kill"
        elif parent_oom:
            oom_evidence = "parent_slice_memory_events"
        elif (killed_signal == SIG_KILL or rc in (137, -9)) and not timed_out and not cancelled:
            oom_evidence = "sigkill_unconfirmed"
        else:
            oom_evidence = ""
        oom = (
            confirmed_oom
            or killed_signal == SIG_KILL
            or rc in (137, -9)
        ) and not timed_out and not cancelled
        mib = 1024.0 * 1024.0
        return ExecResult(
            returncode=rc,
            stdout=stdout_text,
            stderr=stderr_text,
            wall_s=wall_s,
            peak_mem_mb=round(peak_total_bytes / mib, 2),
            peak_ram_mb=round(peak_ram_bytes / mib, 2),
            peak_swap_mb=round(peak_swap_bytes / mib, 2),
            timed_out=timed_out,
            oom_killed=oom,
            cancelled=cancelled,
            killed_signal=killed_signal,
            killed_signal_name=killed_signal_name,
            systemd_result=systemd_result,
            fsize_limit_mb=int(limits.fsize_mb),
            launch_failed=systemd_launch_err and not oom,
            confirmed_oom=confirmed_oom,
            oom_evidence=oom_evidence,
            peak_anon_mb=round(peak_anon_bytes / mib, 2) if peak_anon_bytes is not None else None,
            peak_file_mb=round(peak_file_bytes / mib, 2) if peak_file_bytes is not None else None,
            pswpin_delta=last_cg_tel.pswpin if last_cg_tel is not None else None,
            pswpout_delta=last_cg_tel.pswpout if last_cg_tel is not None else None,
            refault_anon_delta=last_cg_tel.refault_anon if last_cg_tel is not None else None,
            refault_file_delta=last_cg_tel.refault_file if last_cg_tel is not None else None,
            psi_full_delta_us=last_cg_tel.psi_full_delta_us if last_cg_tel is not None else None,
            memory_events_delta=dict(last_cg_tel.events_delta) if (last_cg_tel and last_cg_tel.events_delta is not None) else None,
            cpu_usage_usec=observed_cpu_us,
            telemetry=last_cg_tel,
        )


def _slice_cgroup_dir(slice_name: str) -> Path:
    """Resolve systemd dash-nested slice names (e.g. goldbach-ci-workers.slice) to cgroup v2 directory."""
    clean = slice_name.strip() or "system.slice"
    base = clean[:-6] if clean.endswith(".slice") else clean
    cur = Path("/sys/fs/cgroup")
    prefix: list[str] = []
    for part in base.split("-"):
        if not part:
            continue
        prefix.append(part)
        cur = cur / f"{'-'.join(prefix)}.slice"
    return cur


def _read_int(path: Path) -> int:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return 0


def _read_cgroup_cpu_usec(path: Path) -> int | None:
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "usage_usec":
                usage_us = int(parts[1])
                return usage_us if usage_us >= 0 else None
    except (OSError, ValueError):
        pass
    return None


def _read_cgroup_oom_count(path: Path) -> int:
    total = 0
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in ("oom_kill", "oom_group_kill"):
                total += int(parts[1])
    except (OSError, ValueError):
        pass
    return total


def _check_cgroup_oom(path: Path) -> bool:
    return _read_cgroup_oom_count(path) > 0


def _parse_cgroup_psi(text: str) -> tuple[float, float, float] | None:
    """Parse Linux cgroup v2 `memory.pressure` text -> `(some_avg10, some_avg60, full_avg60)`.

    Expected format:
        some avg10=0.00 avg60=18.42 avg300=12.30 total=3930631987
        full avg10=0.00 avg60=14.10 avg300=12.30 total=3930049389
    """
    some_avg10: float | None = None
    some_avg60: float | None = None
    full_avg60: float = 0.0
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        kind = parts[0]
        if kind not in ("some", "full"):
            continue
        vals: dict[str, float] = {}
        for tok in parts[1:]:
            if "=" not in tok:
                continue
            k, v = tok.split("=", 1)
            if k in ("avg10", "avg60"):
                try:
                    vals[k] = float(v)
                except ValueError:
                    pass
        if kind == "some":
            if "avg10" in vals:
                some_avg10 = vals["avg10"]
            if "avg60" in vals:
                some_avg60 = vals["avg60"]
        elif kind == "full" and "avg60" in vals:
            full_avg60 = vals["avg60"]
    if some_avg60 is None:
        return None
    return (some_avg10 if some_avg10 is not None else 0.0, some_avg60, full_avg60)


def _read_cgroup_psi(path: Path) -> tuple[float, float, float] | None:
    try:
        return _parse_cgroup_psi(path.read_text(encoding="ascii"))
    except OSError:
        return None


def _parse_systemd_show_props(output: str) -> tuple[str, int | None]:
    """Parse `systemctl show -p Result -p ExecMainCode -p ExecMainStatus` output.

    Returns `(systemd_result, killed_signal)`. In Linux waitid/siginfo_t:
    ExecMainCode == 2 (CLD_KILLED) or 3 (CLD_DUMPED) means ExecMainStatus is the POSIX signal number.
    """
    props: dict[str, str] = {}
    for line in (output or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    result = props.get("Result", "")
    killed_sig: int | None = None
    try:
        code = int(props.get("ExecMainCode", "0") or "0")
        status = int(props.get("ExecMainStatus", "0") or "0")
        if code in (2, 3) and status > 0:
            killed_sig = status
    except ValueError:
        pass
    return result, killed_sig


def _inspect_and_cleanup_systemd_unit(unit: str) -> tuple[str, int | None]:
    """Read final Result/signal from a failed transient systemd unit, then reset-failed to unload it."""
    service = f"{unit}.service"
    result = ""
    killed_sig: int | None = None
    try:
        proc = subprocess.run(
            ["systemctl", "show", service, "-p", "Result", "-p", "ExecMainCode", "-p", "ExecMainStatus"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            result, killed_sig = _parse_systemd_show_props(proc.stdout)
    except Exception:
        pass
    finally:
        try:
            subprocess.run(
                ["systemctl", "reset-failed", service],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
    return result, killed_sig


def _terminate(pid: int, unit: str | None) -> None:
    if unit:
        try:
            subprocess.run(
                ["systemctl", "kill", "-s", "SIGKILL", f"{unit}.service"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
    try:
        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for ch in children:
            try:
                ch.kill()
            except psutil.Error:
                pass
        parent.kill()
    except psutil.Error:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


_EVENT_LOCAL_KEYS = ("max", "oom", "oom_kill", "oom_group_kill")
_STAT_WANT_KEYS = (
    "anon",
    "file",
    "inactive_file",
    "pswpin",
    "pswpout",
    "workingset_refault_anon",
    "workingset_refault_file",
    "pgmajfault",
)


def _read_optional_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="ascii").strip()
        if not raw or raw == "max":
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def _read_cgroup_kv(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    out[parts[0]] = int(parts[1])
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def _read_cgroup_events_local(cg_dir: Path) -> dict[str, int] | None:
    ev_path = cg_dir / "memory.events.local"
    if not ev_path.is_file():
        return None
    kv = _read_cgroup_kv(ev_path)
    if not kv:
        return None
    return {k: kv[k] for k in _EVENT_LOCAL_KEYS if k in kv}


def _read_cgroup_psi_full_total_us(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="ascii")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.strip().split()
        if parts and parts[0] == "full":
            for tok in parts[1:]:
                if tok.startswith("total="):
                    try:
                        return int(tok.split("=", 1)[1])
                    except ValueError:
                        return None
    return None


def _safe_counter_delta(cur: int | None, prev: int | None) -> int | None:
    if cur is None or prev is None:
        return None
    return cur - prev if cur >= prev else None


def read_cgroup_memory_telemetry(
    cg_dir: Path,
    *,
    scope: str = "sandbox",
    phase: str = "",
    reused: bool = False,
    prev: CgroupMemoryTelemetry | None = None,
    sampled_peak_bytes: int | None = None,
) -> CgroupMemoryTelemetry | None:
    """Read structured cgroup v2 residency, swap, event, and PSI telemetry from `cg_dir`.

    Never falls back to host-wide counters; missing or unreadable fields remain `None`
    and are recorded in `unavailable_fields`. Returns `None` if `cg_dir` does not exist.
    """
    if not cg_dir.is_dir():
        return None
    now = time.monotonic()
    unavail: list[str] = []

    cur_b = _read_optional_int(cg_dir / "memory.current")
    if cur_b is None:
        unavail.append("memory.current")
    peak_b = _read_optional_int(cg_dir / "memory.peak")
    if peak_b is None:
        unavail.append("memory.peak")
    swap_cur_b = _read_optional_int(cg_dir / "memory.swap.current")
    if swap_cur_b is None:
        unavail.append("memory.swap.current")
    swap_peak_b = _read_optional_int(cg_dir / "memory.swap.peak")
    if swap_peak_b is None:
        unavail.append("memory.swap.peak")

    stat = _read_cgroup_kv(cg_dir / "memory.stat")
    if not stat:
        unavail.append("memory.stat")
    else:
        for k in _STAT_WANT_KEYS:
            if k not in stat:
                unavail.append(f"memory.stat.{k}")
    anon_b = stat.get("anon")
    file_b = stat.get("file")
    inact_file_b = stat.get("inactive_file")
    ws_b = max(0, cur_b - inact_file_b) if (cur_b is not None and inact_file_b is not None) else None

    events_local = _read_cgroup_events_local(cg_dir)
    if events_local is None:
        unavail.append("memory.events.local")
    events_delta: dict[str, int] | None = None
    if events_local is not None:
        if prev is not None and prev.events_local is not None:
            deltas: dict[str, int] = {}
            for k, v in events_local.items():
                d = _safe_counter_delta(v, prev.events_local.get(k))
                if d is not None:
                    deltas[k] = d
            events_delta = deltas
        elif not reused:
            events_delta = dict(events_local)

    psi = _read_cgroup_psi(cg_dir / "memory.pressure")
    psi_full_total = _read_cgroup_psi_full_total_us(cg_dir / "memory.pressure")
    if psi is None and psi_full_total is None:
        unavail.append("memory.pressure")
    psi_full_delta = (
        _safe_counter_delta(psi_full_total, prev.psi_full_total_us)
        if prev is not None
        else (psi_full_total if not reused else None)
    )

    window_s = round(max(0.0, now - prev.monotonic_ts), 3) if prev is not None else None
    eff_sampled_peak = sampled_peak_bytes if sampled_peak_bytes is not None else cur_b
    peak_is_hist = bool(reused and peak_b is not None and eff_sampled_peak is not None and peak_b > eff_sampled_peak)

    return CgroupMemoryTelemetry(
        scope=scope,
        phase=phase,
        monotonic_ts=now,
        window_s=window_s,
        reused=reused,
        current_bytes=cur_b,
        peak_bytes=peak_b,
        sampled_peak_bytes=eff_sampled_peak,
        peak_is_historical=peak_is_hist,
        swap_current_bytes=swap_cur_b,
        swap_peak_bytes=swap_peak_b,
        anon_bytes=anon_b,
        file_bytes=file_b,
        inactive_file_bytes=inact_file_b,
        working_set_bytes=ws_b,
        pswpin=stat.get("pswpin"),
        pswpout=stat.get("pswpout"),
        refault_anon=stat.get("workingset_refault_anon"),
        refault_file=stat.get("workingset_refault_file"),
        pgmajfault=stat.get("pgmajfault"),
        events_local=events_local,
        events_delta=events_delta,
        psi_some_avg10=psi[0] if psi is not None else None,
        psi_some_avg60=psi[1] if psi is not None else None,
        psi_full_avg60=psi[2] if psi is not None else None,
        psi_full_total_us=psi_full_total,
        psi_full_delta_us=psi_full_delta,
        unavailable_fields=tuple(unavail),
    )


def classify_exec_failure(res: ExecResult, *, phase: str = "compiling") -> tuple[str, str]:
    """Classify a non-zero ExecResult into `(failure_category, evidence)` without mislabeling raw SIGKILL."""
    if res.cancelled:
        return ("cancelled", "cancel_event")
    if res.timed_out:
        return ("wall_timeout", f"{phase}_wall_timeout")
    combined = f"{res.stderr or ''}\n{res.stdout or ''}"
    if "lean::memory_exception" in combined or "excessive memory consumption detected" in combined:
        return ("lean_mem_limit", "lean_memory_exception")
    if "maximum number of heartbeats" in combined or "deterministic) timeout at" in combined:
        return ("heartbeat_exhausted", "lean_max_heartbeats")
    if res.confirmed_oom:
        return ("cgroup_oom", res.oom_evidence or "cgroup_oom_confirmed")
    if res.launch_failed:
        return ("sandbox_launch_failed", f"rc={res.returncode}")
    if res.killed_signal == SIG_KILL or res.returncode in (137, -9):
        return ("unknown_termination", "sigkill_without_cgroup_oom_evidence")
    if res.killed_signal is not None:
        return ("unknown_termination", f"signal={res.killed_signal_name or res.killed_signal}")
    return ("compile_error" if phase != "replaying" else "replay_failed", f"exit={res.returncode}")
