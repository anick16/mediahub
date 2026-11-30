"""FastAPI route definitions for MediaHub."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from mediahub import __version__
from mediahub.api.deps import AppContainer, get_container
from mediahub.integrations.jellyfin import JellyfinError
from mediahub.integrations.qbittorrent import QBittorrentError
from mediahub.models.schemas import (
    AuthLoginPayload,
    AuthStatusResponse,
    ConnectionTestResponse,
    CreateRequestPayload,
    DeleteMediaResponse,
    DownloadResponse,
    EpisodeSummary,
    HealthResponse,
    ImportRecordResponse,
    MediaDetails,
    MediaItemDetailResponse,
    MediaItemResponse,
    MediaItemUpdate,
    MediaRequestResponse,
    MediaSearchResult,
    MediaType,
    NamingPreviewRequest,
    NamingPreviewResponse,
    RequestActionPayload,
    RootFolderOption,
    RootFoldersResponse,
    SettingsResponse,
    SettingsUpdatePayload,
    SyncSummaryResponse,
    TVEpisodeResponse,
)
from mediahub.providers.indexers import IndexerError
from mediahub.providers.metadata import (
    MetadataError,
    MetadataNotConfiguredError,
    MetadataRateLimitError,
)
from mediahub.services.auth import SESSION_COOKIE_NAME
from mediahub.services.importer import PathSafetyError
from mediahub.services.naming import render_movie_relative_path, render_tv_relative_path
from mediahub.services.orchestrator import ResourceNotFoundError

router = APIRouter()
_JF_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class EpisodeMonitoredPatch(BaseModel):
    monitored: bool


def _map_metadata_error(exc: MetadataError) -> HTTPException:
    if isinstance(exc, MetadataNotConfiguredError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, MetadataRateLimitError):
        return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc))
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))


# ------------------------------------------------------------------
# Healthcheck
# ------------------------------------------------------------------


@router.get("/health", response_model=HealthResponse, tags=["operations"])
async def healthcheck(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> Response:
    db_ok = container.db.ping()
    eff = container.config_manager.get_effective()
    is_authed = (
        not container.auth_manager.enabled
        or container.auth_manager.authenticate_request(request) is not None
    )
    public_jf_url = (eff.jellyfin_public_url.strip() or eff.jellyfin_url.strip()).rstrip("/")
    payload = HealthResponse(
        status="ok" if db_ok else "degraded",
        version=__version__,
        database="ok" if db_ok else "error",
        database_backend=container.db.backend,
        workers=container.worker_manager.status_snapshot(),
        integrations={
            "auth_enabled": container.auth_manager.enabled,
            "jellyfin_configured": bool(eff.jellyfin_url and eff.jellyfin_api_key),
            "jellyfin_url": public_jf_url if (public_jf_url and is_authed) else "",
            "qbittorrent_configured": bool(eff.qbittorrent_url),
            "metadata_provider": eff.metadata_provider,
            "tmdb_configured": bool(eff.tmdb_api_key),
            "indexer_provider": eff.indexer_provider,
            "indexer_configured": bool(eff.indexer_url) or eff.indexer_provider == "mock",
        },
    )
    code = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(status_code=code, content=payload.model_dump())


# ------------------------------------------------------------------
# Authentication
# ------------------------------------------------------------------


@router.get("/api/v1/auth/status", response_model=AuthStatusResponse, tags=["auth"])
async def auth_status(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> AuthStatusResponse:
    auth = container.auth_manager
    if not auth.enabled:
        return AuthStatusResponse(auth_enabled=False, authenticated=True, username=None)
    user = auth.authenticate_request(request)
    return AuthStatusResponse(
        auth_enabled=True,
        authenticated=user is not None,
        username=user,
    )


@router.post("/api/v1/auth/login", response_model=AuthStatusResponse, tags=["auth"])
async def auth_login(
    payload: AuthLoginPayload,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
) -> Response | AuthStatusResponse:
    auth = container.auth_manager
    if not auth.enabled:
        return AuthStatusResponse(auth_enabled=False, authenticated=True, username=None)

    client_ip = auth.extract_client_ip(request)
    allowed, retry_after = auth.check_rate_limit(client_ip)
    if not allowed:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": f"Too many login attempts. Retry in {retry_after}s."},
            headers={"Retry-After": str(retry_after)},
        )

    if not auth.verify_credentials(payload.username, payload.password):
        auth.record_failure(client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    auth.clear_failures(client_ip)
    token = auth.create_session_token(auth.username)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=auth.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        path="/",
        secure=auth.should_set_secure_cookie(request),
    )
    return AuthStatusResponse(
        auth_enabled=True,
        authenticated=True,
        username=auth.username,
    )


@router.post("/api/v1/auth/logout", response_model=AuthStatusResponse, tags=["auth"])
async def auth_logout(
    response: Response,
    container: AppContainer = Depends(get_container),
) -> AuthStatusResponse:
    auth = container.auth_manager
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return AuthStatusResponse(
        auth_enabled=auth.enabled,
        authenticated=not auth.enabled,
        username=None,
    )


# ------------------------------------------------------------------
# Discovery
# ------------------------------------------------------------------


@router.get("/api/v1/discover/trending", response_model=list[MediaSearchResult], tags=["discover"])
async def discover_trending(
    media_type: str = Query(default="all", pattern="^(all|movie|tv)$"),
    page: int = Query(default=1, ge=1, le=50),
    container: AppContainer = Depends(get_container),
) -> list[MediaSearchResult]:
    try:
        return await container.orchestrator.discover_trending(media_type=media_type, page=page)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


@router.get("/api/v1/discover/popular", response_model=list[MediaSearchResult], tags=["discover"])
async def discover_popular(
    media_type: str = Query(default="movie", pattern="^(movie|tv)$"),
    page: int = Query(default=1, ge=1, le=50),
    container: AppContainer = Depends(get_container),
) -> list[MediaSearchResult]:
    try:
        return await container.orchestrator.discover_popular(media_type=media_type, page=page)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


@router.get("/api/v1/discover/top-rated", response_model=list[MediaSearchResult], tags=["discover"])
async def discover_top_rated(
    media_type: str = Query(default="movie", pattern="^(movie|tv)$"),
    page: int = Query(default=1, ge=1, le=50),
    container: AppContainer = Depends(get_container),
) -> list[MediaSearchResult]:
    try:
        return await container.orchestrator.discover_top_rated(media_type=media_type, page=page)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


@router.get("/api/v1/discover/upcoming", response_model=list[MediaSearchResult], tags=["discover"])
async def discover_upcoming(
    page: int = Query(default=1, ge=1, le=50),
    container: AppContainer = Depends(get_container),
) -> list[MediaSearchResult]:
    try:
        return await container.orchestrator.discover_upcoming(page=page)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


@router.get("/api/v1/discover/search", response_model=list[MediaSearchResult], tags=["discover"])
async def discover_search(
    q: str = Query(min_length=1, max_length=200),
    media_type: str = Query(default="multi", pattern="^(multi|movie|tv)$"),
    page: int = Query(default=1, ge=1, le=50),
    container: AppContainer = Depends(get_container),
) -> list[MediaSearchResult]:
    try:
        return await container.orchestrator.discover_search(
            query=q, media_type=media_type, page=page
        )
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


@router.get(
    "/api/v1/discover/tv/{tmdb_id}/season/{season_number}",
    response_model=list[EpisodeSummary],
    tags=["discover"],
)
async def discover_tv_season(
    tmdb_id: int,
    season_number: int,
    container: AppContainer = Depends(get_container),
) -> list[EpisodeSummary]:
    try:
        return await container.orchestrator.discover_season(tmdb_id, season_number)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


@router.get(
    "/api/v1/discover/{media_type}/{tmdb_id}",
    response_model=MediaDetails,
    tags=["discover"],
)
async def discover_details(
    media_type: MediaType,
    tmdb_id: int,
    container: AppContainer = Depends(get_container),
) -> MediaDetails:
    try:
        return await container.orchestrator.discover_details(media_type, tmdb_id)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc


# ------------------------------------------------------------------
# Requests
# ------------------------------------------------------------------


@router.get("/api/v1/requests", response_model=list[MediaRequestResponse], tags=["requests"])
async def list_requests(
    status_filter: str | None = Query(default=None, alias="status"),
    container: AppContainer = Depends(get_container),
) -> list[MediaRequestResponse]:
    rows = container.repo.list_requests(status=status_filter)
    return [container.orchestrator.to_request_response(r) for r in rows]


@router.post(
    "/api/v1/requests",
    response_model=MediaRequestResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["requests"],
)
async def create_request(
    payload: CreateRequestPayload,
    container: AppContainer = Depends(get_container),
) -> MediaRequestResponse:
    try:
        return await container.orchestrator.create_request(payload)
    except MetadataError as exc:
        raise _map_metadata_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post(
    "/api/v1/requests/{request_id}/approve",
    response_model=MediaRequestResponse,
    tags=["requests"],
)
async def approve_request(
    request_id: int,
    payload: RequestActionPayload | None = None,
    container: AppContainer = Depends(get_container),
) -> MediaRequestResponse:
    body = payload or RequestActionPayload()
    try:
        return await container.orchestrator.approve_request(
            request_id, approved_by=body.approved_by, notes=body.notes
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/api/v1/requests/{request_id}/reject",
    response_model=MediaRequestResponse,
    tags=["requests"],
)
async def reject_request(
    request_id: int,
    payload: RequestActionPayload | None = None,
    container: AppContainer = Depends(get_container),
) -> MediaRequestResponse:
    body = payload or RequestActionPayload()
    try:
        return await container.orchestrator.reject_request(request_id, notes=body.notes)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/api/v1/requests/{request_id}/retry",
    response_model=MediaRequestResponse,
    tags=["requests"],
)
async def retry_request(
    request_id: int,
    container: AppContainer = Depends(get_container),
) -> MediaRequestResponse:
    try:
        return await container.orchestrator.retry_request(request_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/api/v1/requests/{request_id}", tags=["requests"])
async def delete_request(
    request_id: int,
    container: AppContainer = Depends(get_container),
) -> dict[str, bool]:
    try:
        deleted = container.orchestrator.delete_request(request_id)
        return {"deleted": deleted}
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Unified Library (Movies + TV)
# ------------------------------------------------------------------


@router.get("/api/v1/jellyfin/image/{item_id}", tags=["library"])
async def proxy_jellyfin_image(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    if not _JF_ITEM_ID_RE.match(item_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Jellyfin item ID"
        )
    jf = container.orchestrator.get_jellyfin_client()
    if not jf.is_configured:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Jellyfin not configured"
        )
    try:
        img = await jf.get_primary_image(item_id)
    except JellyfinError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Poster not found"
        ) from exc
    if img is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Poster not found"
        )
    data, content_type = img
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/api/v1/library", response_model=list[MediaItemResponse], tags=["library"])
async def list_library(
    media_type: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    container: AppContainer = Depends(get_container),
) -> list[MediaItemResponse]:
    return container.orchestrator.list_library(
        media_type=media_type, status=status_filter, search=search
    )


@router.get(
    "/api/v1/library/{media_id}",
    response_model=MediaItemDetailResponse,
    tags=["library"],
)
async def get_library_item(
    media_id: int,
    container: AppContainer = Depends(get_container),
) -> MediaItemDetailResponse:
    try:
        return container.orchestrator.get_library_detail(media_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch(
    "/api/v1/library/{media_id}",
    response_model=MediaItemResponse,
    tags=["library"],
)
async def update_library_item(
    media_id: int,
    payload: MediaItemUpdate,
    container: AppContainer = Depends(get_container),
) -> MediaItemResponse:
    try:
        return container.orchestrator.update_library_item(media_id, payload)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.patch(
    "/api/v1/library/{media_id}/episodes/{episode_id}",
    response_model=TVEpisodeResponse,
    tags=["library"],
)
async def update_episode_monitored(
    media_id: int,
    episode_id: int,
    payload: EpisodeMonitoredPatch,
    container: AppContainer = Depends(get_container),
) -> TVEpisodeResponse:
    try:
        return container.orchestrator.update_episode_monitored(
            media_id, episode_id, payload.monitored
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/v1/library/{media_id}/search", tags=["library"])
async def search_library_item(
    media_id: int,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    try:
        return await container.orchestrator.manual_search_and_grab(media_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete(
    "/api/v1/library/{media_id}",
    response_model=DeleteMediaResponse,
    tags=["library"],
)
async def delete_library_item(
    media_id: int,
    delete_files: bool = Query(default=False),
    delete_torrents: bool = Query(default=False),
    delete_torrent_files: bool = Query(default=False),
    container: AppContainer = Depends(get_container),
) -> DeleteMediaResponse:
    try:
        return await container.orchestrator.delete_library_item(
            media_id,
            delete_files=delete_files,
            delete_torrents=delete_torrents,
            delete_torrent_files=delete_torrent_files,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PathSafetyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Downloads & Imports
# ------------------------------------------------------------------


@router.get("/api/v1/downloads", response_model=list[DownloadResponse], tags=["downloads"])
async def list_downloads(
    container: AppContainer = Depends(get_container),
) -> list[DownloadResponse]:
    rows = container.repo.list_downloads()
    return [container.orchestrator.to_download_response(r) for r in rows]


@router.post(
    "/api/v1/downloads/{download_id}/retry",
    response_model=DownloadResponse,
    tags=["downloads"],
)
async def retry_download(
    download_id: int,
    container: AppContainer = Depends(get_container),
) -> DownloadResponse:
    try:
        return await container.orchestrator.retry_download(download_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/api/v1/downloads/{download_id}", tags=["downloads"])
async def delete_download(
    download_id: int,
    container: AppContainer = Depends(get_container),
) -> dict[str, bool]:
    try:
        deleted = container.orchestrator.delete_download(download_id)
        return {"deleted": deleted}
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/v1/imports", response_model=list[ImportRecordResponse], tags=["downloads"])
async def list_imports(
    limit: int = Query(default=100, ge=1, le=500),
    container: AppContainer = Depends(get_container),
) -> list[ImportRecordResponse]:
    rows = container.repo.list_import_records(limit=limit)
    return [container.orchestrator.to_import_response(r) for r in rows]


# ------------------------------------------------------------------
# Manual Operations
# ------------------------------------------------------------------


@router.post(
    "/api/v1/operations/sync-jellyfin",
    response_model=SyncSummaryResponse,
    tags=["operations"],
)
async def sync_jellyfin(
    container: AppContainer = Depends(get_container),
) -> SyncSummaryResponse:
    try:
        details = await container.orchestrator.sync_jellyfin_library()
        return SyncSummaryResponse(action="sync-jellyfin", details=details)
    except JellyfinError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post(
    "/api/v1/operations/poll-downloads",
    response_model=SyncSummaryResponse,
    tags=["operations"],
)
async def poll_downloads(
    container: AppContainer = Depends(get_container),
) -> SyncSummaryResponse:
    try:
        details = await container.orchestrator.poll_downloads_and_import()
        return SyncSummaryResponse(action="poll-downloads", details=details)
    except QBittorrentError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post(
    "/api/v1/operations/process-requests",
    response_model=SyncSummaryResponse,
    tags=["operations"],
)
async def process_requests(
    container: AppContainer = Depends(get_container),
) -> SyncSummaryResponse:
    details = await container.orchestrator.process_approved_requests()
    return SyncSummaryResponse(action="process-requests", details=details)


# ------------------------------------------------------------------
# Settings & Connection Diagnostics
# ------------------------------------------------------------------


@router.get("/api/v1/root-folders", response_model=RootFoldersResponse, tags=["settings"])
async def list_root_folders(
    container: AppContainer = Depends(get_container),
) -> RootFoldersResponse:
    eff = container.config_manager.get_effective()
    return RootFoldersResponse(
        movie=[RootFolderOption(**r) for r in eff.get_root_folders("movie")],
        tv=[RootFolderOption(**r) for r in eff.get_root_folders("tv")],
    )


@router.get("/api/v1/settings", response_model=SettingsResponse, tags=["settings"])
async def get_settings(container: AppContainer = Depends(get_container)) -> SettingsResponse:
    return SettingsResponse(**container.config_manager.get_public_dict())


@router.put("/api/v1/settings", response_model=SettingsResponse, tags=["settings"])
async def update_settings(
    payload: SettingsUpdatePayload,
    container: AppContainer = Depends(get_container),
) -> SettingsResponse:
    updates = payload.model_dump(exclude_none=True)
    try:
        container.config_manager.update(updates)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return SettingsResponse(**container.config_manager.get_public_dict())


@router.post(
    "/api/v1/settings/test-jellyfin",
    response_model=ConnectionTestResponse,
    tags=["settings"],
)
async def test_jellyfin(
    container: AppContainer = Depends(get_container),
) -> ConnectionTestResponse:
    jf = container.orchestrator.get_jellyfin_client()
    if not jf.is_configured:
        return ConnectionTestResponse(
            ok=False, service="jellyfin", message="Jellyfin URL or API key is not configured"
        )
    try:
        info = await jf.ping()
        return ConnectionTestResponse(
            ok=True,
            service="jellyfin",
            message=f"Connected to {info.get('ServerName', 'Jellyfin')}",
            details={
                "server_name": info.get("ServerName"),
                "version": info.get("Version"),
            },
        )
    except JellyfinError as exc:
        return ConnectionTestResponse(ok=False, service="jellyfin", message=str(exc))


@router.post(
    "/api/v1/settings/test-qbittorrent",
    response_model=ConnectionTestResponse,
    tags=["settings"],
)
async def test_qbittorrent(
    container: AppContainer = Depends(get_container),
) -> ConnectionTestResponse:
    qbit = container.orchestrator.get_qbit_client()
    if not qbit.is_configured:
        return ConnectionTestResponse(
            ok=False, service="qbittorrent", message="qBittorrent URL is not configured"
        )
    try:
        info = await qbit.ping()
        return ConnectionTestResponse(
            ok=True,
            service="qbittorrent",
            message=f"Connected to qBittorrent {info.get('version', '')}".strip(),
            details=info,
        )
    except QBittorrentError as exc:
        return ConnectionTestResponse(ok=False, service="qbittorrent", message=str(exc))


@router.post(
    "/api/v1/settings/test-indexer",
    response_model=ConnectionTestResponse,
    tags=["settings"],
)
async def test_indexer(
    container: AppContainer = Depends(get_container),
) -> ConnectionTestResponse:
    indexer = container.orchestrator.get_indexer_provider()
    try:
        info = await indexer.ping()
        if "enabled_indexers" in info:
            msg = (
                f"Connected to Prowlarr {info.get('version') or ''} "
                f"({info['enabled_indexers']}/{info['total_indexers']} indexers enabled)"
            ).strip()
        elif info.get("provider") == "mock":
            msg = "Mock indexer ready"
        else:
            msg = f"Connected to Torznab ({info.get('endpoint', '')})"
        return ConnectionTestResponse(ok=True, service="indexer", message=msg, details=info)
    except IndexerError as exc:
        return ConnectionTestResponse(ok=False, service="indexer", message=str(exc))


@router.post(
    "/api/v1/settings/preview-naming",
    response_model=NamingPreviewResponse,
    tags=["settings"],
)
async def preview_naming(
    payload: NamingPreviewRequest,
    container: AppContainer = Depends(get_container),
) -> NamingPreviewResponse:
    eff = container.config_manager.get_effective()
    movie_tpl = payload.movie_naming_template or eff.movie_naming_template
    tv_tpl = payload.tv_naming_template or eff.tv_naming_template
    try:
        movie_example = str(
            render_movie_relative_path(
                movie_tpl, "Dune: Part Two", 2024, quality="1080p", extension=".mkv"
            )
        )
        tv_example = str(
            render_tv_relative_path(
                tv_tpl,
                "Severance",
                season=1,
                episode=2,
                episode_title="Half Loop",
                quality="1080p",
                extension=".mkv",
            )
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    return NamingPreviewResponse(movie_example=movie_example, tv_example=tv_example)
