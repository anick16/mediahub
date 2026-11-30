"""FastAPI application factory, lifecycle management, and CLI entrypoint."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from mediahub import __version__
from mediahub.api.deps import AppContainer
from mediahub.api.routes import router
from mediahub.config import RuntimeConfigManager, Settings
from mediahub.db.connection import Database
from mediahub.db.repository import MediaRepository
from mediahub.integrations.jellyfin import JellyfinClient
from mediahub.integrations.qbittorrent import QBittorrentClient
from mediahub.logging_config import configure_logging
from mediahub.providers.indexers import IndexerProvider
from mediahub.providers.metadata import MetadataProvider
from mediahub.services.auth import AuthManager
from mediahub.services.orchestrator import MediaOrchestrator
from mediahub.services.worker import WorkerManager

logger = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).resolve().parent / "web"
_PUBLIC_AUTH_PATHS = frozenset(
    {
        "/",
        "/health",
        "/api/v1/auth/status",
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
    }
)


def create_app(
    settings: Settings | None = None,
    *,
    metadata_provider: MetadataProvider | None = None,
    indexer_provider: IndexerProvider | None = None,
    jellyfin_client: JellyfinClient | None = None,
    qbit_client: QBittorrentClient | None = None,
) -> FastAPI:
    """Create and configure the MediaHub FastAPI application."""
    base_settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        configure_logging(base_settings.log_level, base_settings.log_format)
        db = Database(base_settings.database_url)
        db.initialize()
        repo = MediaRepository(db)
        config_manager = RuntimeConfigManager(base_settings, repository=repo)
        auth_manager = AuthManager(base_settings, repository=repo)
        orchestrator = MediaOrchestrator(
            repository=repo,
            config_manager=config_manager,
            metadata_provider=metadata_provider,
            indexer_provider=indexer_provider,
            jellyfin_client=jellyfin_client,
            qbit_client=qbit_client,
        )
        worker_manager = WorkerManager(orchestrator, config_manager)
        # No job is running yet, so any 'importing'/'searching' rows were interrupted.
        orchestrator.recover_interrupted_work()

        app_instance.state.container = AppContainer(
            db=db,
            repo=repo,
            config_manager=config_manager,
            orchestrator=orchestrator,
            worker_manager=worker_manager,
            auth_manager=auth_manager,
        )

        if base_settings.enable_workers:
            worker_manager.start()

        logger.info("MediaHub started", extra={"version": __version__})
        try:
            yield
        finally:
            logger.info("MediaHub shutting down")
            await worker_manager.stop(timeout=float(base_settings.shutdown_grace_seconds))
            await orchestrator.aclose()
            db.close()

    app_instance = FastAPI(
        title="MediaHub",
        version=__version__,
        description="Unified self-hosted media discovery, request, and library automation service.",
        lifespan=lifespan,
    )

    @app_instance.middleware("http")
    async def require_auth_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        container: AppContainer | None = getattr(app_instance.state, "container", None)
        if container is None or not container.auth_manager.enabled:
            return await call_next(request)

        path = request.url.path
        if path in _PUBLIC_AUTH_PATHS or path.startswith("/static/"):
            return await call_next(request)

        if container.auth_manager.authenticate_request(request) is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication required"},
            )
        return await call_next(request)

    app_instance.include_router(router)

    if _WEB_DIR.exists():
        app_instance.mount("/static", StaticFiles(directory=str(_WEB_DIR)), name="static")

    @app_instance.get("/", include_in_schema=False)
    async def serve_dashboard() -> FileResponse:
        return FileResponse(_WEB_DIR / "index.html")

    return app_instance


app = create_app()


def run() -> None:
    """Run MediaHub server via Uvicorn."""
    settings = Settings()
    uvicorn.run(
        "mediahub.main:app",
        host=settings.app_host,
        port=settings.app_port,
        log_config=None,
    )


if __name__ == "__main__":
    run()
