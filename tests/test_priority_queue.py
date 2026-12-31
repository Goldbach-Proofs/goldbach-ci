"""Tests for CI v4 priority queue ordering, system precedence, and anti-starvation quotas."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest

from goldbach_ci.master.app import create_app
from goldbach_ci.master.db import MasterStore
from goldbach_ci.master.git_repo import ProofRepoManager
from goldbach_ci.shared.config import MasterConfig, PriorityQueueConfig, StorageConfig
from goldbach_ci.shared.hashing import sha256_text
from goldbach_ci.shared.protocol import JobKind, ResourceLimits


def _make_tar_gz(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, content in sorted(files.items()):
            raw = content.encode("utf-8")
            ti = tarfile.TarInfo(name=rel)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


def _insert_job(
    store: MasterStore,
    job_id: str,
    *,
    submitter: str = "alice",
    kind: JobKind = JobKind.VERIFY_PROOF,
    tier: str = "grh",
    priority: int = 0,
    submitted_at: datetime | None = None,
) -> dict:
    ts = submitted_at or datetime.now(UTC)
    row, created = store.create_job(
        job_id=job_id,
        task_id=f"L-task-{job_id}",
        kind=kind,
        tier=tier,
        module=f"Conjectures.Cuts.{job_id}",
        entry_file=f"Conjectures/Cuts/{job_id}.lean" if kind != JobKind.CHECK_STATEMENT else None,
        frozen_statement="theorem t : True := by trivial",
        statement_sha256=sha256_text("theorem t : True := by trivial"),
        statement_imports=[],
        submission_dag={},
        external_dag={},
        external_sources_sha256={},
        submitter=submitter,
        submitter_github_id=None,
        submitted_at=ts,
        model="test",
        harness="cli",
        harness_version="1.0",
        callback_url=None,
        bundle_key=None,
        bundle_sha256=None,
        file_count=1,
        priority=priority,
    )
    assert created is True
    return row


def test_priority_ordering_and_system_precedence(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "master.sqlite", tmp_path / "logs")
    try:
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
        _insert_job(store, "norm_1", submitter="bob", priority=0, submitted_at=t0)
        _insert_job(store, "norm_2", submitter="carol", priority=0, submitted_at=t0 + timedelta(seconds=1))
        _insert_job(store, "prio_1", submitter="alice", priority=10, submitted_at=t0 + timedelta(seconds=2))
        _insert_job(store, "prio_mid", submitter="dave", priority=5, submitted_at=t0 + timedelta(seconds=3))
        _insert_job(
            store,
            "asm_1",
            submitter="goldbach-assembly",
            priority=0,
            submitted_at=t0 + timedelta(seconds=4),
        )
        _insert_job(
            store,
            "base_1",
            submitter="system",
            kind=JobKind.BUILD_BASE_SNAPSHOT,
            priority=0,
            submitted_at=t0 + timedelta(seconds=5),
        )

        order = []
        for i in range(6):
            leased = store.lease_next_job(
                supports_base_build=True,
                worker_id=f"w-{i}",
                tier="grh",
                base_snapshot_id=None,
                lease_timeout_s=60,
            )
            assert leased is not None
            order.append(leased["job_id"])

        assert order == ["base_1", "asm_1", "prio_1", "prio_mid", "norm_1", "norm_2"]
    finally:
        store.close()


def test_priority_anti_starvation_quotas_and_head_of_line_fallback(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "master.sqlite", tmp_path / "logs")
    try:
        # Enqueue 70 priority jobs for alice (> LIMIT 64 candidate window), plus a quota-exempt
        # check_statement, another submitter's priority job, and a normal job.
        for i in range(70):
            _insert_job(store, f"alice_p_{i:02d}", submitter="alice", priority=10)
        _insert_job(
            store,
            "stmt_prio",
            submitter="alice",
            kind=JobKind.CHECK_STATEMENT,
            priority=10,
        )
        _insert_job(store, "charlie_prio", submitter="charlie", priority=10)
        _insert_job(store, "bob_norm", submitter="bob", priority=0)

        # Worker 1 gets alice's first priority proof (alice now at per_submitter=1, global=1)
        first = store.lease_next_job(
            worker_id="w-1",
            tier="grh",
            base_snapshot_id=None,
            lease_timeout_s=60,
            max_concurrent_priority_global=2,
            max_concurrent_priority_per_submitter=1,
        )
        assert first is not None and first["job_id"] == "alice_p_00"

        # Worker 2: alice's remaining 69 proofs exceed LIMIT 64; fallback picks exempt check_statement first
        second = store.lease_next_job(
            worker_id="w-2",
            tier="grh",
            base_snapshot_id=None,
            lease_timeout_s=60,
            max_concurrent_priority_global=2,
            max_concurrent_priority_per_submitter=1,
        )
        assert second is not None and second["job_id"] == "stmt_prio"

        # Worker 3: global priority cap=2 still has 1 slot; fallback picks unthrottled charlie_prio (global=2)
        third = store.lease_next_job(
            worker_id="w-3",
            tier="grh",
            base_snapshot_id=None,
            lease_timeout_s=60,
            max_concurrent_priority_global=2,
            max_concurrent_priority_per_submitter=1,
        )
        assert third is not None and third["job_id"] == "charlie_prio"

        # Worker 4: global priority cap=2 is now full; fallback picks bob_norm (priority=0)
        fourth = store.lease_next_job(
            worker_id="w-4",
            tier="grh",
            base_snapshot_id=None,
            lease_timeout_s=60,
            max_concurrent_priority_global=2,
            max_concurrent_priority_per_submitter=1,
        )
        assert fourth is not None and fourth["job_id"] == "bob_norm"
    finally:
        store.close()


def test_priority_global_quota_lets_normal_job_run(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "master.sqlite", tmp_path / "logs")
    try:
        _insert_job(store, "p1", submitter="alice", priority=10)
        _insert_job(store, "p2", submitter="dave", priority=10)
        _insert_job(store, "n1", submitter="bob", priority=0)

        j1 = store.lease_next_job(
            worker_id="w-1",
            tier="grh",
            base_snapshot_id=None,
            lease_timeout_s=60,
            max_concurrent_priority_global=1,
            max_concurrent_priority_per_submitter=2,
        )
        assert j1 is not None and j1["job_id"] == "p1"

        # Global priority limit = 1 is now saturated -> normal job n1 must be claimed instead of p2!
        j2 = store.lease_next_job(
            worker_id="w-2",
            tier="grh",
            base_snapshot_id=None,
            lease_timeout_s=60,
            max_concurrent_priority_global=1,
            max_concurrent_priority_per_submitter=2,
        )
        assert j2 is not None and j2["job_id"] == "n1"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_submit_api_accepts_priority_and_validates_bounds(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://testserver",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        web_callback_base_url="http://web-mock/api/v1/ci-v4",
        jwt_secret="j" * 40,
        admin_token="admin-secret-token",
        web_token="web-secret-token-1234",
        route_all_to_grh=True,
        storage=StorageConfig(backend="local", local_dir=str(tmp_path / "storage")),
        priority_queue=PriorityQueueConfig(
            max_concurrent_priority_global=4,
            max_concurrent_priority_per_submitter=2,
        ),
        tiers={
            "grh": ResourceLimits(
                cpus=16.0,
                memory_mb=65536,
                compile_timeout_s=10800,
                replay_timeout_s=10800,
                job_timeout_s=28800,
            ),
        },
    )
    cfg.ensure_runtime_secrets()
    repo = ProofRepoManager(cfg.github_sync)
    repo.set_static_snapshot("abc12345", {})
    app = create_app(cfg, repo=repo, start_loops=False)
    stmt = "1 + 1 = 2"
    archive = _make_tar_gz(
        {"lean/Conjectures/Cuts/PrioTest.lean": "import Mathlib\n\ntheorem Conjectures.Cuts.PrioTest : 1 + 1 = 2 := rfl\n"}
    )

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = {"Authorization": f"Bearer {cfg.web_token}"}
        # 1. Explicit priority = 10
        meta_hi = {
            "job_id": "job_prio_hi_01",
            "task_id": "L-prio-01",
            "kind": "verify_proof",
            "tier": "grh",
            "priority": 10,
            "module": "Conjectures.Cuts.PrioTest",
            "entry_file": "lean/Conjectures/Cuts/PrioTest.lean",
            "frozen_statement": stmt,
            "statement_sha256": sha256_text(stmt),
            "submitter": "publisher-1",
            "submitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        r1 = await client.post(
            "/ci/v4/jobs",
            headers=headers,
            data={"meta": json.dumps(meta_hi)},
            files={"bundle": ("bundle.tar.gz", archive, "application/gzip")},
        )
        assert r1.status_code == 202, r1.text
        assert r1.json()["priority"] == 10

        # 2. Backward-compatible omission defaults to priority = 0
        meta_norm = dict(meta_hi, job_id="job_prio_norm_01")
        meta_norm.pop("priority")
        r2 = await client.post(
            "/ci/v4/jobs",
            headers=headers,
            data={"meta": json.dumps(meta_norm)},
            files={"bundle": ("bundle.tar.gz", archive, "application/gzip")},
        )
        assert r2.status_code == 202, r2.text
        assert r2.json()["priority"] == 0

        # 3. Out-of-bounds priority rejected with 422
        meta_bad = dict(meta_hi, job_id="job_prio_bad_01", priority=99)
        r3 = await client.post(
            "/ci/v4/jobs",
            headers=headers,
            data={"meta": json.dumps(meta_bad)},
            files={"bundle": ("bundle.tar.gz", archive, "application/gzip")},
        )
        assert r3.status_code == 422

        # 4. Detail endpoint surfaces priority
        rd = await client.get("/ci/v4/jobs/job_prio_hi_01", headers=headers)
        assert rd.status_code == 200
        assert rd.json()["priority"] == 10
