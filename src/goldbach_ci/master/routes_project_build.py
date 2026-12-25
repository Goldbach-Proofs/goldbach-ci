"""Admin submission and trusted worker transport for project compilation."""

from __future__ import annotations

import gzip
import hashlib
import shutil
import sqlite3
import tarfile
import tempfile
import uuid
import zlib
from collections.abc import Iterator
from graphlib import CycleError
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..shared.background_source import background_imports
from ..shared.policy import _BoundedGzipReader, _DecompressedLimitExceeded
from ..shared.project_build import (
    ADMIN_PROJECTS,
    BACKGROUND_TIER,
    WORKER_PROJECTS,
    ProjectClaim,
    ProjectLease,
    ProjectResult,
    module_path,
    read_module_artifact,
)
from ..shared.protocol import ResourceLimits, TrustLevel, WorkerJwtClaims
from .routes_deps import MasterContext

MIB = 1024 * 1024


async def receive_file(request: Request, path: Path, max_bytes: int) -> str:
    digest = hashlib.sha256()
    size = 0
    with path.open("wb") as stream:
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(413, "project upload exceeds the configured size limit")
            digest.update(chunk)
            await run_in_threadpool(stream.write, chunk)
    return digest.hexdigest()


def stage_sources(
    archive: Path, root: Path, targets: list[str], max_bytes: int, max_modules: int,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    imports: dict[str, list[str]] = {}
    digests: dict[str, str] = {}
    size = 0
    with gzip.open(archive, "rb") as compressed:
        bounded = _BoundedGzipReader(compressed, max_bytes + 2048 * max_modules + MIB)
        with tarfile.open(fileobj=bounded, mode="r|") as bundle:
            for entry in bundle:
                # Tolerate directory records from tar, but never extract them.
                if entry.isdir():
                    continue
                path = Path(entry.name)
                module = ".".join(path.with_suffix("").parts)
                if (
                    not entry.isfile() or entry.issparse() or entry.size < 0 or path.suffix != ".lean"
                    or module_path(module).with_suffix(".lean").as_posix() != entry.name
                    or module in imports or module.split(".")[0] in {"Init", "Lean", "Std", "Mathlib"}
                ):
                    raise ValueError(f"invalid or duplicate project source: {entry.name}")
                size += entry.size
                if size > max_bytes or len(imports) >= max_modules:
                    raise ValueError("project source exceeds unpacked byte or module limit")
                source = bundle.extractfile(entry)
                if source is None:
                    raise ValueError(f"missing source: {entry.name}")
                with source:
                    data = source.read()
                try:
                    imports[module] = background_imports(data.decode("utf-8"))
                except ValueError as exc:
                    raise ValueError(f"{entry.name}: {exc}") from exc
                digests[module] = hashlib.sha256(data).hexdigest()
                dst = root / path
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
        # Include trailing gzip members in the decompression bound and CRC validation.
        while bounded.read(MIB):
            pass
    if not imports:
        raise ValueError("project has no Lean modules")
    selected = set(imports) if not targets else set()
    pending = list(targets)
    while pending:
        module = pending.pop()
        if module not in imports:
            raise ValueError(f"unknown project target: {module}")
        if module in selected:
            continue
        selected.add(module)
        pending.extend(dep for dep in imports[module] if dep in imports)
    return (
        {name: [dep for dep in imports[name] if dep in selected] for name in sorted(selected)},
        {name: digests[name] for name in selected},
    )


def bundle_artifacts(root: Path, artifacts: list[tuple[str, str]]) -> Iterator[bytes]:
    """Stream the whole built library with module-shaped paths."""
    for module, digest in artifacts:
        base = module_path(module)
        with tarfile.open(root / f"{digest}.tar", "r:") as archive:
            for item in archive:
                entry = tarfile.TarInfo(base.with_suffix(item.name).as_posix())
                entry.size = item.size
                yield entry.tobuf(format=tarfile.PAX_FORMAT)
                contents = archive.extractfile(item)
                if contents is None:
                    raise ValueError(f"missing artifact data for {module}")
                with contents:
                    while chunk := contents.read(MIB):
                        yield chunk
                padding = -entry.size % tarfile.BLOCKSIZE
                if padding:
                    yield b"\0" * padding
    yield b"\0" * (2 * tarfile.BLOCKSIZE)


def build_project_router(ctx: MasterContext) -> APIRouter:
    router = APIRouter()
    cfg = ctx.cfg.background_build
    hosts = cfg.worker_hosts()
    root = ctx.store.db_path.parent / "background-builds"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = ctx.store

    def require_project_worker(claims: WorkerJwtClaims = Depends(ctx.require_worker)) -> WorkerJwtClaims:
        if claims.trust != TrustLevel.TRUSTED or claims.sub not in hosts or claims.tier != BACKGROUND_TIER:
            raise HTTPException(403, "worker is not assigned to a project host")
        return claims

    def active_lease(claims: WorkerJwtClaims, token: str) -> dict:
        row = store.project_lease(claims.sub, token)
        if row is None or row["cancelled"]:
            raise HTTPException(409, "project lease is no longer active")
        return row

    @router.post(ADMIN_PROJECTS, status_code=201, dependencies=[Depends(ctx.require_admin)])
    async def submit_project(
        request: Request,
        baseline: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
        memory_mb: Annotated[int, Query(ge=256)] = 4096,
        targets: Annotated[list[str] | None, Query()] = None,
    ) -> dict:
        maintenance = store.get_maintenance_state()
        if maintenance.enabled and maintenance.reject_new_jobs:
            raise HTTPException(503, "Master maintenance is rejecting new jobs")
        if memory_mb > max(host.memory_mb for host in cfg.hosts.values()):
            raise HTTPException(422, "module memory exceeds every host quota")
        build = uuid.uuid4().hex
        build_root = root / build
        build_root.mkdir(mode=0o700)
        submitted = False
        try:
            archive = build_root / "source.tar.gz"
            await receive_file(request, archive, cfg.max_source_mb * MIB)
            graph, digests = await run_in_threadpool(
                stage_sources, archive, build_root / "sources", targets or [], cfg.max_source_mb * MIB, cfg.max_modules,
            )
            archive.unlink()
            await run_in_threadpool(store.create_project_build, build, baseline, memory_mb, graph, digests)
            submitted = True
        except _DecompressedLimitExceeded as exc:
            raise HTTPException(413, "project archive exceeds the decompression limit") from exc
        except (ValueError, CycleError, tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            if not submitted:
                await run_in_threadpool(shutil.rmtree, build_root, True)
        return {"id": build, "modules": len(graph), "baseline": baseline}

    @router.get(ADMIN_PROJECTS, dependencies=[Depends(ctx.require_admin)])
    def list_projects(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict:
        usage = store.project_host_usage()
        return {
            "builds": store.list_project_builds(limit, offset),
            "hosts": [
                {"host": host, "quota": quota.model_dump(), "in_use": usage.get(host, {"cpus": 0, "memory_mb": 0})}
                for host, quota in cfg.hosts.items()
            ],
            "module_timeout_seconds": cfg.timeout_seconds,
        }

    @router.post(f"{ADMIN_PROJECTS}/{{build}}/purge", status_code=202, dependencies=[Depends(ctx.require_admin)])
    def purge_project(build: str) -> dict:
        if not store.cancel_project_build(build, purge=True):
            raise HTTPException(404, "unknown background build")
        store.purge_project_builds()
        return {"id": build, "purged": store.project_build_detail(build) is None}

    @router.get(f"{WORKER_PROJECTS}/purges")
    def pending_worker_cleanup(claims: WorkerJwtClaims = Depends(require_project_worker)) -> dict:
        return {"ids": store.project_worker_purges(claims.sub)}

    @router.post(f"{WORKER_PROJECTS}/purges/{{build}}", status_code=204)
    def worker_cleanup_complete(build: str, claims: WorkerJwtClaims = Depends(require_project_worker)) -> Response:
        store.ack_project_worker_purge(build, claims.sub)
        store.purge_project_builds()
        return Response(status_code=204)

    @router.get(f"{ADMIN_PROJECTS}/{{build}}", dependencies=[Depends(ctx.require_admin)])
    def project_status(
        build: str, limit: Annotated[int, Query(ge=1, le=200)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
        state: Literal["queued", "running", "done", "failed", "blocked", "cancelled"] | None = None,
    ) -> dict:
        status = store.project_build_detail(build, limit=limit, offset=offset, state=state)
        if status is None:
            raise HTTPException(404, "unknown project build")
        return status

    @router.post(f"{ADMIN_PROJECTS}/{{build}}/cancel", status_code=204, dependencies=[Depends(ctx.require_admin)])
    def cancel_project(build: str) -> Response:
        if not store.cancel_project_build(build):
            raise HTTPException(404, "unknown project build")
        return Response(status_code=204)

    @router.get(f"{ADMIN_PROJECTS}/{{build}}/artifacts", dependencies=[Depends(ctx.require_admin)])
    def download_project_artifacts(build: str) -> StreamingResponse:
        artifacts = store.project_artifacts(build)
        if not artifacts:
            raise HTTPException(404, "no background build artifacts to export")
        return StreamingResponse(
            bundle_artifacts(root / build / "artifacts", artifacts),
            media_type="application/x-tar",
            headers={"Content-Disposition": f'attachment; filename="background-{build}.tar"'},
        )

    @router.get(f"{ADMIN_PROJECTS}/{{build}}/artifacts/{{module}}", dependencies=[Depends(ctx.require_admin)])
    def download_project_artifact(build: str, module: str) -> FileResponse:
        digest = store.project_dependency_digest(build, module)
        path = root / build / "artifacts" / f"{digest}.tar"
        if digest is None or not path.is_file():
            raise HTTPException(404, "project artifact not found")
        return FileResponse(path, filename=f"{module}.tar")

    @router.post(f"{WORKER_PROJECTS}/claim", response_model=ProjectLease)
    def claim_project(
        req: ProjectClaim, claims: WorkerJwtClaims = Depends(require_project_worker),
    ) -> ProjectLease | Response:
        host = hosts[claims.sub]
        quota = cfg.hosts[host]
        cpus = min(quota.cpus, req.idle_cpu_slots or 0) if quota.use_idle_cpus else quota.cpus
        if cpus == 0 or req.cpu_pct >= quota.max_cpu_pct:
            return Response(status_code=204)
        row = store.claim_project_module(
            worker=claims.sub, host=host, baseline=req.baseline, cpus=cpus, host_memory_mb=quota.memory_mb,
            worker_memory_mb=req.max_memory_mb, available_memory_mb=req.available_memory_mb - quota.reserve_memory_mb,
            lanes=req.lanes, ttl=cfg.lease_seconds, timeout=cfg.timeout_seconds, max_attempts=cfg.max_attempts,
            sampled_memory_budget_mb=(req.total_budget_mb or 0) - quota.reserve_memory_mb if quota.use_idle_cpus else None,
        )
        if not row:
            return Response(status_code=204)
        limits = ResourceLimits(
            cpus=1, memory_mb=row["memory_mb"], compile_timeout_s=cfg.timeout_seconds,
            replay_timeout_s=10, fsize_mb=max(16, cfg.max_artifact_mb),
        )
        return ProjectLease(
            build=row["build"], module=row["module"], token=row["token"], ttl_seconds=cfg.lease_seconds,
            source_digest=row["source_digest"], limits=limits, dependencies=row["dependencies"],
            max_source_bytes=cfg.max_source_mb * MIB,
            max_artifact_bytes=cfg.max_artifact_mb * MIB,
        )

    @router.get(f"{WORKER_PROJECTS}/source")
    def project_source(
        token: Annotated[str, Header(alias="X-Project-Lease")], claims: WorkerJwtClaims = Depends(require_project_worker),
    ) -> FileResponse:
        row = active_lease(claims, token)
        return FileResponse(root / row["build"] / "sources" / module_path(row["module"]).with_suffix(".lean"))

    @router.get(f"{WORKER_PROJECTS}/artifacts/{{module}}")
    def project_dependency(
        module: str, token: Annotated[str, Header(alias="X-Project-Lease")],
        claims: WorkerJwtClaims = Depends(require_project_worker),
    ) -> FileResponse:
        row = active_lease(claims, token)
        digest = store.project_dependency_digest(row["build"], module)
        if not digest:
            raise HTTPException(404, "project dependency artifact not found")
        return FileResponse(root / row["build"] / "artifacts" / f"{digest}.tar")

    @router.post(f"{WORKER_PROJECTS}/renew", status_code=204)
    def renew_project(
        token: Annotated[str, Header(alias="X-Project-Lease")], claims: WorkerJwtClaims = Depends(require_project_worker),
    ) -> Response:
        if not store.renew_project_lease(claims.sub, token, cfg.lease_seconds):
            raise HTTPException(409, "project lease is no longer renewable")
        return Response(status_code=204)

    @router.post(f"{WORKER_PROJECTS}/result", status_code=204)
    def project_result(
        result: ProjectResult, token: Annotated[str, Header(alias="X-Project-Lease")],
        claims: WorkerJwtClaims = Depends(require_project_worker),
    ) -> Response:
        if not store.finish_project_lease(claims.sub, token, result.outcome, result.diagnostic, cfg.max_attempts):
            raise HTTPException(409, "project lease is no longer active")
        return Response(status_code=204)

    @router.put(f"{WORKER_PROJECTS}/artifact", status_code=204)
    async def publish_project_artifact(
        request: Request, token: Annotated[str, Header(alias="X-Project-Lease")],
        claims: WorkerJwtClaims = Depends(require_project_worker),
    ) -> Response:
        row = active_lease(claims, token)
        artifacts = root / row["build"] / "artifacts"
        artifacts.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=artifacts, delete=False) as tmp:
            path = Path(tmp.name)
        try:
            digest = await receive_file(request, path, cfg.max_artifact_mb * MIB)
            await run_in_threadpool(read_module_artifact, path)
            dst = artifacts / f"{digest}.tar"
            # Publish the immutable bytes before committing readiness of any dependent.
            path.replace(dst)
            if not await run_in_threadpool(
                store.finish_project_lease, claims.sub, token, "done", "", cfg.max_attempts, digest,
            ):
                raise HTTPException(409, "project lease is no longer active")
        except (ValueError, tarfile.TarError, EOFError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(503, "unable to record project artifact") from exc
        finally:
            path.unlink(missing_ok=True)
        return Response(status_code=204)

    return router
