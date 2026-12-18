"""Repeat single-process OOM cooldown and same-tier high-memory routing.

Implements two SQLite-backed, expirable cooldown layers:
1. Exact input digest: ``(task_id, input_digest, toolchain, tier, phase)``
2. Submitter-scoped soft backoff: ``(submitter_key, task_id, tier, toolchain)``
   so trivial 1-line edits cannot bypass cooldown indefinitely without affecting
   other submitters working on the same task.

Policy invariants:
- Only *confirmed* single-process resource failures (``confirmed_single_oom=True``)
  increment failure counters. Unconfirmed raw SIGKILL / unknown terminations do not.
- A successful ``ACCEPTED`` completion resets cooldown state for that exact input
  and submitter-scoped task key.
- High-memory redirection is strictly **same-tier** (never escalates ``standard`` to
  ``grh``) and only targets online, non-draining, same-tier workers with verified
  free RAM above ``redirect_min_free_mb`` and greater than the last failing worker's
  total memory, bounded by ``max_redirects``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from ..shared.config import OomCooldownConfig


@dataclass(frozen=True)
class CooldownDecision:
    allow: bool
    reason: str
    retry_after_s: int = 0
    redirect_target_worker_id: str | None = None


def compute_input_digest(job_row: dict[str, Any] | sqlite3.Row) -> str:
    """Compute a deterministic digest of a job's bundle and transitive external sources."""
    h = hashlib.sha256()
    bundle_sha = str(job_row["bundle_sha256"] or "")
    stmt_sha = str(job_row["statement_sha256"] or "")
    ext_raw = str(job_row["external_sources_sha256_json"] or "{}")
    try:
        ext_norm = json.dumps(json.loads(ext_raw), sort_keys=True, separators=(",", ":"))
    except Exception:
        ext_norm = ext_raw
    module = str(job_row["module"] or "")
    h.update(f"v1\0{module}\0{bundle_sha}\0{stmt_sha}\0{ext_norm}".encode())
    return h.hexdigest()


def submitter_key_from_row(job_row: dict[str, Any] | sqlite3.Row) -> str:
    gh_id = job_row["submitter_github_id"]
    if gh_id is not None:
        return f"gh:{int(gh_id)}"
    return f"sub:{str(job_row['submitter'] or '').strip().lower()}"


def _make_key(scope: str, *parts: str) -> str:
    raw = "\0".join([scope, *parts])
    return f"{scope}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def exact_state_key(task_id: str, input_digest: str, toolchain: str, tier: str, phase: str) -> str:
    return _make_key("exact", task_id, input_digest, toolchain, tier, phase)


def submitter_state_key(submitter_key: str, task_id: str, tier: str, toolchain: str) -> str:
    return _make_key("sub", submitter_key, task_id, tier, toolchain)


def purge_expired_cooldowns(conn: sqlite3.Connection, now_ts: float | None = None) -> int:
    now = time.time() if now_ts is None else now_ts
    cur = conn.execute("DELETE FROM oom_cooldown_state WHERE expires_at <= ?", (now,))
    return int(cur.rowcount or 0)


