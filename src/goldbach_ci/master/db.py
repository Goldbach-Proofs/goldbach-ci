"""SQLite WAL state store for Goldbach CI Master (modular domain mixins)."""

from __future__ import annotations

from pathlib import Path

from .db_analytics import AnalyticsMixin
from .db_cache import CacheAndOutboxMixin
from .db_jobs import JobsMixin
from .db_schema import (
    MIN_STATEMENT_LECK_VERSION,
    MIN_STATEMENT_WORKER_VERSION,
    SCHEMA_SQL,
    MasterStoreBase,
    _parse_semver_tuple,
    _worker_supports_statement_goal,
    parse_dt,
    utc_iso,
    utc_now,
)
from .db_workers import WorkersMixin
from .project_build_store import PROJECT_BUILD_SCHEMA, ProjectBuildMixin

__all__ = [
    "MIN_STATEMENT_LECK_VERSION",
    "MIN_STATEMENT_WORKER_VERSION",
    "SCHEMA_SQL",
    "MasterStore",
    "_parse_semver_tuple",
    "_worker_supports_statement_goal",
    "parse_dt",
    "utc_iso",
    "utc_now",
]


class MasterStore(
    JobsMixin,
    WorkersMixin,
    CacheAndOutboxMixin,
    AnalyticsMixin,
    ProjectBuildMixin,
    MasterStoreBase,
):
    """Unified SQLite WAL state store composed from domain mixins."""

    def __init__(self, db_path: Path, logs_dir: Path) -> None:
        super().__init__(db_path, logs_dir)
        with self._lock:
            self._conn.executescript(PROJECT_BUILD_SCHEMA)
            for column in ("project_name", "project_note", "upstream_git_url"):
                columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(project_builds)")}
                if column not in columns:
                    self._conn.execute(
                        f"ALTER TABLE project_builds ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
