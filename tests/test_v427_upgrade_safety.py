"""Regression and integration tests for v4.2.7 smooth-upgrade safety patches."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from goldbach_ci import __version__
from goldbach_ci.master.db import MasterStore, _worker_supports_statement_goal, utc_now
from goldbach_ci.master.git_repo import ProofRepoManager
from goldbach_ci.shared.config import GitHubSyncConfig, WorkerConfig
from goldbach_ci.shared.hashing import sha256_bytes
from goldbach_ci.shared.protocol import JobKind, TrustLevel, WorkerHeartbeatRequest, WorkerJwtClaims
from goldbach_ci.worker.agent import WorkerAgent, _read_disk_package_version
from goldbach_ci.worker.leck_runner import LeckRunner
from goldbach_ci.worker.sandbox import SandboxRunner


def _make_claims(worker_id: str, tier: str = "grh") -> WorkerJwtClaims:
    return WorkerJwtClaims(
        sub=worker_id,
        trust=TrustLevel.TRUSTED,
        tier=tier,
        jti=f"jti-{worker_id}",
        iat=1,
        exp=9_999_999_999,
    )


def test_mixed_version_statement_lease_gating(tmp_path: Path) -> None:
    """Pre-4.2.6 or pre-leck-0.4.0 workers must not lease check_statement jobs, but can still lease proofs."""
    assert _worker_supports_statement_goal("4.2.5", "0.3.6") is False
    assert _worker_supports_statement_goal("4.2.6", "0.3.6") is False
    assert _worker_supports_statement_goal("4.2.5", "0.4.0") is False
    assert _worker_supports_statement_goal("4.2.6", "0.4.0") is True
    assert _worker_supports_statement_goal("4.2.7", "0.4.0") is True
    assert _worker_supports_statement_goal("4.2.7", "mock") is True
    assert _worker_supports_statement_goal("", "") is True

    store = MasterStore(tmp_path / "master.sqlite", tmp_path / "logs")
    try:
        # Register an old 4.2.5 + leck 0.3.6 worker and a new 4.2.7 + leck 0.4.0 worker
        store.record_heartbeat(
            _make_claims("grh-old"),
            WorkerHeartbeatRequest(worker_version="4.2.5", leck_version="0.3.6"),
            lease_timeout_s=300,
        )
        store.record_heartbeat(
            _make_claims("grh-new"),
            WorkerHeartbeatRequest(worker_version="4.2.7", leck_version="0.4.0"),
            lease_timeout_s=300,
        )

        # Queue a check_statement job on grh (e.g., statement with community deps)
        store.create_job(
            job_id="job_stmt_1",
            task_id="T-stmt-1",
            kind=JobKind.CHECK_STATEMENT,
            tier="grh",
            module="",
            entry_file=None,
            frozen_statement="True",
            statement_sha256="a" * 64,
            statement_imports=["Conjectures.Foo"],
            submission_dag={},
            external_dag={"Conjectures.Foo": []},
            external_sources_sha256={"Conjectures.Foo": "b" * 64},
            submitter="alice",
            submitter_github_id=1,
            submitted_at=utc_now(),
            model="",
            harness="",
            harness_version="",
            callback_url=None,
            bundle_key=None,
            bundle_sha256=None,
            file_count=0,
        )

        # Old worker must NOT lease the statement job
        assert (
            store.lease_next_job(worker_id="grh-old", tier="grh", base_snapshot_id=None, lease_timeout_s=300)
            is None
        )

        # Queue a regular verify_proof job -> old worker CAN still lease it!
        store.create_job(
            job_id="job_proof_1",
            task_id="T-proof-1",
            kind=JobKind.VERIFY_PROOF,
            tier="grh",
            module="Conjectures.Bar",
            entry_file="lean/Conjectures/Bar.lean",
            frozen_statement="True",
            statement_sha256="c" * 64,
            statement_imports=[],
            submission_dag={"Conjectures.Bar": []},
            external_dag={},
            external_sources_sha256={},
            submitter="bob",
            submitter_github_id=2,
            submitted_at=utc_now(),
            model="",
            harness="",
            harness_version="",
            callback_url=None,
            bundle_key="bundles/job_proof_1.tar.gz",
            bundle_sha256="d" * 64,
            file_count=1,
        )

        leased_old = store.lease_next_job(
            worker_id="grh-old", tier="grh", base_snapshot_id=None, lease_timeout_s=300
        )
        assert leased_old is not None
        assert leased_old["job_id"] == "job_proof_1"

        # A lost lease response followed by an idle heartbeat must not enable
        # another claim, even when the next job matches the updated capabilities.
        store.record_heartbeat(
            _make_claims("grh-old"), WorkerHeartbeatRequest(worker_version="4.2.7", leck_version="0.4.0"),
            lease_timeout_s=300,
        )
        assert store.lease_next_job(
            worker_id="grh-old", tier="grh", base_snapshot_id=None, lease_timeout_s=300
        ) is None

        # New worker leases the check_statement job cleanly
        leased_new = store.lease_next_job(
            worker_id="grh-new", tier="grh", base_snapshot_id=None, lease_timeout_s=300
        )
        assert leased_new is not None
        assert leased_new["job_id"] == "job_stmt_1"
    finally:
        store.close()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_shallow_fetch_pin_commit_survives_gc_and_dedup(tmp_path: Path) -> None:
    """Real bare-repo test: pinned commit survives shallow `--depth=1` fetch + `git gc --prune=now`."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-b", "main")
    _git(upstream, "config", "user.name", "Test Bot")
    _git(upstream, "config", "user.email", "test@example.com")

    foo = upstream / "lean" / "Conjectures" / "Foo.lean"
    foo.parent.mkdir(parents=True)
    v1_bytes = b"import Mathlib\ntheorem foo_v1 : True := trivial\n"
    foo.write_bytes(v1_bytes)
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-m", "v1")
    sha1 = _git(upstream, "rev-parse", "HEAD")

    mirror_dir = tmp_path / "mirror.git"
    repo = ProofRepoManager(
        GitHubSyncConfig(
            enabled=True,
            remote_url=str(upstream),
            target_branch="main",
            local_git_dir=str(mirror_dir),
        )
    )

    synced_sha1, changed1, _ = repo.sync_and_scan()
    assert synced_sha1 == sha1
    assert changed1 is True

    # Pin sha1 and verify in-memory dedup avoids redundant `git update-ref` calls
    orig_run_git = repo._run_git
    update_ref_calls = 0

    def _counting_run_git(args: list[str], **kwargs):
        nonlocal update_ref_calls
        if args and args[0] == "update-ref" and "-d" not in args:
            update_ref_calls += 1
        return orig_run_git(args, **kwargs)

    repo._run_git = _counting_run_git  # type: ignore[method-assign]
    assert repo.pin_commit(sha1) is True
    assert repo.pin_commit(sha1) is True
    assert repo.pin_commit(sha1) is True
    assert update_ref_calls == 1
    repo._run_git = orig_run_git  # type: ignore[method-assign]

    # Advance upstream by two more commits, modifying and then deleting Foo.lean
    foo.write_bytes(b"import Mathlib\ntheorem foo_v2 : True := trivial\n")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-m", "v2")

    foo.unlink()
    bar = upstream / "lean" / "Conjectures" / "Bar.lean"
    bar.write_bytes(b"import Mathlib\ntheorem bar_v3 : True := trivial\n")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-m", "v3 delete Foo")
    sha3 = _git(upstream, "rev-parse", "HEAD")

    # Shallow fetch moves refs/heads/main to sha3, then aggressive GC runs on the bare mirror
    synced_sha3, changed3, _ = repo.sync_and_scan()
    assert synced_sha3 == sha3
    assert changed3 is True
    _git(mirror_dir, "gc", "--prune=now")

    # Latest main no longer has Foo, but pinned sha1 MUST still resolve exact v1 bytes!
    assert repo.read_module_source("Conjectures.Foo") is None
    pinned_src = repo.read_module_source("Conjectures.Foo", commit_sha=sha1)
    assert pinned_src is not None
    rel, raw, digest = pinned_src
    assert rel == "lean/Conjectures/Foo.lean"
    assert raw == v1_bytes
    assert digest == sha256_bytes(v1_bytes)

    # Pruning inactive pins removes refs/goldbach-ci/pins/<sha1> and clears memory cache
    pruned = repo.prune_pins(active_shas={sha3})
    assert pruned == 1
    assert sha1 not in repo._pinned_shas