def record_confirmed_single_oom(
    conn: sqlite3.Connection,
    cfg: OomCooldownConfig,
    *,
    job_row: dict[str, Any] | sqlite3.Row,
    phase: str,
    toolchain: str,
    worker_id: str,
    worker_mem_total_mb: int,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Increment exact and submitter-soft cooldown counters for a confirmed single-process OOM."""
    now = time.time() if now_ts is None else now_ts
    task_id = str(job_row["task_id"] or "")
    tier = str(job_row["tier"] or "")
    sub_key = submitter_key_from_row(job_row)
    digest = compute_input_digest(job_row)
    exp = now + cfg.state_ttl_s
    ek = exact_state_key(task_id, digest, toolchain, tier, phase or "compiling")
    sk = submitter_state_key(sub_key, task_id, tier, toolchain)

    def _bump(state_key: str, scope: str, threshold: int, base_s: int, max_s: int) -> tuple[int, float]:
        row = conn.execute(
            "SELECT fail_count, redirect_count, last_worker_mem_mb FROM oom_cooldown_state WHERE state_key = ?",
            (state_key,),
        ).fetchone()
        prev_cnt = int(row["fail_count"]) if row is not None else 0
        prev_red = int(row["redirect_count"]) if row is not None else 0
        prev_mem = int(row["last_worker_mem_mb"]) if row is not None else 0
        new_cnt = prev_cnt + 1
        max_mem = max(prev_mem, int(worker_mem_total_mb or 0))
        if new_cnt >= threshold:
            backoff = min(max_s, base_s * (2 ** min(10, new_cnt - threshold)))
            until = now + backoff
        else:
            until = 0.0
        conn.execute(
            """
            INSERT INTO oom_cooldown_state (
                state_key, scope, task_id, submitter_key, input_digest, toolchain, tier, phase,
                fail_count, redirect_count, last_worker_id, last_worker_mem_mb,
                cooldown_until, updated_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(state_key) DO UPDATE SET
                fail_count = excluded.fail_count,
                redirect_count = excluded.redirect_count,
                last_worker_id = excluded.last_worker_id,
                last_worker_mem_mb = excluded.last_worker_mem_mb,
                cooldown_until = excluded.cooldown_until,
                updated_at = excluded.updated_at,
                expires_at = excluded.expires_at
            """,
            (
                state_key,
                scope,
                task_id,
                sub_key,
                digest if scope == "exact" else "",
                toolchain,
                tier,
                phase if scope == "exact" else "",
                new_cnt,
                prev_red,
                worker_id,
                max_mem,
                until,
                now,
                exp,
            ),
        )
        return new_cnt, until

    e_cnt, e_until = _bump(ek, "exact", cfg.exact_threshold, cfg.exact_cooldown_base_s, cfg.exact_cooldown_max_s)
    s_cnt, s_until = _bump(
        sk,
        "submitter",
        cfg.submitter_soft_threshold,
        cfg.submitter_soft_cooldown_s,
        cfg.exact_cooldown_max_s,
    )
    return {
        "exact_key": ek,
        "exact_fail_count": e_cnt,
        "exact_cooldown_until": e_until,
        "submitter_key": sk,
        "submitter_fail_count": s_cnt,
        "submitter_cooldown_until": s_until,
    }


def reset_cooldown_on_success(
    conn: sqlite3.Connection,
    *,
    job_row: dict[str, Any] | sqlite3.Row,
    toolchain: str,
) -> int:
    """Clear cooldown rows matching this task/input/submitter after an ACCEPTED run."""
    task_id = str(job_row["task_id"] or "")
    tier = str(job_row["tier"] or "")
    sub_key = submitter_key_from_row(job_row)
    digest = compute_input_digest(job_row)
    cur = conn.execute(
        """
        DELETE FROM oom_cooldown_state
        WHERE task_id = ? AND tier = ? AND toolchain = ?
          AND ((scope = 'exact' AND input_digest = ?) OR (scope = 'submitter' AND submitter_key = ?))
        """,
        (task_id, tier, toolchain, digest, sub_key),
    )
    return int(cur.rowcount or 0)


def clear_cooldown(
    conn: sqlite3.Connection,
    *,
    task_id: str | None = None,
    state_key: str | None = None,
    submitter_key: str | None = None,
) -> int:
    """Manually clear cooldown entries by state_key, task_id, or submitter_key."""
    if state_key:
        cur = conn.execute("DELETE FROM oom_cooldown_state WHERE state_key = ?", (state_key,))
        return int(cur.rowcount or 0)
    clauses: list[str] = []
    params: list[Any] = []
    if task_id:
        clauses.append("task_id = ?")
        params.append(task_id)
    if submitter_key:
        clauses.append("submitter_key = ?")
        params.append(submitter_key)
    if not clauses:
        return 0
    cur = conn.execute(f"DELETE FROM oom_cooldown_state WHERE {' AND '.join(clauses)}", params)
    return int(cur.rowcount or 0)


def find_same_tier_high_mem_worker(
    conn: sqlite3.Connection,
    cfg: OomCooldownConfig,
    *,
    tier: str,
    last_worker_id: str,
    last_worker_mem_mb: int,
    now_ts: float | None = None,
) -> str | None:
    """Find an online, non-draining, strictly same-tier worker with higher RAM and free headroom.

    NEVER crosses tier boundaries (e.g. ``standard`` will never select a ``grh`` worker).
    """
    now = time.time() if now_ts is None else now_ts
    min_hb = now - cfg.worker_stale_s
    min_total = int(max(last_worker_mem_mb * cfg.redirect_min_margin_ratio, last_worker_mem_mb + 4096))
    rows = conn.execute(
        """
        SELECT worker_id, mem_total_mb, mem_used_mb, active_job_id
        FROM workers
        WHERE tier = ?
          AND status IN ('online', 'idle')
          AND drain_requested = 0
          AND last_heartbeat_at >= ?
          AND worker_id != ?
          AND mem_total_mb >= ?
          AND (mem_total_mb - mem_used_mb) >= ?
        ORDER BY (active_job_id IS NULL) DESC, (mem_total_mb - mem_used_mb) DESC, mem_total_mb DESC
        LIMIT 1
        """,
        (tier, min_hb, last_worker_id, min_total, cfg.redirect_min_free_mb),
    ).fetchall()
    return str(rows[0]["worker_id"]) if rows else None


def evaluate_candidate_for_worker(
    conn: sqlite3.Connection,
    cfg: OomCooldownConfig,
    *,
    job_row: dict[str, Any] | sqlite3.Row,
    worker_id: str,
    worker_tier: str,
    toolchain: str,
    now_ts: float | None = None,
    record_redirect: bool = False,
) -> CooldownDecision:
    """Check whether `worker_id` (in `worker_tier`) may lease `job_row` under cooldown policy."""
    if not cfg.enabled:
        return CooldownDecision(allow=True, reason="disabled")
    if str(job_row["kind"] or "") == "build_base_snapshot":
        return CooldownDecision(allow=True, reason="exempt_base_snapshot")
    tier = str(job_row["tier"] or "")
    if worker_tier != tier:
        return CooldownDecision(allow=False, reason="tier_mismatch")

    now = time.time() if now_ts is None else now_ts
    task_id = str(job_row["task_id"] or "")
    sub_key = submitter_key_from_row(job_row)
    digest = compute_input_digest(job_row)

    # Check exact input matches across any phase (compiling / replaying).
    exact_rows = conn.execute(
        """
        SELECT state_key, fail_count, redirect_count, last_worker_id, last_worker_mem_mb, cooldown_until, phase
        FROM oom_cooldown_state
        WHERE scope = 'exact' AND task_id = ? AND input_digest = ? AND toolchain = ? AND tier = ?
          AND expires_at > ? AND cooldown_until > ?
        ORDER BY cooldown_until DESC
        LIMIT 1
        """,
        (task_id, digest, toolchain, tier, now, now),
    ).fetchall()
    if exact_rows:
        er = exact_rows[0]
        retry_s = max(1, int(round(float(er["cooldown_until"]) - now)))
        redirects = int(er["redirect_count"] or 0)
        if redirects < cfg.max_redirects:
            target = find_same_tier_high_mem_worker(
                conn,
                cfg,
                tier=tier,
                last_worker_id=str(er["last_worker_id"] or ""),
                last_worker_mem_mb=int(er["last_worker_mem_mb"] or 0),
                now_ts=now,
            )
            if target is not None:
                if target == worker_id:
                    if record_redirect:
                        conn.execute(
                            "UPDATE oom_cooldown_state SET redirect_count = redirect_count + 1, updated_at = ? WHERE state_key = ?",
                            (now, er["state_key"]),
                        )
                    return CooldownDecision(allow=True, reason="same_tier_high_mem_redirect", redirect_target_worker_id=target)
                return CooldownDecision(
                    allow=False,
                    reason="deferred_for_same_tier_high_mem_worker",
                    retry_after_s=retry_s,
                    redirect_target_worker_id=target,
                )
        return CooldownDecision(allow=False, reason="exact_input_oom_cooldown", retry_after_s=retry_s)

    # Check submitter-scoped soft backoff (only blocks the same submitter on the same task).
    sub_row = conn.execute(
        """
        SELECT fail_count, cooldown_until FROM oom_cooldown_state
        WHERE scope = 'submitter' AND submitter_key = ? AND task_id = ? AND tier = ? AND toolchain = ?
          AND expires_at > ? AND cooldown_until > ?
        LIMIT 1
        """,
        (sub_key, task_id, tier, toolchain, now, now),
    ).fetchone()
    if sub_row is not None:
        retry_s = max(1, int(round(float(sub_row["cooldown_until"]) - now)))
        return CooldownDecision(allow=False, reason="submitter_task_soft_cooldown", retry_after_s=retry_s)

    return CooldownDecision(allow=True, reason="ok")
