"""FastAPI application factory for Goldbach CI v4 Master: modular routers & Vue SPA hosting."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..shared.config import MasterConfig
from .db import MasterStore
from .git_repo import ProofRepoManager
from .routes_admin import build_admin_router
from .routes_deps import MasterContext, _err, _extract_bearer, _redact_log_urls
from .routes_project_build import build_project_router
from .routes_public import build_public_router
from .routes_web import build_web_router
from .routes_worker import build_worker_router
from .scheduler import MasterRuntime
from .storage import StorageBackend, build_storage

__all__ = [
    "MasterContext",
    "_err",
    "_extract_bearer",
    "_redact_log_urls",
    "create_app",
]


def create_app(
    cfg: MasterConfig,
    *,
    store: MasterStore | None = None,
    storage: StorageBackend | None = None,
    repo: ProofRepoManager | None = None,
    start_loops: bool = True,
) -> FastAPI:
    master_store = store or MasterStore(Path(cfg.db_path), Path(cfg.logs_dir))
    master_storage = storage or build_storage(cfg)
    if getattr(master_storage, "on_transfer", None) is None:

        def _on_master_storage_transfer(op: str, category: str, size_bytes: int) -> None:
            master_store.record_master_storage_op(op, category, size_bytes)

        master_storage.on_transfer = _on_master_storage_transfer
    master_repo = repo or ProofRepoManager(cfg.github_sync)
    if repo is None:
        master_repo.initial_main_sha = master_store.get_kv("current_main_sha")
    runtime = MasterRuntime(cfg, master_store, master_storage, master_repo)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_loops:
            await runtime.start_background_loops()
        try:
            yield
        finally:
            if start_loops:
                await runtime.stop_background_loops()
            if store is None:
                master_store.close()

    app = FastAPI(title="Goldbach CI v4 Master", version=__version__, lifespan=lifespan)
    app.state.cfg = cfg
    app.state.store = master_store
    app.state.storage = master_storage
    app.state.repo = master_repo
    app.state.runtime = runtime

    ctx = MasterContext(cfg, master_store, master_storage, master_repo, runtime)
    app.include_router(build_public_router(ctx))
    app.include_router(build_web_router(ctx))
    app.include_router(build_worker_router(ctx))
    app.include_router(build_admin_router(ctx))
    if cfg.background_build.hosts:
        app.include_router(build_project_router(ctx))

    # ── Vue 3 SPA Static Hosting + History Fallback ───────────────────
    static_dir = Path(__file__).resolve().parent / "static"
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="ui-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> Response:
        if full_path.startswith(("api/", "ci/")):
            return _err(404, "not_found", f"unknown endpoint /{full_path}")
        candidate = static_dir / full_path
        if full_path and candidate.is_file() and candidate.resolve().is_relative_to(static_dir.resolve()):
            return FileResponse(candidate)
        index_html = static_dir / "index.html"
        if index_html.is_file():
            return FileResponse(index_html)
        return PlainTextResponse(
            f"Goldbach CI v4 Master ({__version__}) is running. Build frontend UI (`cd ui && npm run build`) to enable /admin panel.",
            status_code=200,
        )

    return app
