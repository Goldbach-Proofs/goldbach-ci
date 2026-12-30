"""Health, Prometheus metrics, and read-only public status/jobs endpoints."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse

from ..shared.libraries import MODULES, PACKS
from ..shared.protocol import (
    JobDetailResponse,
    JobListResponse,
    JobLogReadResponse,
    PublicStatusResponse,
    TimeoutBoostPolicyResponse,
    WorkerView,
)
from .db import utc_now
from .routes_deps import MasterContext, _redact_log_urls


def build_public_router(ctx: MasterContext) -> APIRouter:
    router = APIRouter()
    cfg = ctx.cfg
    master_store = ctx.store
    runtime = ctx.runtime
    _attach_worker_points = ctx.attach_worker_points
    _attach_job_points = ctx.attach_job_points
    _attach_detail_points = ctx.attach_detail_points
    _apply_timeout_boost_common = ctx.apply_timeout_boost
    _list_jobs_filtered = ctx.list_jobs_filtered

    # ── Health & Public Status ────────────────────────────────────────

    # Pre-serialize immutable lists once. No job/worker scans or source lookups.
    grouped: dict[str, list[str]] = {name: [] for name in PACKS}
    for module, name in MODULES.items():
        grouped[name].append(module)
    catalogs = {
        name: json.dumps({"name": name, "revision": PACKS[name][0], "modules": sorted(mods)}).encode()
        for name, mods in grouped.items()
    }

    @router.get("/api/public/v1/libraries/{name}")
    async def library_modules(name: str) -> Response:
        if name not in catalogs:
            raise HTTPException(404, detail="Unknown library")
        return Response(catalogs[name], media_type="application/json",
                        headers={"Cache-Control": "public, max-age=60"})

    @router.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "service": "goldbach-ci-master", "time": utc_now().isoformat()}

    @router.get("/api/public/v1/status", response_model=PublicStatusResponse)
    async def public_status() -> PublicStatusResponse:
        return master_store.build_status(list(cfg.tiers.keys()), admin=False)


    @router.get("/api/public/v1/policy/timeout-boost", response_model=TimeoutBoostPolicyResponse)
    async def public_timeout_boost_policy() -> TimeoutBoostPolicyResponse:
        return runtime.build_timeout_boost_policy_response()

    @router.get("/api/public/v1/workers", response_model=list[WorkerView])
    async def public_workers() -> list[WorkerView]:
        views = await _attach_worker_points(master_store.list_workers(cfg.tiers))
        return [v.model_copy(update={"jti": ""}) for v in views]


    @router.get("/api/public/v1/jobs", response_model=JobListResponse)
    async def public_list_jobs(
        status: str | None = None,
        kind: str | None = None,
        tier: str | None = None,
        worker_id: str | None = None,
        submitter: str | None = None,
        task_id: str | None = None,
        q: str | None = None,
        since_hours: float | None = Query(default=None, gt=0, le=720),
        created_after: str | None = None,
        created_before: str | None = None,
        sort: str = Query(default="created_desc"),
        page: int | None = Query(default=None, ge=1),
        page_size: int | None = Query(default=None, ge=1, le=200),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> JobListResponse:
        return await _list_jobs_filtered(
            status=status,
            kind=kind,
            tier=tier,
            worker_id=worker_id,
            submitter=submitter,
            task_id=task_id,
            q=q,
            since_hours=since_hours,
            created_after=created_after,
            created_before=created_before,
            sort=sort,
            page=page,
            page_size=page_size,
            limit=limit,
            offset=offset,
        )

    @router.get("/api/public/v1/jobs/{job_id}", response_model=JobDetailResponse)
    async def public_get_job(job_id: str) -> JobDetailResponse:
        detail = master_store.get_job_detail(job_id)
        if detail is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        detail = await _attach_detail_points(detail)
        return detail.model_copy(
            update={
                "diagnostic": _redact_log_urls(detail.diagnostic),
                "archive_error": None,
                "submission_dag": {},
                "external_dag": {},
            }
        )

    @router.get("/api/public/v1/jobs/{job_id}/log", response_model=JobLogReadResponse)
    async def public_get_job_log(
        job_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=131_072, ge=1, le=524_288),
    ) -> JobLogReadResponse:
        res = master_store.read_job_log(job_id, offset=offset, limit=limit)
        if res is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": f"unknown job {job_id}"})
        content, next_offset, total_bytes, finished = res
        return JobLogReadResponse(
            job_id=job_id,
            offset=offset,
            next_offset=next_offset,
            total_bytes=total_bytes,
            content=_redact_log_urls(content),
            finished=finished,
        )

    @router.get("/metrics")
    async def prometheus_metrics() -> Response:
        return PlainTextResponse(runtime.export_prometheus_metrics(), media_type="text/plain; version=0.0.4")


    return router
