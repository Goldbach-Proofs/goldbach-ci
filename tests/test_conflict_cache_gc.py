"""Tests for conflict dead-cache reclamation across Master DB, storage, and Worker local cache."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest

from goldbach_ci.master.app import create_app
from goldbach_ci.master.db import MasterStore
from goldbach_ci.master.git_repo import ProofRepoManager
from goldbach_ci.master.jwt_auth import issue_worker_jwt
from goldbach_ci.master.scheduler import MasterRuntime
from goldbach_ci.master.storage import LocalStorage
from goldbach_ci.shared.config import MasterConfig, StorageConfig, WorkerConfig
from goldbach_ci.shared.protocol import (
    ArchiveStatus,
    ArtifactDescriptor,
    ArtifactKind,
    CacheUploadedRequest,
    JobKind,
    TrustLevel,
    UploadedItem,
    Verdict,
)
from goldbach_ci.worker.agent import WorkerAgent
from goldbach_ci.worker.cache import SharedLocalCache


def _create_dummy_job(store: MasterStore, job_id: str, module: str) -> dict:
    row, _ = store.create_job(
        job_id=job_id,
        task_id=f"L-task-{job_id}",
        kind=JobKind.VERIFY_PROOF,
        tier="grh",
        module=module,
        entry_file=f"lean/{module.replace('.', '/')}.lean",
        frozen_statement="True",
        statement_sha256="a" * 64,
        statement_imports=[],
        submission_dag={module: []},
        external_dag={},
        external_sources_sha256={},
        submitter="alice",
        submitter_github_id=1,
        submitted_at=datetime.now(UTC),
        model="test",
        harness="test",
        harness_version="1",
        callback_url=None,
        bundle_key=None,
        bundle_sha256=None,
        file_count=1,
        max_attempts=1,
        target_main_sha="0" * 40,
    )
    return row


@pytest.mark.asyncio
async def test_conflict_reclaim_protects_shared_dep_and_preexisting_artifacts(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://127.0.0.1:8780",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="test-secret-1234567890",
    )
    cfg.cache.remote_sync = True
    store = MasterStore(Path(cfg.db_path), Path(cfg.logs_dir))
    storage = LocalStorage(tmp_path / "storage", cfg.public_url, cfg.jwt_secret)
    repo = ProofRepoManager(cfg.github_sync)
    rt = MasterRuntime(cfg=cfg, store=store, storage=storage, repo=repo)

    # 1. Pre-existing artifact on main (before either job runs)
    ck_pre = "1" * 64
    sk_pre = rt.cache_storage_key(ArtifactKind.OLEAN, ck_pre, "Conjectures.Goldbach.PreExisting")
    await storage.put_bytes(sk_pre, b"pre-existing-olean")
    store.register_cache_object(
        cache_key=ck_pre,
        kind=ArtifactKind.OLEAN,
        module="Conjectures.Goldbach.PreExisting",
        base_snapshot_id="snap-1",
        storage_key=sk_pre,
        size_bytes=len(b"pre-existing-olean"),
        sha256=hashlib.sha256(b"pre-existing-olean").hexdigest(),
    )

    # 2. Winning job (will be archived) and losing competing job (will hit conflict)
    j_win = _create_dummy_job(store, "job-win", "Conjectures.Cuts.TaskDemo")
    j_lose = _create_dummy_job(store, "job-lose", "Conjectures.Cuts.TaskDemo")

    ck_shared = "2" * 64
    ck_dep = "3" * 64
    ck_unique = "4" * 64

    # Both jobs submit results before uploads finish; shared helper has identical cache_key
    rt.issue_upload_grants_for_result(
        job_row=j_win,
        verdict=Verdict.ACCEPTED,
        artifacts=[
            ArtifactDescriptor(
                cache_key=ck_shared,
                module="Conjectures.Cuts.TaskDemo.SharedHelper",
                kind=ArtifactKind.OLEAN,
                size_bytes=128,
                sha256="a" * 64,
            ),
        ],
        trust=TrustLevel.TRUSTED,
    )
    rt.issue_upload_grants_for_result(
        job_row=j_lose,
        verdict=Verdict.ACCEPTED,
        artifacts=[
            ArtifactDescriptor(
                cache_key=ck_pre,
                module="Conjectures.Goldbach.PreExisting",
                kind=ArtifactKind.OLEAN,
                size_bytes=18,
                sha256="b" * 64,
            ),
            ArtifactDescriptor(
                cache_key=ck_shared,
                module="Conjectures.Cuts.TaskDemo.SharedHelper",
                kind=ArtifactKind.OLEAN,
                size_bytes=128,
                sha256="a" * 64,
            ),
            ArtifactDescriptor(
                cache_key=ck_dep,
                module="Conjectures.Goldbach.OfficialDep",
                kind=ArtifactKind.OLEAN,
                size_bytes=256,
                sha256="c" * 64,
                is_dep_rebuild=True,
            ),
            ArtifactDescriptor(
                cache_key=ck_unique,
                module="Conjectures.Cuts.TaskDemo",
                kind=ArtifactKind.OLEAN,
                size_bytes=512,
                sha256="d" * 64,
            ),
            ArtifactDescriptor(
                cache_key=ck_unique,
                module="Conjectures.Cuts.TaskDemo",
                kind=ArtifactKind.LECK_RECORD,
                size_bytes=256,
                sha256="e" * 64,
            ),
        ],
        trust=TrustLevel.TRUSTED,
    )

    # Simulate uploads completing and registering into storage + cache_objects
    for ck, kind, mod, data in (
        (ck_shared, ArtifactKind.OLEAN, "Conjectures.Cuts.TaskDemo.SharedHelper", b"s" * 128),
        (ck_dep, ArtifactKind.OLEAN, "Conjectures.Goldbach.OfficialDep", b"d" * 256),
        (ck_unique, ArtifactKind.OLEAN, "Conjectures.Cuts.TaskDemo", b"u" * 512),
        (ck_unique, ArtifactKind.LECK_RECORD, "Conjectures.Cuts.TaskDemo", b"l" * 256),
    ):
        sk = rt.cache_storage_key(kind, ck, mod)
        await storage.put_bytes(sk, data)
        store.register_cache_object(
            cache_key=ck,
            kind=kind,
            module=mod,
            base_snapshot_id="snap-1",
            storage_key=sk,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )

    # Merge train archives j_win and conflicts j_lose
    store.mark_job_archived("job-win", status=ArchiveStatus.ARCHIVED, commit_sha="f" * 40)
    store.mark_job_archived("job-lose", status=ArchiveStatus.CONFLICT, error="file already exists")

    deleted_remote, evicted_local = await rt.reclaim_conflict_job_cache("job-lose")
    assert deleted_remote == 2  # ck_unique olean + ck_unique leck_record
    assert evicted_local == 1  # distinct cache_key = ck_unique

    # Unique conflict artifacts are gone from DB and storage
    assert store.lookup_cache_object(ck_unique, ArtifactKind.OLEAN) is None
    assert store.lookup_cache_object(ck_unique, ArtifactKind.LECK_RECORD) is None
    assert not (await storage.head(rt.cache_storage_key(ArtifactKind.OLEAN, ck_unique, "Conjectures.Cuts.TaskDemo")))[0]
    assert not (
        await storage.head(rt.cache_storage_key(ArtifactKind.LECK_RECORD, ck_unique, "Conjectures.Cuts.TaskDemo"))
    )[0]

    # Pre-existing, shared with winner, and rebuilt official dep are ALL protected!
    assert store.lookup_cache_object(ck_pre, ArtifactKind.OLEAN) is not None
    assert store.lookup_cache_object(ck_shared, ArtifactKind.OLEAN) is not None
    assert store.lookup_cache_object(ck_dep, ArtifactKind.OLEAN) is not None
    assert (await storage.head(sk_pre))[0]
    assert (await storage.head(rt.cache_storage_key(ArtifactKind.OLEAN, ck_shared, "Conjectures.Cuts.TaskDemo.SharedHelper")))[0]
    assert (await storage.head(rt.cache_storage_key(ArtifactKind.OLEAN, ck_dep, "Conjectures.Goldbach.OfficialDep")))[0]

    # Eviction queue contains ONLY ck_unique
    keys, cursor = store.list_cache_evictions_since(0)
    assert keys == [ck_unique]
    assert cursor > 0
    keys2, cursor2 = store.list_cache_evictions_since(cursor)
    assert keys2 == []
    assert cursor2 == cursor


@pytest.mark.asyncio
async def test_late_cache_uploaded_after_conflict_is_dropped_and_deleted(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://testserver",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="j" * 40,
        admin_token="admin-tok",
        web_token="web-tok",
        storage=StorageConfig(backend="local", local_dir=str(tmp_path / "storage")),
    )
    cfg.cache.remote_sync = True
    cfg.ensure_runtime_secrets()
    repo = ProofRepoManager(cfg.github_sync)
    repo.set_static_snapshot("abc12345", {})
    app = create_app(cfg, repo=repo, start_loops=False)
    store: MasterStore = app.state.store
    storage: LocalStorage = app.state.storage
    rt: MasterRuntime = app.state.runtime

    tok = issue_worker_jwt(secret=cfg.jwt_secret, worker_id="grh-1", tier="grh", trust=TrustLevel.TRUSTED)
    job = _create_dummy_job(store, "job-late-conflict", "Conjectures.Cuts.LateConflict")
    # Assign lease to grh-1 so cache-uploaded auth passes
    with store._lock:
        store._conn.execute(
            "UPDATE jobs SET worker_id = 'grh-1', lease_token = 'lease-1', status = 'accepted', archive_status = 'conflict' WHERE job_id = ?",
            (job["job_id"],),
        )
        store._conn.commit()

    ck_dead = "9" * 64
    store.record_job_cache_artifacts(
        job["job_id"], [(ck_dead, ArtifactKind.OLEAN, "Conjectures.Cuts.LateConflict", False)]
    )
    raw = b"late-dead-olean-bytes"
    skey = rt.cache_storage_key(ArtifactKind.OLEAN, ck_dead, "Conjectures.Cuts.LateConflict")
    await storage.put_bytes(skey, raw)

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            f"/api/worker/v1/jobs/{job['job_id']}/cache-uploaded",
            headers={"Authorization": f"Bearer {tok.jwt}"},
            json=CacheUploadedRequest(
                lease_token="lease-1",
                uploaded=[
                    UploadedItem(
                        cache_key=ck_dead,
                        kind=ArtifactKind.OLEAN,
                        module="Conjectures.Cuts.LateConflict",
                        size_bytes=len(raw),
                        sha256=hashlib.sha256(raw).hexdigest(),
                    )
                ],
            ).model_dump(mode="json"),
        )
        assert resp.status_code == 200
        assert resp.json()["registered"] == 0

    # Must NOT be registered, must be deleted from storage, and tombstone recorded
    assert store.lookup_cache_object(ck_dead, ArtifactKind.OLEAN) is None
    assert not (await storage.head(skey))[0]
    keys, _ = store.list_cache_evictions_since(0)
    assert keys == [ck_dead]


@pytest.mark.asyncio
async def test_worker_heartbeat_evicts_conflict_keys_and_preserves_shared_leck_objects(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://testserver",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="j" * 40,
        admin_token="admin-tok",
        web_token="web-tok",
        storage=StorageConfig(backend="local", local_dir=str(tmp_path / "storage")),
    )
    cfg.ensure_runtime_secrets()
    repo = ProofRepoManager(cfg.github_sync)
    repo.set_static_snapshot("abc12345", {})
    app = create_app(cfg, repo=repo, start_loops=False)
    store: MasterStore = app.state.store

    tok = issue_worker_jwt(secret=cfg.jwt_secret, worker_id="grh-1", tier="grh", trust=TrustLevel.TRUSTED)
    wcfg = WorkerConfig(
        master_url="http://testserver",
        worker_jwt=tok.jwt,
        work_dir=str(tmp_path / "work"),
        cache_dir=str(tmp_path / "cache"),
        base_dir=str(tmp_path / "base"),
        mock_executor=True,
    )

    cache = SharedLocalCache(Path(wcfg.cache_dir))
    ck_dead = "a" * 64
    ck_live = "b" * 64
    dead_olean = cache.put_bytes(ArtifactKind.OLEAN, ck_dead, b"dead-olean")
    live_olean = cache.put_bytes(ArtifactKind.OLEAN, ck_live, b"live-olean")

    # Dead key has one unique Leck object + one shared Leck object also referenced by ck_live
    uniq_obj = cache.leck_objects_dir / ("c" * 64)
    uniq_rec = cache.leck_records_dir / f"{'d' * 64}.leck"
    shared_obj = cache.leck_objects_dir / ("e" * 64)
    live_rec = cache.leck_records_dir / f"{'f' * 64}.leck"
    for p in (uniq_obj, uniq_rec, shared_obj, live_rec):
        p.write_bytes(b"payload")
    cache.mark_leck_bundle_installed(ck_dead, [f"objects/{uniq_obj.name}", f"objects/{shared_obj.name}", f"records/{uniq_rec.name}"])
    cache.mark_leck_bundle_installed(ck_live, [f"objects/{shared_obj.name}", f"records/{live_rec.name}"])

    store.record_cache_eviction(ck_dead, ArtifactKind.OLEAN.value, reason="conflict")

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        agent = WorkerAgent(wcfg, http_client=client)
        hb1 = await agent.send_heartbeat_once()
        assert hb1 is not None
        assert hb1.evict_cache_keys == [ck_dead]
        assert hb1.cache_eviction_cursor > 0

        # Dead files removed; live and shared Leck object preserved!
        assert not dead_olean.exists()
        assert not cache.leck_installed_marker_path(ck_dead).exists()
        assert not uniq_obj.exists()
        assert not uniq_rec.exists()
        assert live_olean.exists()
        assert shared_obj.exists()
        assert live_rec.exists()
        assert cache.is_leck_bundle_installed(ck_live) is True

        # Second heartbeat advances cursor -> no duplicate evictions returned
        hb2 = await agent.send_heartbeat_once()
        assert hb2 is not None
        assert hb2.evict_cache_keys == []
        assert cache.get_eviction_cursor() == hb1.cache_eviction_cursor


def test_archive_identity_and_alternative_retention(tmp_path: Path) -> None:
    store = MasterStore(tmp_path / "master.sqlite", tmp_path / "logs")
    for job in ("first", "later", "changed"):
        _create_dummy_job(store, job, "Conjectures.Goldbach.Test")
    db = store._conn
    db.execute("""UPDATE jobs SET task_id='shared', status='accepted', archive_status='pending',
                  bundle_key='bundles/' || job_id, finished_at='2020-01-01'""")
    db.execute("UPDATE jobs SET statement_sha256='different' WHERE job_id='changed'")
    db.execute("""UPDATE jobs SET archive_status='archived', manifest_json='{"entry_sha256":"winner"}'
                  WHERE job_id='first'""")
    db.commit()
    assert {j["job_id"]: j["canonical_sha"] for j in store.list_pending_archives()} == {
        "later": "winner", "changed": None,
    }
    store.mark_job_archived("later", status=ArchiveStatus.ALTERNATIVE)
    store.mark_job_archived("changed", status=ArchiveStatus.DUPLICATE)
    assert {j for j, _ in store.list_expired_job_bundles(1)} == {"first", "changed"}
    db.close()
