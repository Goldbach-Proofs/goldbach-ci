"""Claim, compile and publish background modules using spare host resources."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import httpx2
import psutil

from ..shared.baseline import LEAN_COMMIT
from ..shared.project_build import (
    BUILD_ARTIFACT_SUFFIXES,
    MAX_MODULE_SECONDS,
    WORKER_PROJECTS,
    ProjectClaim,
    ProjectDependency,
    ProjectLease,
    ProjectResult,
    module_path,
    read_module_artifact,
)
from .compiler import _extract_lean_error_diag
from .leck_bundle import discover_base_olean_dirs
from .sandbox import (
    SandboxRunner,
    _read_cgroup_cpu_usec,
    _slice_cgroup_dir,
    format_exec_failure,
    is_sandbox_launch_failure,
)

if TYPE_CHECKING:
    from .agent import WorkerAgent

LOG = logging.getLogger(__name__)
MIB = 1024 * 1024


class IdleCPUCapacity:
    def __init__(self, cgroup: Path, host_cpus: int, worker_cpus: int) -> None:
        self.cgroup = cgroup
        self.host_cpus = host_cpus
        self.worker_cpus = worker_cpus
        self.previous: tuple[float, int, float, float] | None = None

    def sample(self, now: float) -> tuple[float, int]:
        times = psutil.cpu_times()
        # Linux reports guest CPU as part of user/nice time as well.
        total = sum(times) - times.guest - times.guest_nice
        idle = times.idle + times.iowait
        usage = _read_cgroup_cpu_usec(self.cgroup / "cpu.stat")
        previous = self.previous
        self.previous = (now, usage, total, idle) if usage is not None else None
        if usage is None or previous is None or usage < previous[1] or now <= previous[0] or total <= previous[2]:
            return 100.0, 0
        busy_fraction = 1 - max(0.0, idle - previous[3]) / (total - previous[2])
        background_cores = (usage - previous[1]) / ((now - previous[0]) * 1_000_000)
        foreground_cores = max(0.0, busy_fraction * self.host_cpus - background_cores)
        foreground_pct = 100 * foreground_cores / self.host_cpus
        return foreground_pct, max(0, self.worker_cpus - math.floor(foreground_cores))

    @staticmethod
    def _working_set(path: Path) -> int:
        current = int((path / "memory.current").read_text())
        stats = dict(line.split() for line in (path / "memory.stat").read_text().splitlines())
        return max(0, current - int(stats.get("inactive_file", "0")))

    def memory_budget_mb(self, available_mb: int) -> int:
        # Keep reservations below the shared CI slice's limits as well as host RAM.
        try:
            background = self._working_set(self.cgroup)
            budget = available_mb + background // MIB
            for path in self.cgroup.parents:
                if path == Path("/sys/fs/cgroup"):
                    break
                limits = [(path / name).read_text().strip() for name in ("memory.high", "memory.max")]
                limit = min((int(value) for value in limits if value != "max"), default=None)
                if limit is not None:
                    foreground = max(0, self._working_set(path) - background)
                    budget = min(budget, max(0, (limit - foreground) // MIB))
            return budget
        except (OSError, ValueError):
            return 0


def pack_module(out: Path, target: Path) -> None:
    with tarfile.open(target, "w") as archive:
        for suffix in BUILD_ARTIFACT_SUFFIXES:
            artifact = out.with_suffix(suffix)
            if artifact.is_file():
                archive.add(artifact, arcname=suffix, recursive=False)


class BackgroundBuilder:
    def __init__(self, agent: WorkerAgent) -> None:
        self.agent = agent
        self.client = agent._client
        self.cfg = agent.cfg
        self.headers = agent._auth_headers()
        self.baseline = self.cfg.background_build_baseline
        self.root = agent.work_dir / ("background-" + hashlib.sha256(agent._worker_id.encode()).hexdigest()[:16])
        self.sandbox = SandboxRunner(
            mode=self.cfg.sandbox, sandbox_user=self.cfg.sandbox_user, sandbox_slice=self.cfg.sandbox_slice,
            background=True,
        )
        self.locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()
        self.active: dict[str, int] = {}
        self.base_dirs = discover_base_olean_dirs(agent.base_dir)
        self.cpu_pct = 100.0
        self.idle_cpu_slots: int | None = None
        self.capacity: IdleCPUCapacity | None = None
        self.sampled_at = time.monotonic()
        psutil.cpu_percent()
        self.lanes = min(self.cfg.background_build_slots, max(1, int(self.cfg.max_cpus or 64)))

    def _check_baseline(self) -> None:
        marker = self.agent.base_dir / "BASELINE_IDENTITY"
        if not self.baseline or marker.read_text(encoding="ascii").strip() != self.baseline:
            raise ValueError("background build requires an immutable base with matching BASELINE_IDENTITY")

    async def run(self) -> None:
        if self.cfg.sandbox != "systemd" or not self.cfg.sandbox_user or not self.cfg.sandbox_slice:
            raise ValueError("background build requires a non-root systemd sandbox and host slice")
        import fcntl
        import pwd

        user = self.cfg.sandbox_user
        if (pwd.getpwuid(int(user)) if user.isdecimal() else pwd.getpwnam(user)).pw_uid == 0:
            raise ValueError("background build cannot run as root")
        if self.cfg.background_build_use_idle_cpus:
            cgroup = _slice_cgroup_dir(self.sandbox.effective_slice)
            if (cgroup / "cpu.idle").read_text().strip() != "1":
                raise ValueError("elastic background build requires an idle CPU slice")
            host_cpus = psutil.cpu_count() or 1
            self.capacity = IdleCPUCapacity(cgroup, host_cpus, os.process_cpu_count() or host_cpus)
        self._check_baseline()
        if not self.base_dirs:
            raise ValueError("background build has no installed Lean artifact directories")
        lean_commit = await asyncio.to_thread(
            subprocess.check_output, [self.cfg.lean_bin, "--githash"], text=True, timeout=10,
        )
        if lean_commit.strip() != LEAN_COMMIT:
            raise ValueError("background build Lean binary differs from the pinned compiler")
        self.root.mkdir(mode=0o755, parents=True, exist_ok=True)
        with (self.root / ".worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            await self._run_lanes()

    async def _run_lanes(self) -> None:
        # Previous processes may have left ephemeral lease directories on abrupt
        # shutdown. Dependency caches remain available for the next assignment.
        for build in self.root.iterdir():
            if build.is_dir():
                for lease in build.glob("lease-*"):
                    await asyncio.to_thread(shutil.rmtree, lease)
                cache = build / "cache"
                if cache.is_dir():
                    for partial in cache.glob("artifact-*"):
                        await asyncio.to_thread(shutil.rmtree, partial)
        async with asyncio.TaskGroup() as group:
            group.create_task(self._cleanup_loop())
            running: set[asyncio.Task[None]] = set()
            while not self.agent._stop.is_set():
                if len(running) < self.lanes and not self.agent._drain:
                    try:
                        claimed = await self._claim()
                        if claimed is not None:
                            task = group.create_task(self._execute_claim(*claimed))
                            running.add(task)
                            task.add_done_callback(running.discard)
                            continue
                    except (OSError, ValueError, httpx2.HTTPError) as exc:
                        LOG.warning("Background build poll failed: %s", exc)
                await self.agent._sleep(2)

    async def _claim(self) -> tuple[ProjectLease, float] | None:
        self._check_baseline()
        if shutil.disk_usage(self.root).free < self.cfg.min_free_disk_gb * 1024**3:
            return None
        now = time.monotonic()
        if now - self.sampled_at >= 1:
            self.sampled_at = now
            if self.capacity is None:
                self.cpu_pct = psutil.cpu_percent()
            else:
                self.cpu_pct, self.idle_cpu_slots = self.capacity.sample(now)
        if self.idle_cpu_slots == 0:
            return None
        memory = psutil.virtual_memory()
        available_mb = memory.available // MIB
        claim = ProjectClaim(
            baseline=self.baseline, cpu_pct=self.cpu_pct, available_memory_mb=available_mb,
            max_memory_mb=self.cfg.max_memory_mb or memory.total // MIB, lanes=self.lanes,
            idle_cpu_slots=self.idle_cpu_slots,
            total_budget_mb=self.capacity.memory_budget_mb(available_mb) if self.capacity is not None else None,
        )
        sent_at = time.monotonic()
        response = await self.client.post(
            f"{WORKER_PROJECTS}/claim", headers=self.headers, json=claim.model_dump(exclude_none=True), timeout=10,
        )
        if response.status_code == 204:
            return None
        response.raise_for_status()
        return ProjectLease.model_validate(response.json()), sent_at

    async def _execute_claim(self, lease: ProjectLease, sent_at: float) -> None:
        try:
            await self.execute(lease, sent_at)
        except Exception as exc:
            LOG.warning("Background module %s execution failed: %s", lease.module, exc)

    async def _cleanup_loop(self) -> None:
        while not self.agent._stop.is_set():
            try:
                response = await self.client.get(f"{WORKER_PROJECTS}/purges", headers=self.headers, timeout=10)
                response.raise_for_status()
                for build in response.json()["ids"]:
                    if self.active.get(build):
                        continue
                    path = self.root / build
                    if path.exists():
                        await asyncio.to_thread(shutil.rmtree, path)
                    ack = await self.client.post(f"{WORKER_PROJECTS}/purges/{build}", headers=self.headers, timeout=10)
                    ack.raise_for_status()
            except Exception as exc:
                LOG.warning("Background build cleanup failed: %s", exc)
            await self.agent._sleep(5)

    async def _renew(
        self, lease: ProjectLease, headers: dict[str, str], cancel: asyncio.Event, started: float,
    ) -> None:
        interval = min(10, lease.ttl_seconds / 5)
        deadline = started + lease.ttl_seconds
        while True:
            if time.monotonic() + interval + 10 >= deadline:
                cancel.set()
                return
            await asyncio.sleep(interval)
            sent_at = time.monotonic()
            try:
                response = await self.client.post(
                    f"{WORKER_PROJECTS}/renew", headers=headers, timeout=5,
                )
                if response.status_code in {401, 403, 409}:
                    cancel.set()
                    return
                response.raise_for_status()
                deadline = sent_at + lease.ttl_seconds
            except httpx2.HTTPError:
                continue

    async def execute(self, lease: ProjectLease, started: float) -> None:
        headers = {**self.headers, "X-Project-Lease": lease.token}
        cancel = asyncio.Event()
        self.active[lease.build] = self.active.get(lease.build, 0) + 1
        renew = asyncio.create_task(self._renew(lease, headers, cancel, started))
        hard_seconds = min(MAX_MODULE_SECONDS, lease.limits.compile_timeout_s)
        outcome = "failed"
        diagnostic = ""
        try:
            async with asyncio.timeout_at(started + hard_seconds):
                await self._compile(lease, headers, cancel, started + hard_seconds)
            return
        except TimeoutError:
            diagnostic = f"module exceeded {hard_seconds}s wall-clock budget"
        except CompileFailure as exc:
            diagnostic = str(exc)
        except (httpx2.HTTPError, OSError, ValueError) as exc:
            outcome, diagnostic = "retry", str(exc)
        finally:
            renew.cancel()
            await asyncio.gather(renew, return_exceptions=True)
            count = self.active[lease.build] - 1
            if count:
                self.active[lease.build] = count
            else:
                del self.active[lease.build]
        result = ProjectResult(outcome="cancelled" if cancel.is_set() else outcome, diagnostic=diagnostic[-16384:])
        response = await self.client.post(
            f"{WORKER_PROJECTS}/result", headers=headers, json=result.model_dump(), timeout=10,
        )
        if response.status_code != 409:
            response.raise_for_status()

    async def _compile(
        self, lease: ProjectLease, headers: dict[str, str], cancel: asyncio.Event, deadline: float,
    ) -> None:
        self._check_baseline()
        build = self.root / lease.build
        build.mkdir(mode=0o755, exist_ok=True)
        cache = build / "cache"
        cache.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="lease-", dir=build) as name:
            work = Path(name)
            work.chmod(0o755)
            source_root, dep_root, out_root = (work / name for name in ("sources", "imports", "out"))
            for root in (source_root, dep_root, out_root):
                root.mkdir()
            relative = module_path(lease.module)
            source = (source_root / relative).with_suffix(".lean")
            source.parent.mkdir(parents=True, exist_ok=True)
            await self._download("source", source, lease.source_digest, headers, lease.max_source_bytes)
            for dependency in lease.dependencies:
                if cancel.is_set():
                    raise CompileFailure("background lease cancelled")
                dep = await self._artifact(cache, dependency, headers, lease.max_artifact_bytes)
                target = dep_root / module_path(dependency.module)
                target.parent.mkdir(parents=True, exist_ok=True)
                for artifact in dep.iterdir():
                    os.link(artifact, target.with_suffix(artifact.name))
            if cancel.is_set():
                raise CompileFailure("background lease cancelled")
            out = out_root / relative
            out.parent.mkdir(parents=True, exist_ok=True)
            folder = out.parent
            while folder != work:
                folder.chmod(0o777)
                folder = folder.parent
            seconds = max(0.1, deadline - time.monotonic())
            result = await self.sandbox.run(
                [self.cfg.lean_bin, "-j1", "--tstack=400000", f"--root={source_root}",
                 "-o", str(out.with_suffix(".olean")), str(source)],
                cwd=source_root,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "ELAN_HOME": os.environ.get("ELAN_HOME", ""),
                    "LEAN_PATH": os.pathsep.join(map(str, (dep_root, *self.base_dirs))),
                    "LEAN_NUM_THREADS": "1",
                },
                limits=lease.limits, timeout_s=seconds, runtime_max_s=max(1, int(seconds)),
                readonly_paths=[source_root, dep_root, *self.base_dirs],
                readwrite_paths=[out_root], cancel_event=cancel, capture_limit=16384,
            )
            combined_output = "\n".join(part for part in (result.stderr, result.stdout) if part)
            compile_diagnostic = _extract_lean_error_diag(
                combined_output, result.returncode, limit=16384, res=result,
            )
            if is_sandbox_launch_failure(result, sandbox_mode=self.sandbox.mode):
                raise OSError(compile_diagnostic or format_exec_failure(result, "lean"))
            if result.returncode or cancel.is_set() or not out.with_suffix(".olean").is_file():
                raise CompileFailure(compile_diagnostic or format_exec_failure(result, "lean"))
            self._check_baseline()
            archive = work / "artifact.tar"
            await asyncio.to_thread(pack_module, out, archive)
            size = archive.stat().st_size
            if size > lease.max_artifact_bytes:
                raise CompileFailure("module artifact exceeds the configured size limit")

            async def chunks():
                with archive.open("rb") as stream:
                    while data := await asyncio.to_thread(stream.read, MIB):
                        yield data

            response = await self.client.put(
                f"{WORKER_PROJECTS}/artifact", content=chunks(),
                headers={**headers, "Content-Length": str(size)}, timeout=30,
            )
            response.raise_for_status()

    async def _artifact(
        self, cache: Path, dependency: ProjectDependency, headers: dict[str, str], max_bytes: int,
    ) -> Path:
        destination = cache / dependency.digest
        lock = self.locks.setdefault(destination, asyncio.Lock())
        async with lock:
            if destination.is_dir():
                return destination
            with tempfile.TemporaryDirectory(prefix="artifact-", dir=cache) as name:
                archive = Path(name) / "module.tar"
                parts = Path(name) / "parts"
                parts.mkdir()
                await self._download(f"artifacts/{dependency.module}", archive, dependency.digest, headers, max_bytes)
                await asyncio.to_thread(read_module_artifact, archive, parts)
                parts.replace(destination)
        return destination

    async def _download(
        self, endpoint: str, dest: Path, digest: str, headers: dict[str, str], max_bytes: int,
    ) -> None:
        size = 0
        sha = hashlib.sha256()
        async with self.client.stream("GET", f"{WORKER_PROJECTS}/{endpoint}", headers=headers, timeout=30) as response:
            response.raise_for_status()
            with dest.open("wb") as stream:
                async for data in response.aiter_bytes(MIB):
                    size += len(data)
                    if size > max_bytes:
                        raise ValueError("background build download exceeds the configured limit")
                    sha.update(data)
                    await asyncio.to_thread(stream.write, data)
        if sha.hexdigest() != digest:
            raise ValueError("background build download failed SHA-256 verification")


class CompileFailure(Exception):
    pass
