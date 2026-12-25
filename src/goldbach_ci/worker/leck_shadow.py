"""Post-verdict, kernel-only observation; never writes authoritative artifacts."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
from collections.abc import Mapping
from pathlib import Path

from ..shared.config import WorkerConfig
from ..shared.hashing import sha256_file
from ..shared.protocol import ResourceLimits
from .leck_observation import MAX_BYTES, LeckObservation
from .leck_progress import LECK_PROGRESS_PREFIX
from .sandbox import SIG_KILL, ExecResult, SandboxRunner

LOG = logging.getLogger(__name__)
VERSION = "0.5.4"
PINS: dict[str, str] = {
    "leck": "f8fb07e352ca1d3a431904f8d1e4b8a466d28d13459c08c6570142bf3fd67554",
    "leck-worker": "34f18c85bd8528bf3fc6c0a5517000eb118c46c74c4f2cac0f029bdb9b349b04",
}
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CAPTURE_BYTES = 2 * 1024 * 1024


def _replay_result(res: ExecResult, module: str) -> str:
    if res.cancelled:
        return "cancelled"
    # RuntimeMaxSec can expire before the local watchdog sees the deadline.
    if res.timed_out or res.systemd_result == "timeout":
        return "timeout"
    # oom_killed also includes SIGKILL without memory evidence.
    if res.confirmed_oom or res.systemd_result == "oom-kill":
        return "oom"
    if len(res.stdout.encode()) > CAPTURE_BYTES:
        return "incomplete"
    try:
        report = json.loads(res.stdout)
        rows = report["modules"]
        by_name = {row["name"]: row for row in rows}
        if report["targets"] != [module] or len(rows) != len(by_name):
            return "incomplete"
        if (
            res.returncode == 0
            and report["outcome"] == "verified"
            and all(row["state"] == "replayed" and row["replay_count"] == 1 for row in rows)
            and module in by_name
        ):
            return "verified"
        if res.returncode == 1 and report["outcome"] == "rejected" and any(
            row["state"] == "rejected" for row in rows
        ):
            return "rejected"
    except (KeyError, TypeError, ValueError):
        pass
    return "incomplete"


def _failure_cause(res: ExecResult, replay: str) -> str:
    """Keep replay labels stable while recording the available termination evidence."""
    if replay == "timeout":
        if res.systemd_result == "timeout":
            return "systemd_timeout+wall_timeout" if res.timed_out else "systemd_timeout"
        return "wall_timeout"
    if replay == "oom":
        return res.oom_evidence or ("systemd_oom_kill" if res.systemd_result == "oom-kill" else "confirmed_oom")
    if replay == "incomplete":
        if res.killed_signal == SIG_KILL or res.returncode in (137, -9):
            return "sigkill_unconfirmed"
        # A truncated report or a long runtime alone is not evidence of a full disk.
        if res.returncode and re.search(r"\b(?:ENOSPC|No space left on device|os error 28)\b", res.stderr, re.I):
            return "enospc"
    return replay


def _failure_detail(res: ExecResult) -> str:
    raw_stdout = (res.stdout or "").strip()
    if raw_stdout:
        try:
            report = json.loads(raw_stdout)
            if isinstance(report, dict):
                parts: list[str] = []
                top_reason = str(report.get("reason") or "").strip()
                if top_reason:
                    parts.append(f"reason={top_reason}")
                rows = report.get("modules")
                if isinstance(rows, list):
                    # Prioritize non-blocked failing modules (e.g. rejected/incomplete/error) over downstream blocked ones.
                    failing = [
                        row
                        for row in rows
                        if isinstance(row, dict)
                        and row.get("state") not in ("replayed", "blocked")
                    ]
                    if not failing:
                        failing = [
                            row
                            for row in rows
                            if isinstance(row, dict) and row.get("state") != "replayed"
                        ]
                    for row in failing[:3]:
                        name = str(row.get("name") or "?")
                        state = str(row.get("state") or "?")
                        reason = str(row.get("reason") or "").strip()
                        parts.append(f"{name}[{state}]: {reason}" if reason else f"{name}[{state}]")
                if parts:
                    return " ".join("; ".join(parts).split())[:360]
        except (TypeError, ValueError):
            pass
    text = (res.stderr or raw_stdout).strip()
    if not text:
        return ""
    one_line = " ".join(text.split())
    return one_line[:240]


def _resolve_effective_pins(custom_pins: Mapping[str, str] | None) -> dict[str, str]:
    if not custom_pins:
        return dict(PINS)
    resolved: dict[str, str] = {}
    for name in PINS:
        raw = str(custom_pins.get(name, "")).strip().lower()
        if not _HEX64_RE.fullmatch(raw):
            raise ValueError(f"Invalid leck_kernel_shadow_pins SHA-256 for {name}")
        resolved[name] = raw
    return resolved


def _verified_bin_dir(release: Path, custom_pins: Mapping[str, str] | None = None) -> Path:
    if not release.is_absolute():
        raise ValueError("leck_kernel_shadow_dir must be absolute")
    pins = _resolve_effective_pins(custom_pins)
    bin_dir = release.resolve(strict=True) / "bin"
    for name, expected in pins.items():
        path = bin_dir / name
        if path.is_symlink() or not path.is_file() or sha256_file(path) != expected:
            raise ValueError(f"Leck shadow {VERSION} hash mismatch for {name}")
    return bin_dir


async def observe_kernel_shadow(
    *,
    cfg: WorkerConfig,
    work_dir: Path,
    base_dir: Path,
    limits: ResourceLimits,
    module: str,
    job_id: str,
    stop_event: asyncio.Event,
    formal_replay_ms: int | None = None,
    observe=None,
    submission_modules: tuple[str, ...] = (),
    registered_goal_sha256: str = "",
) -> None:
    if (
        cfg.sandbox != "systemd"
        or not cfg.sandbox_user
        or platform.system() != "Linux"
        or platform.machine() != "x86_64"
    ):
        return

    prepared = work_dir / "prepared.json"
    if stop_event.is_set() or not prepared.is_file():
        return
    release = Path(cfg.leck_kernel_shadow_dir)
    if not release.is_absolute():
        raise ValueError("leck_kernel_shadow_dir must be absolute")
    if not release.is_dir():
        LOG.info("Leck kernel shadow job=%s skipped=release_unavailable path=%s", job_id, release)
        return

    lean_exe = shutil.which(cfg.lean_bin)
    lean = Path(lean_exe).resolve() if lean_exe else None
    if lean is None or not (lean.parent.parent / "lib" / "lean" / "Init.olean").is_file():
        LOG.info("Leck kernel shadow job=%s skipped=lean_sysroot_unavailable lean_bin=%s", job_id, cfg.lean_bin)
        return

    import fcntl

    # One observation per host; no backlog. The lock is outside the sandbox and job directory.
    fd = os.open("/run/lock/goldbach-ci-leck-shadow.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info("Leck kernel shadow job=%s skipped=busy", job_id)
            return
        bin_dir = await asyncio.to_thread(_verified_bin_dir, release, cfg.leck_kernel_shadow_pins)
        if stop_event.is_set():
            return
        scratch_mb = min(2048, limits.memory_mb // 4)
        if scratch_mb < 256:
            return
        eff_j = max(1, min(16, int(cfg.leck_kernel_shadow_jobs)))
        eff_t = max(1, min(16, int(cfg.leck_kernel_shadow_threads)))
        cpus_cap = min(cfg.leck_kernel_shadow_max_cpus or float(eff_j * eff_t), limits.cpus)
        mem_cap = min(max(1024, int(cfg.leck_kernel_shadow_memory_mb)), limits.memory_mb)
        seconds = min(max(10, int(cfg.leck_kernel_shadow_timeout_s)), limits.replay_timeout_s)
        sandbox = SandboxRunner(sandbox_user=cfg.sandbox_user, sandbox_slice=cfg.sandbox_slice)
        observation = call = None
        submissions = set()
        if observe is not None:
            try:
                from .. import __version__

                submissions = set(submission_modules)
                pins = _resolve_effective_pins(cfg.leck_kernel_shadow_pins)
                observation = LeckObservation(VERSION if pins == PINS else "", __version__,
                                              registered_goal_sha256, emit=observe)

                def submission_digests():
                    files = {}
                    for name in submission_modules:
                        path = name.replace(".", "/") + ".lean"
                        source = work_dir / "src" / path
                        if not source.is_file():
                            return None
                        files["lean/" + path] = sha256_file(source)
                    return files or None

                call = observation.start(entry=module, goal=None, goal_mode=None,
                                         manifest=await asyncio.to_thread(sha256_file, prepared),
                                         files=await asyncio.to_thread(submission_digests),
                                         builds=(pins["leck"], pins["leck-worker"]),
                                         path="shadow", kernel="independent")
            except Exception:
                LOG.warning("Leck shadow observation start failed", exc_info=True)

        def on_stderr(line):
            if call is None or len(line) > MAX_BYTES or not line.startswith(LECK_PROGRESS_PREFIX):
                return
            try:
                event = json.loads(line[len(LECK_PROGRESS_PREFIX):])
                if isinstance(event, dict) and event.get("event") == "plan":
                    observation.plan(call, event, module, submissions)
            except Exception:
                LOG.warning("Leck shadow observation plan failed", exc_info=True)

        res = await sandbox.run(
            [
                str(bin_dir / "leck"),
                "verify",
                "--prepared",
                str(prepared),
                "--fresh",
                "--json",
                "--artifact-dir",
                "/tmp/leck-shadow",
                f"-j{eff_j}",
                f"-t{eff_t}",
                *(["--progress", "jsonl"] if call is not None else []),
            ],
            cwd=work_dir,
            env={
                "PATH": f"{lean.parent}:/usr/bin:/bin",
                "LEAN_SYSROOT": str(lean.parent.parent),
                "LECK_WORKER": str(bin_dir / "leck-worker"),
                "LECK_KERNEL": "independent",
                **({"LECK_PROGRESS_PLAN": "1"} if call is not None else {}),
                "LEAN_NUM_THREADS": str(eff_t),
                "RUST_MIN_STACK": str(128 * 1024 * 1024),
                "HOME": "/tmp",
                "TMPDIR": "/tmp",
            },
            readonly_paths=[work_dir, base_dir, lean.parent.parent, bin_dir],
            readwrite_paths=[],
            limits=limits,
            cpus_override=cpus_cap,
            memory_mb_override=mem_cap,
            timeout_s=seconds,
            runtime_max_s=seconds,
            scratch_mb=scratch_mb,
            capture_limit=CAPTURE_BYTES,
            cancel_event=stop_event,
            on_stderr_line=on_stderr if call is not None else None,
        )
        if call is not None:
            try:
                report = None
                if len(res.stdout.encode()) <= CAPTURE_BYTES:
                    try:
                        report = json.loads(res.stdout)
                    except ValueError:
                        pass
                observation.finish(call, res.wall_s, res, report, shadow=True)
            except Exception:
                LOG.warning("Leck shadow observation finish failed", exc_info=True)
        replay = _replay_result(res, module)
        formal_ms_str = str(formal_replay_ms) if formal_replay_ms is not None else "-"
        if replay == "verified":
            LOG.info(
                "Leck kernel shadow job=%s module=%s version=%s profile=%dj%dt formal=accepted "
                "formal_replay_ms=%s replay=%s wall_s=%.3f peak_mem_mb=%.1f",
                job_id,
                module,
                VERSION,
                eff_j,
                eff_t,
                formal_ms_str,
                replay,
                res.wall_s,
                res.peak_mem_mb,
            )
        else:
            LOG.warning(
                "Leck kernel shadow job=%s module=%s version=%s profile=%dj%dt formal=accepted "
                "formal_replay_ms=%s replay=%s rc=%d wall_s=%.3f peak_mem_mb=%.1f cause=%s detail=%s",
                job_id,
                module,
                VERSION,
                eff_j,
                eff_t,
                formal_ms_str,
                replay,
                res.returncode,
                res.wall_s,
                res.peak_mem_mb,
                _failure_cause(res, replay),
                _failure_detail(res),
            )
    finally:
        os.close(fd)
