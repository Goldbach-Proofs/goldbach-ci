"""Status aggregation and percentile analytics for MasterStore."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from .. import __version__
from ..shared.config import MasterConfig
from ..shared.libraries import PACKS
from ..shared.protocol import (
    AdminOverviewResponse,
    AdminStorageTelemetryResponse,
    AdminWorkloadAnalyticsResponse,
    DurationBinStats,
    ErrorCountItem,
    HostHistoryPoint,
    HostTelemetryView,
    HourlyBucket,
    OssCacheDailyUpload,
    OssInventoryKindStats,
    OssTrafficCategoryStats,
    OssTrafficDailyPoint,
    OssTrafficDeltaItem,
    OssTrafficHourlyPoint,
    OssTrafficSourceStats,
    OssTrafficWindowSummary,
    PublicStatusResponse,
    PublicTierSummary,
    StageComputeBreakdown,
    StageLatencySummary,
    WorkloadClassStats,
    WorkloadScatterPoint,
)
from .db_schema import (
    utc_iso,
    utc_now,
)


def _summarize_oss_window(
    *,
    get_bytes: int,
    get_ops: int,
    put_bytes: int,
    put_ops: int,
    head_ops: int,
    delete_ops: int,
    local_saved_bytes: int,
    local_saved_ops: int,
) -> OssTrafficWindowSummary:
    denom = local_saved_bytes + get_bytes
    ratio = round(local_saved_bytes / denom, 4) if denom > 0 else None
    return OssTrafficWindowSummary(
        get_bytes=get_bytes,
        get_ops=get_ops,
        put_bytes=put_bytes,
        put_ops=put_ops,
        head_ops=head_ops,
        delete_ops=delete_ops,
        local_saved_bytes=local_saved_bytes,
        local_saved_ops=local_saved_ops,
        local_offload_ratio=ratio,
    )


class AnalyticsMixin:
    @staticmethod
    def _percentile(sorted_vals: list[int], pct: float) -> int | None:
        if not sorted_vals:
            return None
        idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * pct)))
        return sorted_vals[idx]

    @staticmethod
    def _percentile_f(sorted_vals: list[float], pct: float) -> float | None:
        if not sorted_vals:
            return None
        idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * pct)))
        return round(sorted_vals[idx], 1)

    def _collect_host_telemetry(
        self, workers: Sequence[sqlite3.Row]
    ) -> tuple[list[HostTelemetryView], dict[str, list[HostHistoryPoint]]]:
        host_groups: dict[str, list[sqlite3.Row]] = {}
        for w in workers:
            if w["status"] == "offline":
                continue
            hkey = (w["hostname"] or "").strip() or str(w["worker_id"])
            host_groups.setdefault(hkey, []).append(w)

        hosts: list[HostTelemetryView] = []
        for hname in sorted(host_groups.keys()):
            group = host_groups[hname]
            freshest = max(group, key=lambda r: float(r["last_heartbeat_at"]))
            zram_src = max(
                (r for r in group if float(r["zram_total_mb"] or 0.0) > 0.0),
                key=lambda r: float(r["last_heartbeat_at"]),
                default=freshest,
            )
            slice_src = max(
                (r for r in group if float(r["slice_mem_max_mb"] or 0.0) > 0.0),
                key=lambda r: float(r["last_heartbeat_at"]),
                default=freshest,
            )
            storage_src = max(
                (r for r in group if float(r["disk_total_gb"] or 0.0) > 0.0),
                key=lambda r: float(r["last_heartbeat_at"]),
                default=freshest,
            )
            host_tiers = list(dict.fromkeys(str(r["tier"]) for r in group))
            hosts.append(
                HostTelemetryView(
                    hostname=hname,
                    workers_online=len(group),
                    workers_busy=sum(1 for r in group if r["active_job_id"]),
                    tiers=host_tiers,
                    cpu_cores=int(freshest["cpu_cores"]),
                    cpu_pct=float(freshest["cpu_pct"]),
                    mem_used_mb=int(freshest["mem_used_mb"]),
                    mem_total_mb=int(freshest["mem_total_mb"]),
                    disk_free_gb=float(storage_src["disk_free_gb"]),
                    disk_total_gb=float(storage_src["disk_total_gb"] or 0.0),
                    disk_used_gb=float(storage_src["disk_used_gb"] or 0.0),
                    disk_min_free_gb=float(storage_src["disk_min_free_gb"] or 0.0),
                    cache_total_gb=float(storage_src["cache_total_gb"] or 0.0),
                    cache_max_gb=float(storage_src["cache_max_gb"] or 0.0),
                    cache_low_gb=float(storage_src["cache_low_gb"] or 0.0),
                    cache_small_gb=float(storage_src["cache_small_gb"] or 0.0),
                    cache_small_files=int(storage_src["cache_small_files"] or 0),
                    cache_large_gb=float(storage_src["cache_large_gb"] or 0.0),
                    cache_large_files=int(storage_src["cache_large_files"] or 0),
                    cache_ephemeral_gb=float(storage_src["cache_ephemeral_gb"] or 0.0),
                    work_used_gb=float(storage_src["work_used_gb"] or 0.0),
                    zram_used_mb=float(zram_src["zram_used_mb"] or 0.0),
                    zram_total_mb=float(zram_src["zram_total_mb"] or 0.0),
                    zram_phys_mb=float(zram_src["zram_phys_mb"] or 0.0),
                    zram_compr_ratio=(
                        float(zram_src["zram_compr_ratio"]) if zram_src["zram_compr_ratio"] is not None else None
                    ),
                    slice_mem_used_mb=float(slice_src["slice_mem_used_mb"] or 0.0),
                    slice_mem_max_mb=float(slice_src["slice_mem_max_mb"] or 0.0),
                    sampled_at=datetime.fromtimestamp(float(freshest["last_heartbeat_at"]), tz=UTC),
                )
            )

        with self._lock:
            host_history = {h: list(self._host_history.get(h, ())) for h in host_groups}
        return hosts, host_history

    def record_oss_traffic(
        self,
        source_role: str,
        source_id: str,
        items: Sequence[OssTrafficDeltaItem | dict[str, Any]],
        *,
        occurred_at: datetime | None = None,
    ) -> int:
        """Persist hourly-bucketed OSS traffic counters (GET/PUT/HEAD/DELETE & local cache offload)."""
        if not items:
            return 0
        ts = occurred_at or utc_now()
        bucket_hour = ts.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00:00Z")
        now_iso = utc_iso(ts)
        role = (source_role or "worker").strip()[:32] or "worker"
        sid = (source_id or "unknown").strip()[:128] or "unknown"
        rows_to_upsert: list[tuple[Any, ...]] = []
        for raw in items:
            if isinstance(raw, OssTrafficDeltaItem):
                cat = (raw.category or "other").strip()[:32] or "other"
                gb = max(0, int(raw.get_bytes))
                go = max(0, int(raw.get_ops))
                pb = max(0, int(raw.put_bytes))
                po = max(0, int(raw.put_ops))
                ho = max(0, int(raw.head_ops))
                do = max(0, int(raw.delete_ops))
                lb = max(0, int(raw.local_saved_bytes))
                lo = max(0, int(raw.local_saved_ops))
            else:
                cat = str(raw.get("category") or "other").strip()[:32] or "other"
                gb = max(0, int(raw.get("get_bytes") or 0))
                go = max(0, int(raw.get("get_ops") or 0))
                pb = max(0, int(raw.get("put_bytes") or 0))
                po = max(0, int(raw.get("put_ops") or 0))
                ho = max(0, int(raw.get("head_ops") or 0))
                do = max(0, int(raw.get("delete_ops") or 0))
                lb = max(0, int(raw.get("local_saved_bytes") or 0))
                lo = max(0, int(raw.get("local_saved_ops") or 0))
            if gb == go == pb == po == ho == do == lb == lo == 0:
                continue
            rows_to_upsert.append((bucket_hour, role, sid, cat, gb, go, pb, po, ho, do, lb, lo, now_iso))

        if not rows_to_upsert:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO oss_traffic_hourly (
                    bucket_hour, source_role, source_id, category,
                    get_bytes, get_ops, put_bytes, put_ops,
                    head_ops, delete_ops, local_saved_bytes, local_saved_ops, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bucket_hour, source_role, source_id, category) DO UPDATE SET
                    get_bytes         = get_bytes + excluded.get_bytes,
                    get_ops           = get_ops + excluded.get_ops,
                    put_bytes         = put_bytes + excluded.put_bytes,
                    put_ops           = put_ops + excluded.put_ops,
                    head_ops          = head_ops + excluded.head_ops,
                    delete_ops        = delete_ops + excluded.delete_ops,
                    local_saved_bytes = local_saved_bytes + excluded.local_saved_bytes,
                    local_saved_ops   = local_saved_ops + excluded.local_saved_ops,
                    updated_at        = excluded.updated_at
                """,
                rows_to_upsert,
            )
            self._conn.commit()
        return len(rows_to_upsert)

    def record_master_storage_op(self, op: str, category: str, size_bytes: int = 0) -> None:
        item = OssTrafficDeltaItem(
            category=category,
            get_bytes=size_bytes if op == "get" else 0,
            get_ops=1 if op == "get" else 0,
            put_bytes=size_bytes if op == "put" else 0,
            put_ops=1 if op == "put" else 0,
            head_ops=1 if op == "head" else 0,
            delete_ops=1 if op == "delete" else 0,
        )
        self.record_oss_traffic("master", "master", [item])

    def prune_old_oss_traffic(self, retention_days: int = 90) -> int:
        if retention_days <= 0:
            return 0
        cutoff = (utc_now() - timedelta(days=retention_days)).strftime("%Y-%m-%dT%H:00:00Z")
        with self._lock:
            cur = self._conn.execute("DELETE FROM oss_traffic_hourly WHERE bucket_hour < ?", (cutoff,))
            self._conn.commit()
            return int(cur.rowcount or 0)

    def build_admin_storage_telemetry(self, cfg: MasterConfig) -> AdminStorageTelemetryResponse:
        now = utc_now()
        hour_end = now.replace(minute=0, second=0, microsecond=0)
        cutoff_24h = (hour_end - timedelta(hours=23)).strftime("%Y-%m-%dT%H:00:00Z")
        cutoff_7d = (hour_end - timedelta(days=7)).strftime("%Y-%m-%dT%H:00:00Z")
        day_end = now.date()
        cutoff_14d_day = (day_end - timedelta(days=13)).isoformat()
        cutoff_14d_iso = f"{cutoff_14d_day}T00:00:00Z"

        with self._lock:
            workers = self._conn.execute(
                """
                SELECT worker_id, hostname, tier, status, active_job_id,
                       cpu_cores, cpu_pct, mem_used_mb, mem_total_mb, disk_free_gb,
                       disk_total_gb, disk_used_gb, disk_min_free_gb,
                       cache_total_gb, cache_max_gb, cache_low_gb,
                       cache_small_gb, cache_small_files, cache_large_gb, cache_large_files,
                       cache_ephemeral_gb, work_used_gb,
                       zram_used_mb, zram_total_mb, zram_phys_mb, zram_compr_ratio,
                       slice_mem_used_mb, slice_mem_max_mb, last_heartbeat_at
                FROM workers
                """
            ).fetchall()
            inv_rows = self._conn.execute(
                """
                SELECT kind, status,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(size_bytes), 0) AS total_bytes,
                       COALESCE(SUM(hit_count), 0) AS hit_total
                FROM cache_objects
                GROUP BY kind, status
                """
            ).fetchall()
            cache_daily_rows = self._conn.execute(
                """
                SELECT substr(created_at, 1, 10) AS day_utc, kind,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(size_bytes), 0) AS total_bytes
                FROM cache_objects
                WHERE created_at >= ?
                GROUP BY day_utc, kind
                """,
                (cutoff_14d_iso,),
            ).fetchall()
            sum_24h_row = self._conn.execute(
                """
                SELECT COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo
                FROM oss_traffic_hourly
                WHERE bucket_hour >= ?
                """,
                (cutoff_24h,),
            ).fetchone()
            sum_7d_row = self._conn.execute(
                """
                SELECT COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo
                FROM oss_traffic_hourly
                WHERE bucket_hour >= ?
                """,
                (cutoff_7d,),
            ).fetchone()
            sum_tot_row = self._conn.execute(
                """
                SELECT COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo,
                       MIN(bucket_hour) AS first_bucket
                FROM oss_traffic_hourly
                """
            ).fetchone()
            hourly_rows = self._conn.execute(
                """
                SELECT bucket_hour,
                       COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo
                FROM oss_traffic_hourly
                WHERE bucket_hour >= ?
                GROUP BY bucket_hour
                """,
                (cutoff_24h,),
            ).fetchall()
            daily_rows = self._conn.execute(
                """
                SELECT substr(bucket_hour, 1, 10) AS day_utc,
                       COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo
                FROM oss_traffic_hourly
                WHERE bucket_hour >= ?
                GROUP BY day_utc
                """,
                (cutoff_14d_iso,),
            ).fetchall()
            cat_rows = self._conn.execute(
                """
                SELECT category,
                       COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo
                FROM oss_traffic_hourly
                WHERE bucket_hour >= ?
                GROUP BY category
                ORDER BY (gb + pb + lb) DESC, category ASC
                """,
                (cutoff_24h,),
            ).fetchall()
            src_rows = self._conn.execute(
                """
                SELECT source_role, source_id,
                       COALESCE(SUM(get_bytes), 0) AS gb, COALESCE(SUM(get_ops), 0) AS go,
                       COALESCE(SUM(put_bytes), 0) AS pb, COALESCE(SUM(put_ops), 0) AS po,
                       COALESCE(SUM(head_ops), 0) AS ho, COALESCE(SUM(delete_ops), 0) AS do_,
                       COALESCE(SUM(local_saved_bytes), 0) AS lb, COALESCE(SUM(local_saved_ops), 0) AS lo
                FROM oss_traffic_hourly
                WHERE bucket_hour >= ?
                GROUP BY source_role, source_id
                ORDER BY (gb + pb) DESC, source_role ASC, source_id ASC
                """,
                (cutoff_24h,),
            ).fetchall()

        hosts, host_history = self._collect_host_telemetry(workers)

        inv_map: dict[str, OssInventoryKindStats] = {}
        tot_avail_cnt = 0
        tot_avail_bytes = 0
        tot_evict_cnt = 0
        tot_evict_bytes = 0
        for r in inv_rows:
            k = str(r["kind"])
            st = str(r["status"])
            cnt = int(r["cnt"] or 0)
            b = int(r["total_bytes"] or 0)
            hits = int(r["hit_total"] or 0)
            entry = inv_map.setdefault(k, OssInventoryKindStats(kind=k))
            entry.hit_count_total += hits
            if st == "available":
                entry.available_count += cnt
                entry.available_bytes += b
                tot_avail_cnt += cnt
                tot_avail_bytes += b
            else:
                entry.evicted_count += cnt
                entry.evicted_bytes += b
                tot_evict_cnt += cnt
                tot_evict_bytes += b
        inventory_by_kind = sorted(inv_map.values(), key=lambda x: (-x.available_bytes, x.kind))

        cache_daily_map: dict[str, OssCacheDailyUpload] = {}
        cache_daily_uploads_14d: list[OssCacheDailyUpload] = []
        for offset_d in range(13, -1, -1):
            d_key = (day_end - timedelta(days=offset_d)).isoformat()
            item = OssCacheDailyUpload(day_utc=d_key)
            cache_daily_map[d_key] = item
            cache_daily_uploads_14d.append(item)
        for r in cache_daily_rows:
            item = cache_daily_map.get(str(r["day_utc"]))
            if item is None:
                continue
            cnt = int(r["cnt"] or 0)
            b = int(r["total_bytes"] or 0)
            kd = str(r["kind"])
            if kd == "olean":
                item.olean_bytes += b
                item.olean_count += cnt
            elif kd == "leck_record":
                item.leck_bytes += b
                item.leck_count += cnt
            item.total_bytes += b
            item.total_count += cnt

        def _row_to_summary(row: sqlite3.Row | None) -> OssTrafficWindowSummary:
            if row is None:
                return OssTrafficWindowSummary()
            return _summarize_oss_window(
                get_bytes=int(row["gb"] or 0),
                get_ops=int(row["go"] or 0),
                put_bytes=int(row["pb"] or 0),
                put_ops=int(row["po"] or 0),
                head_ops=int(row["ho"] or 0),
                delete_ops=int(row["do_"] or 0),
                local_saved_bytes=int(row["lb"] or 0),
                local_saved_ops=int(row["lo"] or 0),
            )

        hourly_map: dict[str, OssTrafficHourlyPoint] = {}
        hourly_24h: list[OssTrafficHourlyPoint] = []
        for offset_h in range(23, -1, -1):
            h_key = (hour_end - timedelta(hours=offset_h)).strftime("%Y-%m-%dT%H:00:00Z")
            pt = OssTrafficHourlyPoint(hour_utc=h_key)
            hourly_map[h_key] = pt
            hourly_24h.append(pt)
        for r in hourly_rows:
            pt = hourly_map.get(str(r["bucket_hour"]))
            if pt is None:
                continue
            pt.get_bytes = int(r["gb"] or 0)
            pt.get_ops = int(r["go"] or 0)
            pt.put_bytes = int(r["pb"] or 0)
            pt.put_ops = int(r["po"] or 0)
            pt.head_ops = int(r["ho"] or 0)
            pt.delete_ops = int(r["do_"] or 0)
            pt.local_saved_bytes = int(r["lb"] or 0)
            pt.local_saved_ops = int(r["lo"] or 0)

        daily_map: dict[str, OssTrafficDailyPoint] = {}
        daily_14d: list[OssTrafficDailyPoint] = []
        for offset_d in range(13, -1, -1):
            d_key = (day_end - timedelta(days=offset_d)).isoformat()
            dpt = OssTrafficDailyPoint(day_utc=d_key)
            daily_map[d_key] = dpt
            daily_14d.append(dpt)
        for r in daily_rows:
            dpt = daily_map.get(str(r["day_utc"]))
            if dpt is None:
                continue
            dpt.get_bytes = int(r["gb"] or 0)
            dpt.get_ops = int(r["go"] or 0)
            dpt.put_bytes = int(r["pb"] or 0)
            dpt.put_ops = int(r["po"] or 0)
            dpt.head_ops = int(r["ho"] or 0)
            dpt.delete_ops = int(r["do_"] or 0)
            dpt.local_saved_bytes = int(r["lb"] or 0)
            dpt.local_saved_ops = int(r["lo"] or 0)

        by_category_24h = [
            OssTrafficCategoryStats(
                category=str(r["category"]),
                get_bytes=int(r["gb"] or 0),
                get_ops=int(r["go"] or 0),
                put_bytes=int(r["pb"] or 0),
                put_ops=int(r["po"] or 0),
                head_ops=int(r["ho"] or 0),
                delete_ops=int(r["do_"] or 0),
                local_saved_bytes=int(r["lb"] or 0),
                local_saved_ops=int(r["lo"] or 0),
            )
            for r in cat_rows
        ]
        by_source_24h = [
            OssTrafficSourceStats(
                source_role=str(r["source_role"]),
                source_id=str(r["source_id"]),
                get_bytes=int(r["gb"] or 0),
                get_ops=int(r["go"] or 0),
                put_bytes=int(r["pb"] or 0),
                put_ops=int(r["po"] or 0),
                head_ops=int(r["ho"] or 0),
                delete_ops=int(r["do_"] or 0),
                local_saved_bytes=int(r["lb"] or 0),
                local_saved_ops=int(r["lo"] or 0),
            )
            for r in src_rows
        ]

        return AdminStorageTelemetryResponse(
            hosts=hosts,
            host_history=host_history,
            storage_backend=cfg.storage.backend,
            oss_bucket=cfg.storage.oss_bucket if cfg.storage.backend == "oss" else "",
            oss_endpoint=cfg.storage.oss_endpoint if cfg.storage.backend == "oss" else "",
            oss_prefix=cfg.storage.oss_prefix if cfg.storage.backend == "oss" else "",
            inventory_by_kind=inventory_by_kind,
            inventory_total_available_count=tot_avail_cnt,
            inventory_total_available_bytes=tot_avail_bytes,
            inventory_total_evicted_count=tot_evict_cnt,
            inventory_total_evicted_bytes=tot_evict_bytes,
            cache_daily_uploads_14d=cache_daily_uploads_14d,
            summary_24h=_row_to_summary(sum_24h_row),
            summary_7d=_row_to_summary(sum_7d_row),
            summary_total=_row_to_summary(sum_tot_row),
            hourly_24h=hourly_24h,
            daily_14d=daily_14d,
            by_category_24h=by_category_24h,
            by_source_24h=by_source_24h,
            telemetry_started_at=str(sum_tot_row["first_bucket"]) if sum_tot_row and sum_tot_row["first_bucket"] else None,
            updated_at=now,
        )

    def build_status(
        self, configured_tiers: list[str], *, admin: bool = False
    ) -> PublicStatusResponse | AdminOverviewResponse:
        now = utc_now()
        cutoff = utc_iso(now - timedelta(hours=24))
        with self._lock:
            workers = self._conn.execute(
                """
                SELECT worker_id, hostname, tier, status, active_job_id,
                       cpu_cores, cpu_pct, mem_used_mb, mem_total_mb, disk_free_gb,
                       disk_total_gb, disk_used_gb, disk_min_free_gb,
                       cache_total_gb, cache_max_gb, cache_low_gb,
                       cache_small_gb, cache_small_files, cache_large_gb, cache_large_files,
                       cache_ephemeral_gb, work_used_gb,
                       zram_used_mb, zram_total_mb, zram_phys_mb, zram_compr_ratio,
                       slice_mem_used_mb, slice_mem_max_mb, last_heartbeat_at
                FROM workers
                """
            ).fetchall()
            active_jobs = self._conn.execute(
                "SELECT tier, status, COUNT(*) as cnt FROM jobs WHERE status IN ('queued', 'running') GROUP BY tier, status"
            ).fetchall()
            recent_verdicts = self._conn.execute(
                "SELECT verdict, COUNT(*) as cnt FROM jobs WHERE finished_at >= ? AND verdict IS NOT NULL GROUP BY verdict",
                (cutoff,),
            ).fetchall()
            recent_hourly = self._conn.execute(
                """
                SELECT substr(finished_at, 1, 13) as hr, verdict, COUNT(*) as cnt
                FROM jobs
                WHERE finished_at >= ? AND verdict IS NOT NULL
                GROUP BY hr, verdict
                """,
                (cutoff,),
            ).fetchall()
            recent_errors = self._conn.execute(
                """
                SELECT error_code, COUNT(*) as cnt
                FROM jobs
                WHERE finished_at >= ? AND error_code IS NOT NULL AND error_code != ''
                GROUP BY error_code
                ORDER BY cnt DESC, error_code ASC
                LIMIT 6
                """,
                (cutoff,),
            ).fetchall()
            metric_rows = self._conn.execute(
                """
                SELECT cache_fetch_ms, dep_compile_ms, compile_ms, leck_replay_ms,
                       total_ms, peak_mem_mb, cache_hits, cache_misses
                FROM job_metrics
                WHERE recorded_at >= ?
                """,
                (cutoff,),
            ).fetchall()
            cache_pool_row = self._conn.execute(
                "SELECT COUNT(*) as cnt, COALESCE(SUM(size_bytes), 0) as total_bytes FROM cache_objects WHERE status = 'available'"
            ).fetchone()
            outbox_pending = int(
                self._conn.execute("SELECT COUNT(*) FROM web_outbox WHERE delivered_at IS NULL").fetchone()[0]
            )
            archive_pending = int(
                self._conn.execute("SELECT COUNT(*) FROM jobs WHERE archive_status = 'pending'").fetchone()[0]
            )
            main_sha = self.get_kv("current_main_sha")
            target_snap = self.get_kv("target_base_snapshot_id")

        tier_names = list(
            dict.fromkeys([*configured_tiers, *(r["tier"] for r in workers), *(r["tier"] for r in active_jobs)])
        )
        tiers: list[PublicTierSummary] = []
        for t in tier_names:
            w_online = sum(1 for w in workers if w["tier"] == t and w["status"] != "offline")
            w_busy = sum(1 for w in workers if w["tier"] == t and w["status"] != "offline" and w["active_job_id"])
            q_cnt = sum(int(j["cnt"]) for j in active_jobs if j["tier"] == t and j["status"] == "queued")
            r_cnt = sum(int(j["cnt"]) for j in active_jobs if j["tier"] == t and j["status"] == "running")
            tiers.append(
                PublicTierSummary(
                    tier=t, workers_online=w_online, workers_busy=w_busy, jobs_queued=q_cnt, jobs_running=r_cnt
                )
            )

        hosts, host_history = self._collect_host_telemetry(workers)

        # Build 24 fixed 1-hour UTC buckets ending at current hour
        hour_end = now.replace(minute=0, second=0, microsecond=0)
        bucket_map: dict[str, HourlyBucket] = {}
        hourly_24h: list[HourlyBucket] = []
        for offset_h in range(23, -1, -1):
            dt_h = hour_end - timedelta(hours=offset_h)
            key = dt_h.strftime("%Y-%m-%dT%H")
            b = HourlyBucket(hour_utc=f"{key}:00:00Z")
            bucket_map[key] = b
            hourly_24h.append(b)
        for r in recent_hourly:
            b = bucket_map.get(str(r["hr"]))
            if b is None:
                continue
            v = str(r["verdict"])
            cnt = int(r["cnt"])
            if v == "accepted":
                b.accepted += cnt
            elif v == "rejected":
                b.rejected += cnt
            elif v == "error":
                b.error += cnt

        error_breakdown = [ErrorCountItem(error_code=str(r["error_code"]), count=int(r["cnt"])) for r in recent_errors]

        durations = sorted(int(r["total_ms"]) for r in metric_rows if int(r["total_ms"]) > 0)
        cf_ms = sorted(int(r["cache_fetch_ms"]) for r in metric_rows if int(r["cache_fetch_ms"]) > 0)
        dep_ms = sorted(int(r["dep_compile_ms"]) for r in metric_rows if int(r["dep_compile_ms"]) > 0)
        cmp_ms = sorted(int(r["compile_ms"]) for r in metric_rows if int(r["compile_ms"]) > 0)
        rep_ms = sorted(int(r["leck_replay_ms"]) for r in metric_rows if int(r["leck_replay_ms"]) > 0)
        mem_mb = sorted(float(r["peak_mem_mb"]) for r in metric_rows if float(r["peak_mem_mb"]) > 0)

        cache_hits_24h = sum(int(r["cache_hits"]) for r in metric_rows)
        cache_misses_24h = sum(int(r["cache_misses"]) for r in metric_rows)
        cache_denom = cache_hits_24h + cache_misses_24h
        cache_hit_rate = round(cache_hits_24h / cache_denom, 4) if cache_denom > 0 else None

        stage_latency = StageLatencySummary(
            cache_fetch_p50_ms=self._percentile(cf_ms, 0.50),
            cache_fetch_p95_ms=self._percentile(cf_ms, 0.95),
            dep_compile_p50_ms=self._percentile(dep_ms, 0.50),
            dep_compile_p95_ms=self._percentile(dep_ms, 0.95),
            compile_p50_ms=self._percentile(cmp_ms, 0.50),
            compile_p95_ms=self._percentile(cmp_ms, 0.95),
            leck_replay_p50_ms=self._percentile(rep_ms, 0.50),
            leck_replay_p95_ms=self._percentile(rep_ms, 0.95),
            peak_mem_p95_mb=self._percentile_f(mem_mb, 0.95),
        )

        vmap = {r["verdict"]: int(r["cnt"]) for r in recent_verdicts}
        med = self._percentile(durations, 0.50)
        p95 = self._percentile(durations, 0.95)
        heavy_ms_threshold = 600_000  # >= 10m
        total_ms_sum = sum(durations)
        worker_hours_24h = round(total_ms_sum / 3_600_000.0, 2)
        heavy_durs = [d for d in durations if d >= heavy_ms_threshold]
        regular_durs = [d for d in durations if d < heavy_ms_threshold]
        heavy_jobs_24h_count = len(heavy_durs)
        heavy_jobs_24h_hours = round(sum(heavy_durs) / 3_600_000.0, 2)
        regular_median_ms_24h = self._percentile(regular_durs, 0.50)
        pool_cnt = int(cache_pool_row["cnt"]) if cache_pool_row else 0
        pool_gb = round(int(cache_pool_row["total_bytes"]) / (1024**3), 2) if cache_pool_row else 0.0

        base_kwargs = dict(
            library_catalog={name: row[2] for name, row in PACKS.items()},
            service_version=__version__,
            current_main_sha=main_sha,
            target_base_snapshot_id=target_snap,
            maintenance=self.get_maintenance_state(),
            tiers=tiers,
            hosts=hosts,
            host_history=host_history,
            jobs_24h_total=sum(vmap.values()),
            jobs_24h_accepted=vmap.get("accepted", 0),
            jobs_24h_rejected=vmap.get("rejected", 0),
            jobs_24h_error=vmap.get("error", 0),
            median_total_ms_24h=med,
            p95_total_ms_24h=p95,
            worker_hours_24h=worker_hours_24h,
            heavy_jobs_24h_count=heavy_jobs_24h_count,
            heavy_jobs_24h_hours=heavy_jobs_24h_hours,
            regular_median_ms_24h=regular_median_ms_24h,
            cache_hits_24h=cache_hits_24h,
            cache_misses_24h=cache_misses_24h,
            cache_hit_rate_24h=cache_hit_rate,
            cache_pool_objects=pool_cnt,
            cache_pool_gb=pool_gb,
            hourly_24h=hourly_24h,
            error_breakdown_24h=error_breakdown,
            stage_latency_24h=stage_latency,
            updated_at=now,
        )
        if admin:
            return AdminOverviewResponse(
                **base_kwargs, outbox_pending=outbox_pending, archive_pending=archive_pending
            )
        return PublicStatusResponse(**base_kwargs)

    def build_admin_workload_analytics(self, *, hours: int = 24) -> AdminWorkloadAnalyticsResponse:
        """Build heavy-tail-aware 24h workload profiling for the admin monitoring panel."""
        now = utc_now()
        cutoff = utc_iso(now - timedelta(hours=max(1, hours)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.job_id, m.verdict, m.cache_fetch_ms, m.dep_compile_ms,
                       m.compile_ms, m.leck_replay_ms, m.total_ms, m.file_count,
                       m.peak_mem_mb, m.recorded_at,
                       j.task_id, j.kind, j.error_code, j.submitter, j.finished_at
                FROM job_metrics m
                LEFT JOIN jobs j ON j.job_id = m.job_id
                WHERE m.recorded_at >= ?
                ORDER BY m.recorded_at ASC
                """,
                (cutoff,),
            ).fetchall()

        ms_per_h = 3_600_000.0
        bin_defs: list[tuple[str, int | None]] = [
            ("<10s", 10_000),
            ("10-30s", 30_000),
            ("30s-2m", 120_000),
            ("2-10m", 600_000),
            ("10-30m", 1_800_000),
            ("30m-2h", 7_200_000),
            ("≥2h", None),
        ]
        bin_acc: list[dict[str, float]] = [
            {"jobs": 0, "tot": 0.0, "comp": 0.0, "rep": 0.0, "dep": 0.0, "oth": 0.0} for _ in bin_defs
        ]

        class_defs: list[tuple[str, str]] = [
            ("statement", "题面检查 (statement)"),
            ("small_proof", "常规小证明 (≤2f 且 <1m)"),
            ("medium_proof", "中型证明 (1–10m)"),
            ("heavy_cert", "重型大证书 (≥10m)"),
        ]
        class_acc: dict[str, dict[str, Any]] = {
            k: {"durs": [], "mems": [], "tot_ms": 0, "comp_ms": 0, "rep_ms": 0} for k, _ in class_defs
        }

        tot_ms_all = 0
        comp_ms_all = 0
        rep_ms_all = 0
        dep_ms_all = 0
        dep_jobs = 0
        fetch_ms_all = 0
        other_ms_all = 0

        important_pts: list[WorkloadScatterPoint] = []
        fast_pts: list[WorkloadScatterPoint] = []

        for r in rows:
            t_ms = max(0, int(r["total_ms"] or 0))
            c_ms = max(0, int(r["compile_ms"] or 0))
            rp_ms = max(0, int(r["leck_replay_ms"] or 0))
            d_ms = max(0, int(r["dep_compile_ms"] or 0))
            f_ms = max(0, int(r["cache_fetch_ms"] or 0))
            p_mem = max(0.0, float(r["peak_mem_mb"] or 0.0))
            f_cnt = max(0, int(r["file_count"] or 0))
            kind = str(r["kind"] or "verify_proof")
            verdict = str(r["verdict"] or "error")

            # Clamp accounted stage sum to t_ms so stacked breakdown never exceeds 100%
            stage_sum = c_ms + rp_ms + d_ms + f_ms
            oth_ms = max(0, t_ms - stage_sum)

            tot_ms_all += t_ms
            comp_ms_all += c_ms
            rep_ms_all += rp_ms
            dep_ms_all += d_ms
            if d_ms > 0:
                dep_jobs += 1
            fetch_ms_all += f_ms
            other_ms_all += oth_ms

            # Duration bin
            b_idx = len(bin_defs) - 1
            for idx, (_, upper) in enumerate(bin_defs):
                if upper is None or t_ms < upper:
                    b_idx = idx
                    break
            ba = bin_acc[b_idx]
            ba["jobs"] += 1
            ba["tot"] += t_ms
            ba["comp"] += c_ms
            ba["rep"] += rp_ms
            ba["dep"] += d_ms
            ba["oth"] += f_ms + oth_ms

            # Workload class
            if kind == "check_statement":
                ck = "statement"
            elif t_ms >= 600_000:
                ck = "heavy_cert"
            elif f_cnt <= 2 and t_ms < 60_000:
                ck = "small_proof"
            else:
                ck = "medium_proof"
            ca = class_acc[ck]
            if t_ms > 0:
                ca["durs"].append(t_ms)
            if p_mem > 0:
                ca["mems"].append(p_mem)
            ca["tot_ms"] += t_ms
            ca["comp_ms"] += c_ms
            ca["rep_ms"] += rp_ms

            if t_ms > 0:
                pt = WorkloadScatterPoint(
                    job_id=str(r["job_id"]),
                    task_id=str(r["task_id"] or ""),
                    kind=kind,
                    verdict=verdict,
                    error_code=str(r["error_code"]) if r["error_code"] else None,
                    file_count=f_cnt,
                    total_ms=t_ms,
                    compile_ms=c_ms,
                    leck_replay_ms=rp_ms,
                    peak_mem_mb=round(p_mem, 1),
                    submitter=str(r["submitter"] or ""),
                    finished_at=str(r["finished_at"] or r["recorded_at"] or ""),
                )
                # Preserve 100% of heavy/medium/high-RAM/non-accepted points; downsample dense fast accepted cloud
                if t_ms >= 30_000 or p_mem >= 4096.0 or verdict != "accepted":
                    important_pts.append(pt)
                else:
                    fast_pts.append(pt)

        # Deterministic uniform sample of fast accepted cloud (up to 450 pts) to keep payload & canvas snappy
        max_fast = 450
        if len(fast_pts) > max_fast:
            step = len(fast_pts) / max_fast
            sampled_fast = [fast_pts[int(i * step)] for i in range(max_fast)]
        else:
            sampled_fast = fast_pts
        # Cap extreme pathological bursts of important_pts (keep longest/heaviest first)
        if len(important_pts) > 1500:
            important_pts = sorted(important_pts, key=lambda p: (p.total_ms, p.peak_mem_mb), reverse=True)[:1500]
        scatter_pts = [*sampled_fast, *important_pts]

        total_hours = round(tot_ms_all / ms_per_h, 2)
        stage_compute = StageComputeBreakdown(
            total_worker_hours=total_hours,
            compile_hours=round(comp_ms_all / ms_per_h, 2),
            replay_hours=round(rep_ms_all / ms_per_h, 2),
            dep_compile_hours=round(dep_ms_all / ms_per_h, 2),
            dep_compile_jobs=dep_jobs,
            cache_fetch_hours=round(fetch_ms_all / ms_per_h, 2),
            other_hours=round(other_ms_all / ms_per_h, 2),
        )

        duration_bins = [
            DurationBinStats(
                label=label,
                jobs=int(ba["jobs"]),
                worker_hours=round(ba["tot"] / ms_per_h, 2),
                compile_hours=round(ba["comp"] / ms_per_h, 2),
                replay_hours=round(ba["rep"] / ms_per_h, 2),
                dep_hours=round(ba["dep"] / ms_per_h, 2),
                other_hours=round(ba["oth"] / ms_per_h, 2),
            )
            for (label, _), ba in zip(bin_defs, bin_acc, strict=True)
        ]

        workload_classes: list[WorkloadClassStats] = []
        for ck, label in class_defs:
            ca = class_acc[ck]
            durs = sorted(ca["durs"])
            mems = sorted(ca["mems"])
            wh = round(ca["tot_ms"] / ms_per_h, 2)
            share = round(ca["tot_ms"] / tot_ms_all, 4) if tot_ms_all > 0 else 0.0
            workload_classes.append(
                WorkloadClassStats(
                    key=ck,
                    label=label,
                    jobs=len(durs),
                    worker_hours=wh,
                    worker_hours_share=share,
                    p50_ms=self._percentile(durs, 0.50),
                    p90_ms=self._percentile(durs, 0.90),
                    max_ms=durs[-1] if durs else None,
                    compile_hours=round(ca["comp_ms"] / ms_per_h, 2),
                    replay_hours=round(ca["rep_ms"] / ms_per_h, 2),
                    peak_mem_p90_mb=self._percentile_f(mems, 0.90),
                    peak_mem_max_mb=round(mems[-1], 1) if mems else None,
                )
            )

        return AdminWorkloadAnalyticsResponse(
            total_jobs_24h=len(rows),
            total_worker_hours_24h=total_hours,
            stage_compute_24h=stage_compute,
            duration_bins_24h=duration_bins,
            workload_classes_24h=workload_classes,
            scatter_points_24h=scatter_pts,
            scatter_total_jobs=len(important_pts) + len(fast_pts),
            scatter_sampled_fast_count=len(sampled_fast),
            updated_at=now,
        )
