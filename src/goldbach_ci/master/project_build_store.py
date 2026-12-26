"""Durable project DAGs and atomic host reservations."""

from __future__ import annotations

import secrets
import shutil
import time
from graphlib import TopologicalSorter
from typing import Any

from ..shared.protocol import MaintenanceStatusResponse
from .db_schema import MasterStoreBase

PROJECT_BUILD_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_builds (
    id TEXT PRIMARY KEY,
    baseline TEXT NOT NULL,
    memory_mb INTEGER NOT NULL,
    created REAL NOT NULL,
    cancelled INTEGER NOT NULL DEFAULT 0,
    purge_requested INTEGER NOT NULL DEFAULT 0,
    project_name TEXT NOT NULL DEFAULT '',
    project_note TEXT NOT NULL DEFAULT '',
    upstream_git_url TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS project_modules (
    build TEXT NOT NULL REFERENCES project_builds(id) ON DELETE CASCADE,
    module TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    remaining INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    worker TEXT,
    host TEXT,
    token TEXT,
    expires REAL,
    process_deadline REAL,
    artifact_digest TEXT,
    diagnostic TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (build, module)
);
CREATE INDEX IF NOT EXISTS project_ready ON project_modules (state, remaining, rank DESC);
CREATE INDEX IF NOT EXISTS project_leases ON project_modules (expires) WHERE state = 'running';
CREATE INDEX IF NOT EXISTS project_lease_token ON project_modules (token) WHERE state = 'running';
CREATE INDEX IF NOT EXISTS project_host_usage ON project_modules (host) WHERE state = 'running';
CREATE TABLE IF NOT EXISTS project_build_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    build TEXT NOT NULL REFERENCES project_builds(id) ON DELETE CASCADE,
    module TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    diagnostic TEXT NOT NULL DEFAULT '',
    repair TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS project_build_events_build ON project_build_events (build, created DESC);
CREATE TABLE IF NOT EXISTS project_build_workers (
    build TEXT NOT NULL REFERENCES project_builds(id) ON DELETE CASCADE,
    worker TEXT NOT NULL,
    cleaned INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (build, worker)
);
CREATE TABLE IF NOT EXISTS project_edges (
    build TEXT NOT NULL,
    module TEXT NOT NULL,
    dependency TEXT NOT NULL,
    PRIMARY KEY (build, module, dependency),
    FOREIGN KEY (build, module) REFERENCES project_modules(build, module) ON DELETE CASCADE,
    FOREIGN KEY (build, dependency) REFERENCES project_modules(build, module) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS project_dependents ON project_edges (build, dependency);
"""


class ProjectBuildMixin(MasterStoreBase):
    def create_project_build(
        self, build: str, baseline: str, memory_mb: int, graph: dict[str, list[str]], source_digests: dict[str, str],
        checkpoint: dict[str, str] | None = None, *, project_name: str = "", project_note: str = "",
        upstream_git_url: str = "",
    ) -> None:
        seeded = checkpoint or {}
        order = tuple(TopologicalSorter(graph).static_order())
        ranks = dict.fromkeys(graph, 1)
        for name in reversed(order):
            for dep in graph[name]:
                ranks[dep] = max(ranks[dep], ranks[name] + 1)
        with self._lock:
            self._conn.execute(
                """INSERT INTO project_builds
                   (id,baseline,memory_mb,created,project_name,project_note,upstream_git_url)
                   VALUES (?,?,?,?,?,?,?)""",
                (build, baseline, memory_mb, time.time(), project_name, project_note, upstream_git_url),
            )
            self._conn.executemany(
                """INSERT INTO project_modules (build,module,source_digest,remaining,rank,state,artifact_digest)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    (build, name, source_digests[name], sum(dep not in seeded for dep in deps), ranks[name],
                     "done" if name in seeded else "queued", seeded.get(name))
                    for name, deps in graph.items()
                ),
            )
            self._conn.executemany(
                "INSERT INTO project_edges (build,module,dependency) VALUES (?,?,?)",
                ((build, name, dep) for name, deps in graph.items() for dep in deps),
            )
            self._conn.commit()

    def _finish_project_module(
        self, build: str, module: str, state: str, diagnostic: str, digest: str | None = None,
    ) -> None:
        row = self._conn.execute(
            "SELECT attempts FROM project_modules WHERE build=? AND module=?", (build, module),
        ).fetchone()
        self._conn.execute(
            """UPDATE project_modules SET state=?, diagnostic=?, artifact_digest=?,
               token=NULL,expires=NULL,process_deadline=NULL WHERE build=? AND module=?""",
            (state, diagnostic, digest, build, module),
        )
        self._conn.execute(
            """INSERT INTO project_build_events
               (build,module,attempt,kind,diagnostic,created) VALUES (?,?,?,?,?,?)""",
            (build, module, int(row["attempts"]) if row else 0, "compile_result", diagnostic, time.time()),
        )
        if state == "done":
            self._conn.execute(
                """UPDATE project_modules SET remaining=remaining-1 WHERE build=? AND state='queued' AND module IN
                   (SELECT module FROM project_edges WHERE build=? AND dependency=?)""",
                (build, build, module),
            )
        if state == "failed":
            self._conn.execute(
                """WITH RECURSIVE blocked(module) AS (
                       SELECT module FROM project_edges WHERE build=? AND dependency=?
                       UNION
                       SELECT e.module FROM project_edges e JOIN blocked b ON b.module=e.dependency WHERE e.build=?
                   )
                   UPDATE project_modules SET state='blocked', diagnostic=?
                   WHERE build=? AND state='queued' AND module IN (SELECT module FROM blocked)""",
                (build, module, build, f"dependency failed: {module}", build),
            )

    def _reap_project_leases(self, now: float, max_attempts: int) -> None:
        rows = self._conn.execute(
            """SELECT m.build,m.module,m.attempts,m.process_deadline,b.cancelled FROM project_modules m JOIN project_builds b ON b.id=m.build
               WHERE m.state='running' AND m.expires<=?""",
            (now,),
        ).fetchall()
        for row in rows:
            timed_out = row["process_deadline"] <= now
            state = "queued"
            if row["cancelled"]:
                state = "cancelled"
            elif timed_out or row["attempts"] >= max_attempts:
                state = "failed"
            diagnostic = "module wall-clock deadline exceeded" if timed_out else "worker lease expired"
            self._finish_project_module(row["build"], row["module"], state, diagnostic)

    def reap_project_leases(self, max_attempts: int) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._reap_project_leases(time.time(), max_attempts)
            self._conn.commit()

    def claim_project_module(
        self, *, worker: str, host: str, baseline: str, cpus: int, host_memory_mb: int, worker_memory_mb: int,
        available_memory_mb: int, lanes: int, ttl: int, timeout: int, max_attempts: int,
        sampled_memory_budget_mb: int | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            self._reap_project_leases(now, max_attempts)
            drained = self._conn.execute("SELECT drain_requested FROM workers WHERE worker_id=?", (worker,)).fetchone()
            if self.is_maintenance_enabled() or (drained and drained[0]):
                self._conn.commit()
                return None
            running = self._conn.execute(
                """SELECT COUNT(*),COALESCE(SUM(b.memory_mb),0),COALESCE(SUM(m.worker=?),0),
                   COALESCE(SUM(CASE WHEN m.worker=? THEN b.memory_mb ELSE 0 END),0) FROM project_modules m
                   JOIN project_builds b ON m.build=b.id WHERE m.host=? AND m.state='running'""",
                (worker, worker, host),
            ).fetchone()
            budget = min(host_memory_mb - running[1], worker_memory_mb - running[3], available_memory_mb)
            if sampled_memory_budget_mb is not None:
                budget = min(budget, sampled_memory_budget_mb - running[1])
            if running[0] >= cpus or running[2] >= lanes or budget < 256:
                self._conn.commit()
                return None
            row = self._conn.execute(
                """SELECT m.*,b.memory_mb FROM project_modules m JOIN project_builds b ON b.id=m.build
                   WHERE m.state='queued' AND m.remaining=0 AND b.cancelled=0 AND b.baseline=? AND b.memory_mb<=?
                   ORDER BY b.created,m.rank DESC,m.module LIMIT 1""",
                (baseline, budget),
            ).fetchone()
            if row is None:
                self._conn.commit()
                return None
            token = secrets.token_urlsafe(24)
            self._conn.execute(
                """UPDATE project_modules SET state='running',attempts=attempts+1,worker=?,host=?,
                   token=?,expires=?,process_deadline=? WHERE build=? AND module=?""",
                (worker, host, token, now + ttl, now + timeout, row["build"], row["module"]),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO project_build_workers (build,worker) VALUES (?,?)", (row["build"], worker),
            )
            deps = self._conn.execute(
                """WITH RECURSIVE closure(module) AS (
                       SELECT dependency FROM project_edges WHERE build=? AND module=?
                       UNION
                       SELECT e.dependency FROM project_edges e JOIN closure c ON c.module=e.module WHERE e.build=?
                   )
                   SELECT m.module,m.artifact_digest AS digest FROM project_modules m JOIN closure c USING(module)
                   WHERE m.build=? ORDER BY m.module""",
                (row["build"], row["module"], row["build"], row["build"]),
            ).fetchall()
            self._conn.commit()
            return {**dict(row), "token": token, "dependencies": [dict(dep) for dep in deps]}

    def _active_project_lease(self, worker: str, token: str) -> Any:
        return self._conn.execute(
            """SELECT m.*, b.cancelled FROM project_modules m JOIN project_builds b ON b.id=m.build
               WHERE m.token=? AND m.worker=? AND m.state='running' AND m.expires>?""",
            (token, worker, time.time()),
        ).fetchone()

    def project_lease(self, worker: str, token: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._active_project_lease(worker, token)
            return dict(row) if row else None

    def renew_project_lease(self, worker: str, token: str, ttl: int) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._active_project_lease(worker, token)
            if not row or row["cancelled"] or row["process_deadline"] <= time.time():
                return False
            self._conn.execute(
                "UPDATE project_modules SET expires=? WHERE token=?", (time.time() + ttl, token),
            )
            self._conn.commit()
            return True

    def finish_project_lease(
        self, worker: str, token: str, state: str, diagnostic: str, max_attempts: int, digest: str | None = None,
    ) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._active_project_lease(worker, token)
            if not row:
                return False
            if state == "done" and (row["cancelled"] or row["process_deadline"] <= time.time()):
                return False
            if row["cancelled"]:
                state = "cancelled"
            elif row["process_deadline"] <= time.time():
                state, diagnostic = "failed", "module wall-clock deadline exceeded"
            elif state in ("retry", "cancelled"):
                state = "queued" if row["attempts"] < max_attempts else "failed"
            self._finish_project_module(row["build"], row["module"], state, diagnostic, digest)
            self._conn.commit()
            return True

    def project_artifacts(self, build: str) -> list[tuple[str, str]]:
        with self._lock:
            return [
                (row["module"], row["artifact_digest"])
                for row in self._conn.execute(
                    """SELECT m.module,m.artifact_digest FROM project_modules m JOIN project_builds b ON b.id=m.build
                       WHERE m.build=? AND m.state='done' AND b.purge_requested=0 ORDER BY m.module""", (build,),
                )
            ]

    def project_dependency_digest(self, build: str, module: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT artifact_digest FROM project_modules WHERE build=? AND module=? AND state='done'",
                (build, module),
            ).fetchone()
            return row[0] if row else None

    def cancel_project_build(self, build: str, *, purge: bool = False) -> bool:
        with self._lock:
            found = self._conn.execute(
                "UPDATE project_builds SET cancelled=1,purge_requested=MAX(purge_requested,?) WHERE id=?",
                (int(purge), build),
            ).rowcount > 0
            self._conn.execute(
                "UPDATE project_modules SET state='cancelled' WHERE build=? AND state='queued'", (build,),
            )
            self._conn.commit()
            return found

    def project_build_detail(
        self, build: str, *, limit: int = 100, offset: int = 0, state: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM project_builds WHERE id=?", (build,)).fetchone()
            if row is None:
                return None
            modules = self._conn.execute(
                """SELECT module,state,worker,host,attempts,diagnostic,artifact_digest FROM project_modules
                   WHERE build=? AND (? IS NULL OR state=?) ORDER BY module LIMIT ? OFFSET ?""",
                (build, state, state, limit, offset),
            ).fetchall()
            counts = dict(self._conn.execute(
                "SELECT state,COUNT(*) FROM project_modules WHERE build=? GROUP BY state", (build,),
            ).fetchall())
            pending = self._project_pending_workers(build) if row["purge_requested"] else []
        return {**dict(row), "counts": counts, "modules": [dict(module) for module in modules],
                "purge_pending_workers": pending}

    def record_project_build_event(
        self, build: str, *, module: str, kind: str, diagnostic: str, repair: str, actor: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            found = self._conn.execute("SELECT 1 FROM project_builds WHERE id=?", (build,)).fetchone()
            if found is None:
                return None
            attempt = self._conn.execute(
                "SELECT attempts FROM project_modules WHERE build=? AND module=?", (build, module),
            ).fetchone() if module else None
            cursor = self._conn.execute(
                """INSERT INTO project_build_events
                   (build,module,attempt,kind,diagnostic,repair,actor,created)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (build, module, int(attempt["attempts"]) if attempt else 0, kind, diagnostic, repair, actor, time.time()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM project_build_events WHERE event_id=?", (cursor.lastrowid,),
            ).fetchone()
            return dict(row) if row else None

    def list_project_build_events(
        self, build: str, *, limit: int = 100, offset: int = 0, module: str | None = None,
    ) -> tuple[list[dict[str, Any]], int] | None:
        with self._lock:
            if self._conn.execute("SELECT 1 FROM project_builds WHERE id=?", (build,)).fetchone() is None:
                return None
            rows = self._conn.execute(
                """SELECT * FROM project_build_events
                   WHERE build=? AND (? IS NULL OR module=?)
                   ORDER BY created DESC, event_id DESC LIMIT ? OFFSET ?""",
                (build, module, module, limit, offset),
            ).fetchall()
            total = self._conn.execute(
                "SELECT COUNT(*) FROM project_build_events WHERE build=? AND (? IS NULL OR module=?)",
                (build, module, module),
            ).fetchone()[0]
            return [dict(row) for row in rows], int(total)

    def list_project_builds(self, limit: int, offset: int) -> list[dict[str, Any]]:
        with self._lock:
            builds = self._conn.execute(
                "SELECT * FROM project_builds ORDER BY created DESC LIMIT ? OFFSET ?", (limit, offset),
            ).fetchall()
            return [
                {
                    **dict(build),
                    "counts": dict(self._conn.execute(
                        "SELECT state,COUNT(*) FROM project_modules WHERE build=? GROUP BY state", (build["id"],),
                    ).fetchall()),
                    "purge_pending_workers": self._project_pending_workers(build["id"]) if build["purge_requested"] else [],
                }
                for build in builds
            ]

    def build_maintenance_status(self) -> MaintenanceStatusResponse:
        with self._lock:
            status = super().build_maintenance_status()
            counts = dict(self._conn.execute(
                "SELECT state, COUNT(*) FROM project_modules WHERE state IN ('queued','running') GROUP BY state",
            ).fetchall())
        running = status.jobs_running + counts.get("running", 0)
        return status.model_copy(update={
            "jobs_running": running,
            "jobs_queued": status.jobs_queued + counts.get("queued", 0),
            "safe_to_reboot": running == 0,
        })

    def project_host_usage(self) -> dict[str, Any]:
        with self._lock:
            return {
                row["host"]: {"cpus": row["cpus"], "memory_mb": row["memory_mb"]}
                for row in self._conn.execute(
                    """SELECT m.host,COUNT(*) AS cpus,SUM(b.memory_mb) AS memory_mb FROM project_modules m
                       JOIN project_builds b ON b.id=m.build WHERE m.state='running' GROUP BY m.host"""
                ).fetchall()
            }

    def _project_pending_workers(self, build: str) -> list[str]:
        return [
            row[0] for row in self._conn.execute(
                "SELECT worker FROM project_build_workers WHERE build=? AND cleaned=0 ORDER BY worker", (build,),
            )
        ]

    def project_worker_purges(self, worker: str) -> list[str]:
        with self._lock:
            return [row[0] for row in self._conn.execute(
                """SELECT p.build FROM project_build_workers p JOIN project_builds b ON b.id=p.build
                   WHERE p.worker=? AND p.cleaned=0 AND b.purge_requested=1 AND NOT EXISTS
                   (SELECT 1 FROM project_modules m WHERE m.build=p.build AND m.worker=p.worker AND m.state='running')""",
                (worker,),
            )]

    def ack_project_worker_purge(self, build: str, worker: str) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE project_build_workers SET cleaned=1 WHERE build=? AND worker=? AND
                   EXISTS (SELECT 1 FROM project_builds b WHERE b.id=? AND b.purge_requested=1) AND NOT EXISTS
                   (SELECT 1 FROM project_modules m WHERE m.build=? AND m.worker=? AND m.state='running')""",
                (build, worker, build, build, worker),
            )
            self._conn.commit()

    def purge_project_builds(self) -> None:
        with self._lock:
            ready = self._conn.execute(
                """SELECT id FROM project_builds b WHERE b.purge_requested=1 AND NOT EXISTS
                   (SELECT 1 FROM project_modules m WHERE m.build=b.id AND m.state='running')"""
            ).fetchall()
        for (build,) in ready:
            try:
                shutil.rmtree(self.db_path.parent / "background-builds" / build)
            except FileNotFoundError:
                pass
            with self._lock:
                self._conn.execute(
                    """DELETE FROM project_builds WHERE id=? AND purge_requested=1 AND NOT EXISTS
                       (SELECT 1 FROM project_build_workers WHERE build=? AND cleaned=0)""", (build, build),
                )
                self._conn.commit()