def test_warm_goal_env_fast_path_skips_duplicate_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once warmed, subsequent co-located workers hit the fast-path marker in 0ms without spawning leck."""
    base_dir = tmp_path / "base"
    mathlib_dir = base_dir / "lean" / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean"
    mathlib_dir.mkdir(parents=True)
    (mathlib_dir / "Mathlib.olean").write_bytes(b"fake-mathlib-olean")
    goal_env_dir = tmp_path / "goal-env"
    leck_store_dir = tmp_path / "leck-store"

    # Build a fake leck script that creates snapshot.bin + manifest.json and counts invocations
    counter_file = tmp_path / "calls.txt"
    fake_leck = tmp_path / ("fake_leck.cmd" if os.name == "nt" else "fake_leck.sh")
    helper_py = tmp_path / "fake_leck.py"
    helper_py.write_text(
        "import json, pathlib, sys\n"
        f"cf = pathlib.Path({str(counter_file)!r})\n"
        "cf.write_text(str(int(cf.read_text()) + 1) if cf.exists() else '1')\n"
        "args = sys.argv[1:]\n"
        "ged = pathlib.Path(args[args.index('--goal-env-dir') + 1])\n"
        "sd = ged / 'envkey1234567890abcdef'\n"
        "sd.mkdir(parents=True, exist_ok=True)\n"
        "(sd / 'snapshot.bin').write_bytes(b'snap')\n"
        "(sd / 'manifest.json').write_text('{}')\n"
        "print(json.dumps({'env_key': 'envkey1234567890abcdef', 'reused': False, 'snapshot_bytes': 4}))\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        fake_leck.write_text(f'@echo off\n"{sys.executable}" "{helper_py}" %*\n', encoding="utf-8")
    else:
        fake_leck.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper_py}" "$@"\n', encoding="utf-8")
        fake_leck.chmod(0o755)

    runner = LeckRunner(
        sandbox=SandboxRunner(mode="subprocess"),
        lean_bin=str(fake_leck),
        leck_bin=str(fake_leck),
        leck_worker_bin=str(fake_leck),
    )

    ok1, msg1 = asyncio.run(
        runner.warm_goal_env(
            base_dir=base_dir,
            leck_store_dir=leck_store_dir,
            goal_env_dir=goal_env_dir,
        )
    )
    assert ok1 is True, msg1
    assert counter_file.read_text().strip() == "1"

    # Second call (e.g. another co-located worker starting up) must hit fast-path without spawning leck
    ok2, msg2 = asyncio.run(
        runner.warm_goal_env(
            base_dir=base_dir,
            leck_store_dir=leck_store_dir,
            goal_env_dir=goal_env_dir,
        )
    )
    assert ok2 is True
    assert "fast-path" in msg2
    assert counter_file.read_text().strip() == "1"


def test_local_upgrade_drift_prevents_external_worker_crash_loop(tmp_path: Path) -> None:
    """Drift triggers graceful stop ONLY when local disk code or worker.toml leck_bin actually changed."""
    fake_init = tmp_path / "__init__.py"
    fake_init.write_text(f'__version__ = "{__version__}"\n', encoding="utf-8")
    assert _read_disk_package_version(fake_init) == __version__

    cfg_file = tmp_path / "worker.toml"
    cfg_file.write_text(
        'leck_bin = "/opt/leck-0.3.6/bin/leck"\n'
        'leck_worker_bin = "/opt/leck-0.3.6/bin/leck-worker"\n',
        encoding="utf-8",
    )
    cfg = WorkerConfig.load(cfg_file)
    cfg.work_dir = str(tmp_path / "work")
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.base_dir = str(tmp_path / "base")
    cfg.goal_env_dir = str(tmp_path / "goal-env")
    cfg.sandbox = "subprocess"
    cfg.mock_executor = False
    cfg.auto_warm_goal_env = False
    cfg.auto_restart_on_upgrade = True

    agent = WorkerAgent(cfg)
    agent._package_init_path = fake_init

    # 1. Disk matches running process -> NO drift (external un-upgraded node will never restart-loop)
    assert agent._detect_local_upgrade_drift() is None
    assert agent._check_local_upgrade_drift() is False
    assert agent._stop.is_set() is False

    # 2. worker.toml leck_bin changes on disk -> drift detected!
    cfg_file.write_text(
        'leck_bin = "/opt/leck-0.4.0/bin/leck"\n'
        'leck_worker_bin = "/opt/leck-0.4.0/bin/leck-worker"\n',
        encoding="utf-8",
    )
    reason_cfg = agent._detect_local_upgrade_drift()
    assert reason_cfg is not None and "leck_bin" in reason_cfg

    # Restore worker.toml, then simulate `git pull` bumping __version__ on disk
    cfg_file.write_text(
        'leck_bin = "/opt/leck-0.3.6/bin/leck"\n'
        'leck_worker_bin = "/opt/leck-0.3.6/bin/leck-worker"\n',
        encoding="utf-8",
    )
    fake_init.write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    reason_ver = agent._detect_local_upgrade_drift()
    assert reason_ver is not None and "9.9.9" in reason_ver
    assert agent._check_local_upgrade_drift() is True
    assert agent._stop.is_set() is True

    # 3. Disabling auto_restart_on_upgrade suppresses drift
    cfg.auto_restart_on_upgrade = False
    assert agent._detect_local_upgrade_drift() is None


def test_permanent_log_retention_when_zero(tmp_path: Path) -> None:
    """log_retention_days = 0 retains job logs permanently; >0 prunes only expired logs."""
    import time

    from goldbach_ci.master.scheduler import MasterRuntime
    from goldbach_ci.master.storage import LocalStorage
    from goldbach_ci.shared.config import MasterConfig

    logs_dir = tmp_path / "logs"
    jobs_dir = logs_dir / "jobs"
    jobs_dir.mkdir(parents=True)
    old_log = jobs_dir / "old.log"
    new_log = jobs_dir / "new.log"
    old_log.write_text("ancient log\n", encoding="utf-8")
    new_log.write_text("fresh log\n", encoding="utf-8")
    ancient = time.time() - 365 * 86400
    os.utime(old_log, (ancient, ancient))

    cfg = MasterConfig(db_path=str(tmp_path / "m.sqlite"), logs_dir=str(logs_dir), log_retention_days=0)
    assert MasterConfig().log_retention_days == 0
    store = MasterStore(tmp_path / "m.sqlite", logs_dir)
    try:
        storage = LocalStorage(tmp_path / "storage", "http://127.0.0.1:8780", "secret")
        repo = ProofRepoManager(GitHubSyncConfig(enabled=False))
        rt = MasterRuntime(cfg, store, storage, repo)

        # log_retention_days=0 -> never deletes even 1-year-old logs
        assert rt.prune_expired_logs() == 0
        assert old_log.is_file()
        assert new_log.is_file()

        # Positive log_retention_days -> prunes only expired log
        cfg.log_retention_days = 30
        assert rt.prune_expired_logs() == 1
        assert not old_log.exists()
        assert new_log.is_file()
    finally:
        store.close()
