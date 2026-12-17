"""Tests for repeat single-process OOM cooldown, same-tier redirect, and Lean -M limit."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from goldbach_ci.master.db import MasterStore
from goldbach_ci.shared.config import OomCooldownConfig
from goldbach_ci.shared.protocol import JobKind, JobMetrics, ResourceLimits, Verdict
from goldbach_ci.worker.compiler import DagCompiler
from goldbach_ci.worker.sandbox import ExecResult


def _add_worker(
    store: MasterStore,
    worker_id: str,
    tier: str,
    *,
    mem_total_mb: int,
    mem_used_mb: int = 2048,
    status: str = "online",
    drain: int = 0,
    hb_offset_s: float = 0.0,
) -> None:
    now = time.time() + hb_offset_s
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO workers (
                worker_id, trust, tier, status, drain_requested,
                mem_total_mb, mem_used_mb, last_heartbeat_at
            ) VALUES (?, 'trusted', ?, ?, ?, ?, ?, ?)
            """,
            (worker_id, tier, status, drain, mem_total_mb, mem_used_mb, now),
        )
        store._conn.commit()


def _enqueue(
    store: MasterStore,
    job_id: str,
    *,
    task_id: str = "L-goldbach-1",
    tier: str = "standard",
    bundle_sha: str = "aaa",
    submitter: str = "alice",
    gh_id: int | None = 1,
) -> dict[str, Any]:
    row, _ = store.create_job(
        job_id=job_id,
        task_id=task_id,
        kind=JobKind.VERIFY_PROOF,
        tier=tier,
        module="Conjectures.T.A",
        entry_file="lean/Conjectures/T/A.lean",
        frozen_statement="True",
        statement_sha256="stmt",
        statement_imports=[],
        submission_dag={"Conjectures.T.A": []},
        external_dag={},
        external_sources_sha256={},
        submitter=submitter,
        submitter_github_id=gh_id,
        submitted_at=datetime.now(UTC),
        model="m",
        harness="h",
        harness_version="1",
        callback_url=None,
        bundle_key=f"k/{job_id}",
        bundle_sha256=bundle_sha,
        file_count=1,
    )
    return row


def test_unconfirmed_sigkill_does_not_trigger_cooldown(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "m.sqlite", tmp_path / "logs")
    _add_worker(store, "w1", "standard", mem_total_mb=32768)
    cfg = OomCooldownConfig(enabled=True, exact_threshold=1, submitter_soft_threshold=1)
    j1 = _enqueue(store, "j1", bundle_sha="same")
    store.apply_oom_cooldown_result(
        cfg,
        job_row=j1,
        worker_id="w1",
        verdict=Verdict.REJECTED,
        metrics=JobMetrics(confirmed_single_oom=False, failure_category="unknown_termination"),
    )
    assert store.list_oom_cooldowns() == []
    leased = store.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert leased is not None and leased["job_id"] == "j1"
    store.close()


