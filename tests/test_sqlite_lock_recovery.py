"""Regression tests for SQLite WAL lock contention recovery in MasterStore."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from goldbach_ci.master.db import MasterStore
from goldbach_ci.shared.protocol import ArtifactKind


def test_master_store_recovers_after_transient_external_write_lock(tmp_path: Path) -> None:
    """MasterStore must not get permanently wedged on SQLITE_BUSY_SNAPSHOT after lock contention.

    Reproduces the production failure mode where an external writer (such as
    `prewarm_cache.py`) holds a write transaction longer than `busy_timeout`,
    causing a MasterStore write to raise `OperationalError: database is locked`,
    and then commits. Subsequent MasterStore writes must immediately succeed.
    """
    db_path = tmp_path / "master.sqlite"
    store = MasterStore(db_path, tmp_path / "logs")
    try:
        # Shrink busy_timeout for a fast deterministic test.
        with store._lock:
            store._conn.execute("PRAGMA busy_timeout = 100;")

        # Simulate an external process holding an IMMEDIATE write transaction.
        ext = sqlite3.connect(str(db_path), timeout=5.0, isolation_level="IMMEDIATE")
        try:
            ext.execute("PRAGMA busy_timeout = 5000;")
            ext.execute(
                "INSERT INTO cache_objects("
                "cache_key, kind, module, base_snapshot_id, storage_key, size_bytes, sha256, status, created_at"
                ") VALUES ('k_ext', 'olean', 'Mod.Ext', '', 's/ext', 123, 'abc', 'available', '2026-12-13T00:00:00Z')"
            )

            # While `ext` holds the write lock, MasterStore write times out cleanly.
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                store.set_kv("probe_during_lock", "v1")

            # Critical invariant: `_TransactionLock` must not leave an uncommitted transaction open.
            assert store._conn.in_transaction is False

            # External writer commits, advancing WAL head.
            ext.commit()
        finally:
            ext.close()

        # Next write on MasterStore must succeed immediately (no permanent SQLITE_BUSY_SNAPSHOT wedge).
        store.set_kv("probe_after_lock", "v2")
        assert store.get_kv("probe_after_lock") == "v2"

        # And the externally-committed row is visible.
        hit = store.lookup_cache_object("k_ext", ArtifactKind.OLEAN)
        assert hit is not None
        assert hit["module"] == "Mod.Ext"
    finally:
        store.close()
