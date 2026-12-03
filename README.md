# MediaHub

[![CI](https://github.com/anick16/mediahub/actions/workflows/ci.yml/badge.svg)](https://github.com/anick16/mediahub/actions/workflows/ci.yml)
[![Publish Docker Image](https://github.com/anick16/mediahub/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/anick16/mediahub/actions/workflows/docker-publish.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**MediaHub** is a consolidated, self-hosted, Dockerized media discovery, request, and library-automation application built to replace separate **Jellyseerr**, **Radarr**, and **Sonarr** instances while integrating directly with **Jellyfin** and **qBittorrent**.

It ships as **one Python/FastAPI service**, **one responsive web dashboard**, and **one unified database** (SQLite in WAL mode by default, or PostgreSQL), running in a lightweight (~62 MB compressed / ~50 MiB RAM) non-root Docker container.

<p align="center">
  <img src="docs/demo.gif" alt="MediaHub demo: request a movie, watch it download and import, and it appears in Ready to Watch" width="960" />
  <br />
  <sub>Request → download → hardlink import → Ready to Watch (mock mode with a simulated qBittorrent)</sub>
</p>

> **Authentication & Security:** Enable built-in login anytime by setting `AUTH_USERNAME` and `AUTH_PASSWORD` in `.env` (uses signed `HttpOnly` session cookies, HTTP Basic Auth for API scripts, and per-IP login rate limiting). If left unset, keep MediaHub inside a trusted LAN/VPN or behind reverse-proxy auth.

---

## Screenshots

### Ready to Watch Shelf & Discovery
![MediaHub Ready to Watch Shelf](docs/screenshots/ready-to-watch.jpg)

![MediaHub Discover Grid](docs/screenshots/discover.jpg)

### Downloads & Import Pipeline
![MediaHub Downloads and Imports](docs/screenshots/downloads-imports.jpg)

<details>
<summary>More Screenshots (Request Queue &amp; Settings)</summary>

![MediaHub Request Queue](docs/screenshots/requests.png)

![MediaHub Settings](docs/screenshots/settings.jpg)

</details>

---

## Table of Contents

- [Screenshots](#screenshots)
- [Objective](#objective)
- [Features](#features)
  - [Discovery & Request Workflow (Jellyseerr Replacement)](#discovery--request-workflow-jellyseerr-replacement)
  - [Unified Movie & TV Library (Radarr + Sonarr Replacement)](#unified-movie--tv-library-radarr--sonarr-replacement)
  - [Pluggable Indexers & Release Ranking](#pluggable-indexers--release-ranking)
  - [qBittorrent Integration & Post-Processing Pipeline](#qbittorrent-integration--post-processing-pipeline)
  - [Web Dashboard & Operations](#web-dashboard--operations)
- [Design Overview](#design-overview)
  - [System Architecture](#system-architecture)
  - [Project & Module Layout](#project--module-layout)
  - [Database Schema & Storage Engine](#database-schema--storage-engine)
  - [End-to-End Request-to-Playback Flow](#end-to-end-request-to-playback-flow)
  - [Import Strategy, Path Safety & Idempotency](#import-strategy-path-safety--idempotency)
  - [Failure Modes & Mitigations](#failure-modes--mitigations)
- [Usage](#usage)
  - [Volume Mount & Hardlink Guide](#volume-mount--hardlink-guide)
  - [Quick Start with Docker Compose](#quick-start-with-docker-compose)
  - [Networking & Reverse Proxy (Host vs. Bridge / Caddy)](#networking--reverse-proxy-host-vs-bridge--caddy)
  - [Web UI Walkthrough](#web-ui-walkthrough)
  - [Naming Templates Reference](#naming-templates-reference)
  - [Configuration Reference](#configuration-reference)
  - [REST API Overview](#rest-api-overview)
  - [Local Development & Testing](#local-development--testing)
  - [Troubleshooting](#troubleshooting)
- [Project Status, Security & Disclosure](#project-status-security--disclosure)
  - [Project status & current limitations](#project-status--current-limitations)
  - [Security notes](#security-notes)
  - [How this project is built](#how-this-project-is-built)
  - [Legal](#legal)
- [Contributing & License](#contributing--license)

---

## Objective

Traditional self-hosted media stacks require maintaining separate containers, databases, API keys, and cross-service webhooks across **Jellyseerr** (requests), **Radarr** (movies), and **Sonarr** (TV series) alongside **Jellyfin** and **qBittorrent**.

MediaHub consolidates those three automation layers into one cohesive service with five design objectives:

1. **Single Source of Truth:** Track movies, TV series, seasons, episodes, user requests, active torrents, and import history in one normalized relational schema.
2. **Zero-Copy Hardlink Automation:** Organize completed downloads into Jellyfin-ready folder structures using hardlinks while seeding (or atomic renames when idle) on a unified filesystem mount, with safe staged-copy fallback if mounts span filesystems.
3. **Strict Path & Filesystem Safety:** Prevent directory traversal, escaping symlinks, and partial-file library scans through strict path containment and `.mediahub-tmp-*` + `fsync` + `os.replace` atomic operations.
4. **Clean Adapter Boundaries:** Keep metadata providers (TMDB / Mock), release indexers (Torznab / Mock), downloaders (qBittorrent Web API v2), and media servers (Jellyfin REST API) behind explicit contracts so providers can be swapped or tested offline without rewriting orchestration logic.
5. **Low-Overhead Self-Hosting:** Run in a single non-root container (`uid=1000`) with embedded SQLite WAL mode by default (or optional PostgreSQL), built-in background loops, structured logging, and a zero-build static web UI.

---

## Features

### Discovery & Request Workflow (Jellyseerr Replacement)
- **Ready to Watch Shelf:** Highlights already-available movies and TV shows right at the top of the main page with `All` / `Movies` / `TV` filters, `Ready` badges, Jellyfin poster proxy fallback (`/api/v1/jellyfin/image/{item_id}`), and optional **Watch in Jellyfin** links.
- **TMDB Discovery & Search:** Browse **Trending**, **Popular Movies/TV**, **Top Rated**, and **Upcoming** feeds (with infinite scroll and a **Load More** fallback), inspect full cast/crew/season details in a modal, and run multi-type keyword searches via TMDB (`TMDBClient`, supporting both v3 API keys and v4 Bearer tokens).
- **Two-Tier TTL Caching & Rate-Limit Backoff:** Caches search/list responses (`1800s` default) and detail/season payloads (`21600s` default) in memory and the `metadata_cache` DB table; automatically honors `HTTP 429` `Retry-After` headers with capped exponential backoff.
- **Offline Mock Mode:** Built-in `MockMetadataProvider` and `MockIndexer` (`METADATA_PROVIDER=mock`, `INDEXER_PROVIDER=mock`) allow exploring the UI and testing end-to-end automation without external API keys.
- **Live Jellyfin Availability Badges:** Every discovery result and TV episode is enriched against the local catalog synced from Jellyfin (`available` / `Ready`, `downloading`, `requested`, `missing`).
- **Granular TV Selection & Dedicated Request Queue:** Click any tile to inspect details and select whole series, specific seasons, or individual episodes—or click the **Request** button directly on a tile; manage everything cleanly in the **Requests** tab with an active badge counter or enable `AUTO_APPROVE_REQUESTS=true`.

### Unified Movie & TV Library (Radarr + Sonarr Replacement)
- **Normalized Movie & TV Tracking:** Movies, TV series, `tv_seasons`, and `tv_episodes` live in one unified library filterable by type, status, and title, with Jellyfin `OriginalTitle` fallback matching.
- **Monitoring & Quality Profiles:** Toggle `monitored` at the movie, series, or individual episode level; configure quality preferences (`2160p`, `1080p`, `720p`, `any`) and custom root folders.
- **Season-Pack & Episode Orchestration:** Automatically searches for season packs first when requesting whole seasons/series and falls back to individual episode searches when needed.
- **Customizable Naming Engine:** Radarr/Sonarr-style naming templates with automatic character sanitization (`:` -> ` -`, forbidden char stripping) and a live **Preview Paths** endpoint (`POST /api/v1/settings/preview-naming`).

### Pluggable Indexers & Release Ranking
- **Adapter Contract (`IndexerProvider`):** Swap indexers cleanly without touching core orchestration.
- **Native Prowlarr API & Torznab Support (`ProwlarrIndexer`, `TorznabIndexer`):** Supports Prowlarr's native `/api/v1/search` JSON API (with automatic category fallback and torrent-only filtering) as well as Torznab XML feeds (`t=movie`, `t=tvsearch`, `tmdbid`, `imdbid`, `tvdbid`, `season`, `ep`).
- **Release Ranker & Size Limits (`ReleaseRanker`):** Rejects cam/telesync tags (`CAM`, `HDCAM`, `TS`, `TELESYNC`, `TELECINE`, `TC`, `WORKPRINT`, `SCR`), optionally skips `REMUX`/`BDRemux` releases (`REJECT_REMUX`), enforces separate GB caps for movies, single episodes, and season packs (`MAX_MOVIE_SIZE_GB`, `MAX_EPISODE_SIZE_GB`, `MAX_SEASON_PACK_SIZE_GB`), enforces `INDEXER_MIN_SEEDERS`, and optionally boosts `x265`/`HEVC` compact encodes (`PREFER_X265`).

### qBittorrent Integration & Post-Processing Pipeline
- **qBittorrent Web API v2 Client (`QBittorrentClient`):**
  - Compatible with both **qBittorrent `< 5.2` (`HTTP 200 "Ok."`)** and **qBittorrent `>= 5.2` (`HTTP 204 No Content`)** login responses.
  - Resolves HTTP indexer redirect links to magnet URIs or `.torrent` files, computes exact bencoded SHA-1 `btih` infohashes, and uploads `.torrent` bytes via multipart form data.
  - Maintains cookie sessions, automatically re-authenticates once on `401`/`403` session expiry, and rebinds fallback hashes via `media-<id>` tags if qBittorrent reports a different hash.
  - Creates and assigns dedicated categories (`mediahub-movies`, `mediahub-tv`) and tags (`mediahub`, `media-<id>`) so existing downloads remain isolated.
- **Safe File Discovery, Sidecar Subtitles & Auto-Removed Recovery (`MediaImporter`):**
  - Translates optional `QBITTORRENT_REMOTE_PATH_PREFIX` paths to `DOWNLOADS_ROOT`.
  - Ignores sample directories/files, files below `MIN_VIDEO_SIZE_MB`, and escaping symlinks; detects unfinished `.!qB` partial files.
  - Hardlinks while seeding on same-device mounts, atomically moves when idle (including torrents auto-removed from qBittorrent between polls once finished on disk), or falls back to staged copy + `fsync` + `os.replace`.
  - Automatically imports bundled sidecar subtitles (`.srt`, `.ass`, `.ssa`, `.vtt` from release folders or `Subs/` subdirectories) with Jellyfin-friendly language tags (`.en`, `.en.forced`, etc.) and per-episode isolation.
  - Triggers Jellyfin targeted/full library scans (`POST /Items/{id}/Refresh` + `POST /Library/Refresh`) without rolling back completed imports if Jellyfin is temporarily unreachable.

### Web Dashboard & Operations
- **5-Tab Dark-Mode Dashboard (`/`):**
  1. **Discover:** **Ready to Watch** shelf at the top + TMDB browse/search grids, infinite scroll, and full metadata/season picker modal.
  2. **Requests:** Dedicated request queue with status filtering, Approve / Reject / Retry / Delete controls, **Process Approved**, and live active-request nav badge.
  3. **Library:** Filterable Movies & TV table, quality & monitoring controls, manual **Grab** button, and expandable TV episode drawer.
  4. **Downloads & Imports:** Progress bars, seeding state, actionable path diagnostics, manual **Retry** & **Remove** actions, and full Import History ledger (`hardlink`, `move`, `copy`, `skipped_existing`).
  5. **Settings:** Runtime-editable configuration layered over `.env`, **Quality & Size Limits**, secret masking (`********`), live Jellyfin, qBittorrent, & Indexer **Test Connection** buttons, and live **Preview Paths** tool.
- **Operational Readiness:** `/health` endpoint reporting database connectivity and per-worker telemetry, structured JSON (or text) logging, `SIGTERM`/`SIGINT` graceful worker shutdown, and non-root `mediahub` (`1000:1000`) Docker execution.

---

## Design Overview

### System Architecture

```text
                      ┌───────────────────────────────────┐
                      │   Browser / Reverse Proxy (Caddy) │
                      └─────────────────┬─────────────────┘
                                        │ HTTP :8080 (host :8095)
                                        ▼
┌───────────────────────────────────────────────────────────────────────────────┐
│                         MediaHub Container (FastAPI + Uvicorn)                │
│                                                                               │
│  ┌─────────────────────┐    ┌──────────────────────────────────────────────┐  │
│  │ Static Web UI (/)   │───▶│ REST API (/api/v1/*, /health, /docs)         │  │
│  │ index.html / app.js │    └──────────────────────┬───────────────────────┘  │
│  └─────────────────────┘                           ▼                          │
│                                     ┌──────────────────────────────┐          │
│  ┌──────────────────────────┐       │      MediaOrchestrator       │          │
│  │ WorkerManager (asyncio)  │──────▶│  (Sync, Search, Grab, Import)│          │
│  │ - jellyfin_sync (300s)   │       └──────┬───────────────┬───────┘          │
│  │ - download_poll (30s)    │              │               │                  │
│  │ - request_proc  (45s)    │              ▼               ▼                  │
│  └──────────────────────────┘    ┌──────────────┐  ┌───────────────┐          │
│                                  │ MediaImporter│  │MediaRepository│          │
│                                  │ (Hardlink /  │  │(SQLite WAL or │          │
│                                  │  Atomic Move)│  │  PostgreSQL)  │          │
│                                  └──────┬───────┘  └───────┬───────┘          │
└─────────────────────────────────────────┼──────────────────┼──────────────────┘
                                          │                  │
          ┌───────────────────────────────┼──────────┐       ▼
          ▼                               ▼          │  /config/mediahub.db
  /media (Unified Host Mount)      External APIs     │  (or Postgres sidecar)
  ├── /media/downloads  ◀──────▶  - qBittorrent v2   │
  ├── /media/movies     ◀──────▶  - Jellyfin REST    │
  └── /media/tv                   - TMDB API v3/v4   │
                                  - Prowlarr/Torznab ┘
```

### Project & Module Layout

```text
mediahub/
├── .github/workflows/
│   ├── ci.yml                        # Multi-version pytest, JS syntax check & Docker health smoke test
│   └── docker-publish.yml            # Multi-arch (amd64/arm64) GHCR Docker image release workflow
├── Dockerfile                        # Non-root python:3.12-slim image + /health HEALTHCHECK
├── docker-compose.yml                # Bridge/host Compose stack + optional postgres profile
├── pyproject.toml                    # Dependencies, [postgres] & [dev] extras, mediahub CLI
├── .env.example                      # Environment variable template
├── LICENSE                           # MIT License
├── CONTRIBUTING.md                   # Contributor workflow and test instructions
├── src/mediahub/
│   ├── main.py                       # FastAPI app factory, lifespan startup/shutdown, uvicorn CLI
│   ├── config.py                     # Pydantic Settings + DB-layered RuntimeConfigManager
│   ├── logging_config.py             # Structured JSON and text log formatters
│   ├── api/
│   │   ├── deps.py                   # AppContainer dependency injection
│   │   └── routes.py                 # /health and /api/v1/* endpoints
│   ├── db/
│   │   ├── connection.py             # SQLite (WAL, FK, busy_timeout) & PostgreSQL adapter
│   │   ├── migrations.py             # Idempotent schema migrations (001_initial)
│   │   └── repository.py             # Normalized CRUD + TV status reconciliation
│   ├── models/
│   │   └── schemas.py                # Pydantic v2 DTOs & enums
│   ├── providers/
│   │   ├── metadata.py               # MetadataProvider ABC, TMDBClient, MockMetadataProvider
│   │   └── indexers.py               # IndexerProvider ABC, TorznabIndexer, MockIndexer, ReleaseRanker
│   ├── integrations/
│   │   ├── jellyfin.py               # Async JellyfinClient (sync + refresh + ping)
│   │   └── qbittorrent.py            # Async QBittorrentClient (v4/v5.2+ auth, torrents, hashes)
│   ├── services/
│   │   ├── naming.py                 # Sanitizer, quality/SxxExx parser, template renderer
│   │   ├── importer.py               # Path safety validation + hardlink/move/staged-copy engine
│   │   ├── orchestrator.py           # End-to-end discovery, request, grab, import, sync logic
│   │   └── worker.py                 # Background periodic WorkerManager with graceful stop
│   └── web/
│       ├── index.html                # Single-page dashboard markup
│       ├── styles.css                # Responsive dark-mode styles
│       └── app.js                    # Vanilla JS client for /api/v1/*
└── tests/
    ├── conftest.py                   # Isolated temp dirs, WAL DB, and Settings fixtures
    ├── test_api.py                   # FastAPI TestClient end-to-end coverage
    ├── test_importer.py              # Path traversal, symlinks, hardlinks, EXDEV, idempotency
    ├── test_integrations.py          # MockTransport tests for Jellyfin & qBittorrent (<5.2 & >=5.2)
    ├── test_metadata_and_indexers.py # TMDB caching + 429 retry + Torznab XML + ReleaseRanker
    ├── test_naming_and_parser.py     # Naming templates, sanitization, SxxExx & quality parsing
    └── test_orchestrator.py          # Movie & TV season-pack vertical slices + Jellyfin sync
```

### Database Schema & Storage Engine

Schema migration `001_initial` ([migrations.py](src/mediahub/db/migrations.py)) creates 9 tables across both SQLite and PostgreSQL:

| Table | Purpose |
|---|---|
| `schema_migrations` | Applied migration versions and timestamps |
| `media_items` | Unified movies & TV series (`media_type`, `tmdb_id`, `imdb_id`, `tvdb_id`, `jellyfin_item_id`, `status`, `monitored`, `quality_profile`, `root_folder`, `file_path`) |
| `tv_seasons` | Per-series season monitoring and aggregate status |
| `tv_episodes` | Per-episode metadata, Jellyfin item ID, file path, monitoring, and status |
| `media_requests` | User/admin request queue (`pending`, `approved`, `rejected`, `searching`, `downloading`, `completed`, `failed`), scope, and requested seasons/episodes JSON |
| `downloads` | Tracked qBittorrent torrents (`torrent_hash`, `category`, `quality`, `state`, `progress`, `is_seeding`, `content_path`, `retry_count`, `error_message`) |
| `import_records` | Idempotent audit log of every file import (`source_path`, `source_inode`, `source_size`, `destination_path`, `import_mode`, `status`) |
| `app_settings` | Runtime UI-edited setting overrides persisted over `.env` defaults |
| `metadata_cache` | Persistent TTL cache (`expires_at`) for TMDB responses |

**SQLite WAL Configuration** ([connection.py](src/mediahub/db/connection.py)):
- Opens with `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, and `PRAGMA synchronous=NORMAL`, guarded by a `threading.RLock()` for safe concurrent worker/request access.
- Switching to PostgreSQL only requires installing/using the `[postgres]` extra (included in `Dockerfile`) and setting `DATABASE_URL=postgresql://...`.

### End-to-End Request-to-Playback Flow

1. **Discover & Enrich:** User searches or browses via `MetadataProvider`; `MediaOrchestrator` overlays real availability (`available`, `downloading`, `requested`, `missing`) from the local DB.
2. **Request:** `POST /api/v1/requests` upserts `media_items` (and TV seasons/episodes), marks missing targets `requested`, and creates a `media_requests` row (`pending`, `approved` if `AUTO_APPROVE_REQUESTS=true`, or `completed` immediately if already available).
3. **Search & Grab:** On approval (or on the `request_processor` loop every `45s`), `IndexerProvider` is queried (`search_movie` or season-pack/episode `search_tv`), `ReleaseRanker` selects the top candidate, and `QBittorrentClient` creates the category and submits the torrent/magnet.
4. **Download Polling (`30s` loop):** `poll_downloads_and_import()` queries qBittorrent by configured categories (plus tracked fallback hashes), updates `progress`, `state`, and `is_seeding`, and transitions finished torrents (`completed`) into `importing`.
5. **Safe Import & Naming:** `MediaImporter` resolves video files safely inside `DOWNLOADS_ROOT`, extracts quality and `SxxExx` numbers, renders target paths via naming templates, imports under `MOVIES_ROOT` / `TV_ROOT`, updates item/episode status to `available`, marks the download `imported`, and reconciles linked `media_requests` to `completed`.
6. **Jellyfin Refresh & Sync (`300s` loop):** Triggers `JellyfinClient.refresh_library()` immediately after import; periodic `sync_jellyfin_library()` reconciles pre-existing or externally deleted media in Jellyfin back into MediaHub.

### Import Strategy, Path Safety & Idempotency

#### Import Strategy Decision Matrix

| `IMPORT_STRATEGY` | Same Filesystem (`st_dev` matches) | `is_seeding` | Action Executed | `import_mode` |
|---|---|---|---|---|
| `auto` *(default)* | Yes | `True` | `os.link(src, tmp)` -> `os.replace(tmp, dest)` | `hardlink` |
| `auto` *(default)* | Yes | `False` | `os.replace(src, dest)` | `move` |
| `auto` *(default)* | No *(or `EXDEV`)* | `True` | Staged copy -> `fsync` -> `os.replace(tmp, dest)` (source kept) | `copy` |
| `auto` *(default)* | No *(or `EXDEV`)* | `False` | Staged copy -> `fsync` -> `os.replace(tmp, dest)` -> `unlink(src)` | `move` |
| `hardlink` | Yes | Any | Hardlink to `dest` (`EXDEV` falls back to `copy`) | `hardlink` / `copy` |
| `move` | Any | Any | Atomic rename on same-FS, or staged copy + `unlink(src)` | `move` |
| `copy` | Any | Any | Staged copy -> `fsync` -> `os.replace(tmp, dest)` (source kept) | `copy` |

#### Path Safety & Idempotency Rules
- **Strict Containment:** Source paths (after resolving symlinks) must satisfy `is_relative_to(downloads_root.resolve())`; destination paths reject `..`, strip illegal characters, and must satisfy `is_relative_to(target_root.resolve())`.
- **Atomic Staging:** Temporary files are written inside `dest.parent` as `.mediahub-tmp-<uuid><ext>`, flushed with `os.fsync`, size-verified, and promoted via `os.replace`. Any failure cleans up the temp file in `finally` without touching the source file, ensuring Jellyfin never scans partial files.
- **Idempotency:** Before copying/linking, `MediaImporter` checks whether `dest` already shares `(st_dev, st_ino)` with `src` or matches a successful `import_records` entry on disk, returning `skipped_existing` cleanly on re-runs.

### Failure Modes & Mitigations

| Failure Mode | Mitigation |
|---|---|
| **Cross-device mount (`EXDEV`)** | Automatically falls back to staged `.mediahub-tmp-*` copy + `fsync` + `os.replace` and logs a mount-topology warning. |
| **Interrupted copy / disk full** | Temp file is deleted in `finally`, destination stays untouched, source stays intact, download is marked `failed` with `retry_count` incremented, and **Retry** is available in the UI. |
| **qBittorrent session expiry (`401`/`403`)** | Automatically clears auth state, re-authenticates once, and retries the API request. |
| **Jellyfin unreachable after import** | Import commits to disk and DB as `available`/`imported`; refresh failure logs a warning and reconciles on the next `sync_jellyfin_library` tick. |
| **TMDB rate limits (`429`)** | Honors `Retry-After` header with capped backoff; two-tier TTL cache minimizes duplicate API calls. |
| **SQLite write contention** | WAL mode + `busy_timeout=5000` + `threading.RLock()` serialize DB writes cleanly; `DATABASE_URL` allows moving to PostgreSQL without code changes. |

---

## Usage

### Volume Mount & Hardlink Guide

Keep MediaHub's SQLite WAL database on a **local directory** (`./config:/config` — avoid placing SQLite WAL files on FUSE/mergerfs/network mounts) and mount **one unified media root** (`${MEDIA_DIR}:/media`) so downloads and Jellyfin media share a single filesystem inside the container:

```text
./config                   <-- Local SSD/OS directory -> /config (SQLite WAL DB)

/mnt/media                 <-- Single host filesystem -> /media
├── downloads/             <-- qBittorrent completed downloads
├── movies/                <-- Jellyfin Movies library
└── tv/                    <-- Jellyfin TV library
```

| Container | Host Path | Container Path | Notes |
|---|---|---|---|
| **MediaHub (Config)** | `./config` | `/config` | Pre-create before first run (`mkdir -p config`) so UID `1000` owns it |
| **MediaHub (Media)** | `/mnt/media` | `/media` | Single mount containing downloads, movies, and TV |
| **qBittorrent** | `/mnt/media` | `/downloads` *(or `/media/downloads`)* | Same underlying host filesystem |
| **Jellyfin** | `/mnt/media` | `/media` (`:ro` or `rw`) | Matches MediaHub's `/media/movies` and `/media/tv` |

#### Path Prefix Translation (`QBITTORRENT_REMOTE_PATH_PREFIX`)
If qBittorrent mounts the same host root at a different container path (for example `/mnt/media:/downloads` in qBittorrent vs. `/mnt/media:/media` in MediaHub):
- If qBittorrent saves torrents into `/downloads/downloads/...` (host `/mnt/media/downloads/...`), set:
  ```env
  DOWNLOADS_ROOT=/media/downloads
  QBITTORRENT_REMOTE_PATH_PREFIX=/downloads/downloads
  ```
- If qBittorrent saves torrents directly into `/downloads/...` (host `/mnt/media/...`), set:
  ```env
  DOWNLOADS_ROOT=/media
  QBITTORRENT_REMOTE_PATH_PREFIX=/downloads
  ```

> **Why separate mounts break hardlinks:** Mounting `/mnt/media/downloads:/downloads` and `/mnt/media/movies:/movies` as two separate Docker bind mounts creates two mount points with different `st_dev` device IDs inside the container, forcing `EXDEV` copies instead of zero-copy hardlinks.

---

### Quick Start with Docker Compose

1. **Prepare directories and `.env`:**
   ```bash
   cp .env.example .env
   mkdir -p config data/downloads data/movies data/tv
   ```
   Edit `.env` to set `MEDIA_DIR` (e.g., `/mnt/media`), `HOST_PORT` (default `8095` to avoid colliding with qBittorrent on `8080`/`8085`), `JELLYFIN_URL`, `JELLYFIN_API_KEY`, `QBITTORRENT_URL`, `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD`, `TMDB_API_KEY` (or `METADATA_PROVIDER=mock`), and `INDEXER_URL` / `INDEXER_API_KEY`.

2. **Start MediaHub (SQLite WAL default):**
   Pull the pre-built multi-arch image (`ghcr.io/anick16/mediahub:latest`) or build locally:
   ```bash
   # Pull pre-built image from GHCR (amd64 / arm64)
   docker compose pull && docker compose up -d

   # Or build from local source
   docker compose up -d --build
   ```

3. **Or start with the optional PostgreSQL sidecar:**
   Set `DATABASE_URL=postgresql://mediahub:change-me@postgres:5432/mediahub` and `POSTGRES_PASSWORD` in `.env`, then run:
   ```bash
   docker compose --profile postgres up -d --build
   ```

4. **Verify health & open the UI:**
   - Dashboard: `http://localhost:8095`
   - Health endpoint: `http://localhost:8095/health`
   - Interactive OpenAPI docs: `http://localhost:8095/docs`

---

### Networking & Reverse Proxy (Host vs. Bridge / Caddy)

- **Bridge Mode (default in `docker-compose.yml`):** Includes `extra_hosts: ["host.docker.internal:host-gateway"]`. Point `.env` at host-published services using `http://host.docker.internal:8096` (Jellyfin), `http://host.docker.internal:8085` (qBittorrent), and `http://host.docker.internal:9696/1/api` (Prowlarr).
- **Shared Docker Network:** Uncomment the `networks:` blocks in `docker-compose.yml` to reach containers directly by service name (`http://jellyfin:8096`, `http://qbittorrent:8080`, `http://prowlarr:9696/1/api`).
- **Host Network Mode (useful if UFW blocks Docker bridge -> host traffic):** Comment out `ports:` and `extra_hosts:` in `docker-compose.yml`, uncomment `network_mode: "host"`, set `APP_PORT: "${HOST_PORT:-8095}"`, and use `127.0.0.1` in `.env`.
- **Caddy Reverse Proxy (Subdomain):** MediaHub serves root-relative assets (`/static/*`, `/api/v1/*`, `/health`), so proxy it on its own subdomain and protect public access with auth (e.g., `basic_auth`, Authelia, or Tailscale):
  ```caddyfile
  mediahub.yourdomain.com {
      reverse_proxy 127.0.0.1:8095
  }
  ```
- **Client IPs behind a proxy (`TRUSTED_PROXIES`, optional):** Login rate limiting is per client IP. By default MediaHub uses the first `X-Forwarded-For` entry as-is, which is fine on a home LAN but lets a client fake its address to dodge the limit. If MediaHub is reachable from the internet, set `TRUSTED_PROXIES` to your proxy's address or network (in Docker bridge mode, the Docker network range, e.g. `172.16.0.0/12`): `X-Forwarded-For` is then honoured only from those peers, and only the address your proxy appended is used.

---

### Web UI Walkthrough

1. **Settings Tab (First-Time Setup):**
   - Enter your **Jellyfin** URL + API key and click **Test Connection**.
   - Enter your **qBittorrent** URL + credentials and click **Test Connection**.
   - Choose **Metadata Provider**:
     - `tmdb`: Enter your free TMDB v3 API Key or v4 Read Access Token from `themoviedb.org` -> *Settings -> API*.
     - `mock`: Use the built-in sample catalog (`Dune: Part Two`, `Inception`, `Interstellar`, `Blade Runner 2049`, `Severance`, `Andor`, `The Last of Us`) with zero API keys.
   - Choose **Indexer Provider**: `prowlarr` (Prowlarr base URL + API key), `torznab` (Torznab XML URL + API key), or `mock` for deterministic test magnets. Click **Test Indexer** to verify connectivity.
   - Tune **Quality & Size Limits** (`max_movie_size_gb`, `max_episode_size_gb`, `max_season_pack_size_gb`, `reject_remux`, `prefer_x265`) and click **Preview Paths** to verify your naming templates, then **Save Settings**.
2. **Discover Tab:**
   - Already-available titles synced from Jellyfin appear in the **Ready to Watch** shelf at the top (with optional **Watch in Jellyfin** links when Jellyfin URL is configured).
   - Switch between **Trending**, **Popular Movies**, **Popular TV**, **Top Rated**, and **Upcoming** feeds, or run a keyword search.
   - Click a card's **Request** button to request immediately, or click anywhere else on the card to open the details modal (and pick specific TV seasons or episodes).
3. **Requests Tab:**
   - Track pending, approved, downloading, completed, and failed requests; approve, reject, retry, or delete items, or trigger **Process Approved** immediately.
4. **Library Tab:**
   - Run **Sync Jellyfin** from the top bar to populate already-available movies and TV episodes.
   - Filter items, toggle `monitored`, switch quality profiles, open the **Episodes** drawer for TV series, or click **Grab** for manual search.
5. **Downloads & Imports Tab:**
   - Monitor active qBittorrent transfers, seeding badges, and import history (`hardlink` / `move` / `copy` / `skipped_existing`), retry failed/removed imports, or remove stale rows.

> **Jellyfin On-Demand Subtitles (`:ro` mount note):** MediaHub automatically hardlinks/moves bundled subtitles (`.srt`, `.ass`, `.ssa`, `.vtt`) from torrents during import. If Jellyfin mounts your media read-only (`:ro`) and uses an OpenSubtitles plugin, keep **"Save subtitles into media folders"** unchecked in Jellyfin library settings so Jellyfin stores downloaded subtitles in its own config folder.

---

### Naming Templates Reference

| Media Type | Default Template | Rendered Example |
|---|---|---|
| **Movie** | `{Title} ({Year})/{Title} ({Year}) - {Quality}` | `Dune - Part Two (2024)/Dune - Part Two (2024) - 1080p.mkv` |
| **TV** | `{Series Title}/Season {00}/{Series Title} - S{00}E{00}` | `Severance/Season 01/Severance - S01E02.mkv` |

**Supported Placeholders:**
- Movies: `{Title}`, `{Year}`, `{Quality}`
- TV: `{Series Title}` (or `{Title}`), `Season {00}` / `{Season:00}` / `{Season}`, `E{00}` / `{Episode:00}` / `{Episode}`, `{Episode Title}`, `{Quality}`

---

### Configuration Reference

All settings are configurable via environment variables / `.env`, and runtime-editable settings can also be updated in the **Settings** UI (persisted in `app_settings` over env defaults).

#### Container & Server

| Variable | Default | Description |
|---|---|---|
| `PUID` / `PGID` | `1000` / `1000` | Host UID/GID used by the container process |
| `TZ` | `UTC` | Container timezone (e.g., `America/Toronto`) |
| `APP_HOST` / `APP_PORT` | `0.0.0.0` / `8080` | Bind host & internal app port |
| `HOST_PORT` | `8095` | Host port mapped to container port `8080` in Compose |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `json` | Log verbosity and format (`json` or `text`) |
| `SHUTDOWN_GRACE_SECONDS` | `15` | Graceful worker stop timeout on shutdown |
| `ENABLE_WORKERS` | `true` | Enable periodic background loops |

#### Database & Paths

| Variable | Default | Description |
|---|---|---|
| `CONFIG_DIR` | `./config` | Host path mounted to `/config` |
| `MEDIA_DIR` | `./data` | Unified host path mounted to `/media` |
| `DATABASE_URL` | `sqlite:////config/mediahub.db` | SQLite (`sqlite:///...`) or PostgreSQL (`postgresql://...`) URL |
| `DOWNLOADS_ROOT` | `/media/downloads` | Completed torrent root inside the container |
| `MOVIES_ROOT` | `/media/movies` | Jellyfin Movies root inside the container |
| `TV_ROOT` | `/media/tv` | Jellyfin TV root inside the container |
| `EXTRA_MOVIE_ROOTS` / `EXTRA_TV_ROOTS` | `""` / `""` | Additional named folders (`Name=/path`, newline or comma separated; e.g., `Kids Movies=/media/kids_movies`) |
| `QBITTORRENT_REMOTE_PATH_PREFIX` | `""` | Optional prefix stripped from qBittorrent `content_path` before joining `DOWNLOADS_ROOT` |

#### Integrations, Providers & Automation

| Variable | Default | Description |
|---|---|---|
| `JELLYFIN_URL` / `JELLYFIN_API_KEY` | `""` / `""` | Jellyfin base URL & API token (`X-Emby-Token`) |
| `JELLYFIN_PUBLIC_URL` | `""` | Optional browser-reachable URL for **Watch in Jellyfin** links (falls back to `JELLYFIN_URL`) |
| `JELLYFIN_TIMEOUT_SECONDS` | `15` | Jellyfin HTTP timeout |
| `QBITTORRENT_URL` | `""` | qBittorrent WebUI URL |
| `QBITTORRENT_USERNAME` / `QBITTORRENT_PASSWORD` | `""` / `""` | qBittorrent WebUI credentials |
| `QBITTORRENT_MOVIE_CATEGORY` / `QBITTORRENT_TV_CATEGORY` | `mediahub-movies` / `mediahub-tv` | Dedicated qBittorrent categories |
| `QBITTORRENT_TAG` | `mediahub` | Tag applied to MediaHub-submitted torrents |
| `QBITTORRENT_TIMEOUT_SECONDS` | `15` | qBittorrent HTTP timeout |
| `METADATA_PROVIDER` / `TMDB_API_KEY` | `tmdb` / `""` | `tmdb` or `mock`; TMDB v3 key or v4 Bearer token |
| `TMDB_CACHE_TTL_SECONDS` / `TMDB_DETAILS_CACHE_TTL_SECONDS` | `1800` / `21600` | TTLs for search/trending and details/season caches |
| `INDEXER_PROVIDER` / `INDEXER_URL` / `INDEXER_API_KEY` | `prowlarr` *(env)* / `torznab` *(default)* | `prowlarr`, `torznab`, or `mock` |
| `INDEXER_MIN_SEEDERS` | `1` | Minimum seeders required to accept a release |
| `DEFAULT_QUALITY_PROFILE` | `1080p` | Default profile (`2160p`, `1080p`, `720p`, `any`) |
| `MAX_MOVIE_SIZE_GB` | `8.0` | Max movie release size in GB (`0` = unlimited) |
| `MAX_EPISODE_SIZE_GB` | `2.0` | Max single TV episode size in GB (`0` = unlimited) |
| `MAX_SEASON_PACK_SIZE_GB` | `20.0` | Max TV season pack size in GB (`0` = unlimited) |
| `REJECT_REMUX` | `true` | Skip `REMUX` / `BDRemux` releases |
| `PREFER_X265` | `false` | Boost `x265` / `H.265` / `HEVC` releases and break ties toward smaller sizes |
| `AUTO_APPROVE_REQUESTS` | `false` | Automatically approve and search new requests |
| `MOVIE_NAMING_TEMPLATE` | `{Title} ({Year})/{Title} ({Year}) - {Quality}` | Movie relative path template |
| `TV_NAMING_TEMPLATE` | `{Series Title}/Season {00}/{Series Title} - S{00}E{00}` | TV episode relative path template |
| `IMPORT_STRATEGY` | `auto` | `auto`, `hardlink`, `move`, or `copy` |
| `MIN_VIDEO_SIZE_MB` | `50` | Minimum video file size during discovery |
| `ALLOW_OVERWRITE_IMPORTS` | `false` | Overwrite existing destination files (if not identical inode) |
| `JELLYFIN_SYNC_INTERVAL_SECONDS` | `300` | Jellyfin library sync interval |
| `DOWNLOAD_POLL_INTERVAL_SECONDS` | `30` | qBittorrent poll & import interval |
| `REQUEST_PROCESS_INTERVAL_SECONDS` | `45` | Approved request retry/search interval |
| `AUTH_USERNAME` / `AUTH_PASSWORD` | `""` / `""` | Optional built-in login credentials (env-only; both non-empty enables auth) |
| `AUTH_SECRET_KEY` | `""` *(auto)* | Optional HMAC session signing secret (auto-generated & stored in DB if empty) |
| `AUTH_SESSION_TTL_HOURS` | `168` | Session cookie lifetime in hours (`168` = 7 days) |
| `AUTH_COOKIE_SECURE` | `false` | Force `Secure` cookie flag (also auto-enabled over HTTPS / `X-Forwarded-Proto: https`) |
| `TRUSTED_PROXIES` | `""` | Optional comma-separated IPs/CIDRs of reverse proxies whose `X-Forwarded-For` is trusted for login rate limiting (empty = first `X-Forwarded-For` entry used as-is, as before; set it for internet-facing setups) |

---

### REST API Overview

Interactive Swagger/OpenAPI documentation is served at **`/docs`** (protected when built-in auth is enabled).

| Group | Method & Path | Purpose |
|---|---|---|
| **Health & Auth** | `GET /health` | Unauthenticated DB check (`200` / `503`), worker snapshots, integration flags |
| | `GET /api/v1/auth/status`, `POST /api/v1/auth/login`, `POST /api/v1/auth/logout` | Session auth status, cookie sign-in (with per-IP rate limiting), and sign-out |
| **Discover** | `GET /api/v1/discover/trending`, `popular`, `top-rated`, `upcoming` | Browse feeds (`media_type`, `page`) |
| | `GET /api/v1/discover/search` | Keyword search (`q`, `media_type=multi\|movie\|tv`, `page`) |
| | `GET /api/v1/discover/{media_type}/{tmdb_id}` | Detailed metadata, cast/crew, seasons, availability |
| | `GET /api/v1/discover/tv/{tmdb_id}/season/{season_number}` | Season episode list + per-episode availability |
| **Requests** | `GET /api/v1/requests`, `POST /api/v1/requests` | List or submit media requests |
| | `POST /api/v1/requests/{id}/approve\|reject\|retry`, `DELETE /api/v1/requests/{id}` | Manage request lifecycle |
| **Library** | `GET /api/v1/library`, `GET /api/v1/library/{id}` | List library items or fetch TV seasons/episodes |
| | `GET /api/v1/jellyfin/image/{item_id}` | Proxy Jellyfin primary posters for synced items |
| | `PATCH /api/v1/library/{id}`, `PATCH /api/v1/library/{id}/episodes/{ep_id}` | Update monitoring, quality profile, root folder |
| | `POST /api/v1/library/{id}/search`, `DELETE /api/v1/library/{id}` | Trigger manual grab or safe delete (`?delete_files=`, `delete_torrents=`, `delete_torrent_files=`) |
| **Downloads & Imports** | `GET /api/v1/downloads`, `POST /api/v1/downloads/{id}/retry`, `DELETE /api/v1/downloads/{id}`, `GET /api/v1/imports` | Inspect torrent states, retry/delete records, view import ledger |
| **Operations** | `POST /api/v1/operations/sync-jellyfin\|poll-downloads\|process-requests` | Trigger worker cycles on demand |
| **Settings** | `GET /api/v1/root-folders`, `GET /api/v1/settings`, `PUT /api/v1/settings` | List named root folders; read (masked secrets) or update runtime configuration |
| | `POST /api/v1/settings/test-jellyfin\|test-qbittorrent\|test-indexer\|preview-naming` | Test service connectivity and preview naming templates |

---

### Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Run the full unit and integration test suite
pytest -v

# Run the same suite against PostgreSQL (needs pip install -e ".[dev,postgres]").
# WARNING: the database's public schema is dropped and recreated for every test.
MEDIAHUB_TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/mediahub_test pytest -v

# Run locally in zero-dependency mock mode
METADATA_PROVIDER=mock INDEXER_PROVIDER=mock \
DATABASE_URL=sqlite:///./local.db \
DOWNLOADS_ROOT=./data/downloads MOVIES_ROOT=./data/media/movies TV_ROOT=./data/media/tv \
uvicorn mediahub.main:app --reload --port 8080
```

---

### Troubleshooting

- **Permission denied opening `/config/mediahub.db`:** Pre-create `mkdir -p config` on the host before starting Docker Compose so `./config` is owned by `1000:1000` (not `root:root`), or run `chown -R 1000:1000 ./config`.
- **Cross-filesystem (`EXDEV`) copy warnings in logs:** Ensure `DOWNLOADS_ROOT`, `MOVIES_ROOT`, and `TV_ROOT` sit under one shared `MEDIA_DIR:/media` mount on the same host filesystem, and configure `QBITTORRENT_REMOTE_PATH_PREFIX` if qBittorrent uses a different internal path prefix.
- **Connection refused / timeout to `host.docker.internal`:** If UFW or firewall rules block traffic from Docker bridge subnets to host-networked Jellyfin/qBittorrent, either allow the Docker bridge subnet in UFW or switch MediaHub to `network_mode: "host"` in `docker-compose.yml` (using `127.0.0.1` URLs).
- **TMDB errors in Discover:** Set `TMDB_API_KEY` in `.env` (or Settings UI), or set `METADATA_PROVIDER=mock` to use the built-in catalog.
- **Running safely alongside existing Radarr/Sonarr:** Keep `AUTO_APPROVE_REQUESTS=false` while testing; MediaHub isolates its torrents under `mediahub-movies` / `mediahub-tv` categories and `mediahub` tags.

---

## Project Status, Security & Disclosure

### Project status & current limitations

MediaHub is young (first release: November 2026). Expect rough edges, read the
[changelog](CHANGELOG.md) before upgrading, and pin a version tag (for example
`ghcr.io/anick16/mediahub:0.2`) if you want to choose when to upgrade. It does not yet replace everything
Radarr, Sonarr and Jellyseerr do. Today it does **not**:

- **Support more than one user.** There is one admin login from `.env`, with no per-user accounts, roles or request limits.
- **Watch for new episodes.** A request is searched when it is approved (and retried while it stays approved). Newly aired episodes and missing movies are not monitored automatically.
- **Support other download clients or media servers.** qBittorrent and Jellyfin are the only ones. Usenet results are skipped, and there is no Plex or Emby support.
- **Upgrade or blocklist releases.** A release is chosen once; there is no automatic upgrade to a better one later and no blocklist for bad releases.
- **Send notifications.**
- **Handle every naming edge case.** Only the first `SxxExx` number in a filename is recognised, so multi-episode files and absolute (anime-style) numbering are not handled.
- **Import an existing Radarr or Sonarr setup.** Items already in Jellyfin are matched by the library sync, but history and settings are not imported.

Under consideration: Jellyfin sign-in with per-user requests, automatic episode monitoring, and notifications.

### Security notes

MediaHub holds the credentials for your Jellyfin server, qBittorrent client, indexer and TMDB account, and it can
write and delete files in your media folders. Before exposing it beyond your home network:

- **Login is off by default.** Set `AUTH_USERNAME` and `AUTH_PASSWORD` in `.env` to turn it on.
- **Saved keys are stored unencrypted** in the database (`/config/mediahub.db`). Protect that folder as you would the keys.
- **Use HTTPS and `TRUSTED_PROXIES`** behind a reverse proxy, and do not publish the port directly to the internet.

See [SECURITY.md](SECURITY.md) for the full checklist and how to report a vulnerability privately.

### How this project is built

MediaHub is developed with the help of AI coding assistants, mainly [Claude Code](https://claude.com/claude-code).
Commits made with AI assistance carry a `Co-Authored-By` trailer, so you can see which ones with `git log`.

What that means in practice:

- Changes land through pull requests that the maintainer reviews and merges. Every pull request runs the CI suite: tests on Python 3.12 and 3.13, a full run against PostgreSQL, linting, and a Docker boot check.
- There are over 60 automated tests, including ones for import path safety, authentication, concurrency and database behaviour.
- Please read the code and the security notes before giving it your API keys. Review and bug reports are welcome.

### Legal

MediaHub does not host, index or provide any media. It automates your own Jellyfin, qBittorrent and indexer setup.
You are responsible for what you download and for following the laws that apply to you.

---

## Contributing & License

- Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup and test commands.
- Released under the [MIT License](LICENSE).