def test_exact_and_submitter_soft_cooldown_isolation_reset_and_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "m.sqlite"
    store = MasterStore(db_path, tmp_path / "logs")
    _add_worker(store, "w1", "standard", mem_total_mb=32768)
    cfg = OomCooldownConfig(enabled=True, exact_threshold=2, submitter_soft_threshold=3)

    # Two confirmed single-process OOMs on identical input put exact input into cooldown.
    j_ref = _enqueue(store, "j_ref", task_id="T1", bundle_sha="v1", submitter="alice", gh_id=10)
    # Mark j_ref terminal so it does not stay queued.
    store.cancel_job("j_ref", "done")
    for _ in range(2):
        store.apply_oom_cooldown_result(
            cfg,
            job_row=j_ref,
            worker_id="w1",
            verdict=Verdict.REJECTED,
            metrics=JobMetrics(confirmed_single_oom=True, failure_phase="compiling"),
        )

    _enqueue(store, "j_same", task_id="T1", bundle_sha="v1", submitter="alice", gh_id=10)
    # Same exact input is skipped without head-of-line blocking another task.
    assert store.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg) is None
    _enqueue(store, "j_other_task", task_id="T2", bundle_sha="v1", submitter="alice", gh_id=10)
    got = store.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert got is not None and got["job_id"] == "j_other_task"

    # Edited input bypasses exact cooldown for controlled probe (submitter count is 2 < 3).
    _enqueue(store, "j_v2", task_id="T1", bundle_sha="v2", submitter="alice", gh_id=10)
    got2 = store.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert got2 is not None and got2["job_id"] == "j_v2"

    # Third confirmed single OOM (even on edited input) triggers submitter-scoped soft cooldown on T1.
    store.apply_oom_cooldown_result(
        cfg,
        job_row=got2,
        worker_id="w1",
        verdict=Verdict.REJECTED,
        metrics=JobMetrics(confirmed_single_oom=True, failure_phase="compiling"),
    )
    _enqueue(store, "j_v3_alice", task_id="T1", bundle_sha="v3", submitter="alice", gh_id=10)
    # Alice's new probe is held back, while Bob's new input on the SAME task T1 proceeds!
    _enqueue(store, "j_v3_bob", task_id="T1", bundle_sha="bob1", submitter="bob", gh_id=20)
    got3 = store.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert got3 is not None and got3["job_id"] == "j_v3_bob"

    # Persistence across MasterStore restart.
    store.close()
    store2 = MasterStore(db_path, tmp_path / "logs")
    assert store2.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg) is None

    # Disabling policy immediately resumes queued jobs.
    cfg_off = OomCooldownConfig(enabled=False)
    resumed = store2.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg_off)
    assert resumed is not None and resumed["job_id"] == "j_same"

    # Success resets Alice's exact + submitter cooldown.
    store2.apply_oom_cooldown_result(cfg, job_row=j_ref, worker_id="w1", verdict=Verdict.ACCEPTED, metrics=JobMetrics())
    got_after = store2.lease_next_job(worker_id="w1", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert got_after is not None and got_after["job_id"] == "j_v3_alice"
    store2.close()


def test_same_tier_high_mem_redirect_never_escalates_tier_and_respects_cap(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "m.sqlite", tmp_path / "logs")
    _add_worker(store, "std-small", "standard", mem_total_mb=32768, mem_used_mb=4096)
    _add_worker(store, "grh-huge", "grh", mem_total_mb=262144, mem_used_mb=4096)
    cfg = OomCooldownConfig(enabled=True, exact_threshold=1, max_redirects=1, redirect_min_free_mb=16384)

    j0 = _enqueue(store, "j0", tier="standard", bundle_sha="heavy")
    store.cancel_job("j0", "done")
    store.apply_oom_cooldown_result(
        cfg,
        job_row=j0,
        worker_id="std-small",
        verdict=Verdict.REJECTED,
        metrics=JobMetrics(confirmed_single_oom=True, failure_phase="compiling"),
    )

    _enqueue(store, "j1", tier="standard", bundle_sha="heavy")
    # Even though grh-huge has 250 GiB free, standard job MUST NOT be leased by grh-huge!
    assert store.lease_next_job(worker_id="grh-huge", tier="grh", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg) is None
    assert store.lease_next_job(worker_id="std-small", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg) is None

    # Add an offline and a draining high-mem standard worker -> still ineligible.
    _add_worker(store, "std-off", "standard", mem_total_mb=65536, status="offline")
    _add_worker(store, "std-drain", "standard", mem_total_mb=65536, drain=1)
    assert store.lease_next_job(worker_id="std-off", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg) is None

    # Add an online same-tier high-mem worker -> eligible once (max_redirects=1).
    _add_worker(store, "std-big", "standard", mem_total_mb=65536, mem_used_mb=8192)
    got = store.lease_next_job(worker_id="std-big", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert got is not None and got["job_id"] == "j1"

    # Second identical retry exceeds max_redirects=1 -> deferred even on std-big until manual clear.
    _enqueue(store, "j2", tier="standard", bundle_sha="heavy")
    assert store.lease_next_job(worker_id="std-big", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg) is None
    removed = store.clear_oom_cooldown(task_id="L-goldbach-1")
    assert removed >= 1
    got2 = store.lease_next_job(worker_id="std-small", tier="standard", base_snapshot_id=None, lease_timeout_s=60, oom_cooldown_cfg=cfg)
    assert got2 is not None and got2["job_id"] == "j2"
    store.close()


def test_resource_limits_lean_memory_mb_sets_dash_m_flag(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    out_root = tmp_path / "out"
    f = src_root / "Conjectures" / "T" / "A.lean"
    f.parent.mkdir(parents=True)
    f.write_text("-- stub\n", encoding="utf-8")
    out_root.mkdir()
    cmds: list[list[str]] = []

    class Cap:
        async def run(self, cmd: list[str], **kwargs: Any) -> ExecResult:
            cmds.append(list(cmd))
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"ok")
            return ExecResult(returncode=0, stdout="", stderr="", wall_s=0.01, peak_mem_mb=100.0)

    compiler = DagCompiler(sandbox=Cap(), lean_bin="lean", max_parallel=1, lean_memory_mb=24576)  # type: ignore[arg-type]
    limits = ResourceLimits(cpus=2.0, memory_mb=32768, compile_timeout_s=30, replay_timeout_s=30, lean_memory_mb=16384)
    res = asyncio.run(compiler.compile_dag(dag={"Conjectures.T.A": []}, src_root=src_root, out_root=out_root, base_olean_dirs=[], limits=limits, log_fn=lambda _: None))
    assert res.ok is True
    assert "-M" in cmds[0] and cmds[0][cmds[0].index("-M") + 1] == "16384"
