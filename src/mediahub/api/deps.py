"""Application dependency container and FastAPI request helpers."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request

from mediahub.config import RuntimeConfigManager
from mediahub.db.connection import Database
from mediahub.db.repository import MediaRepository
from mediahub.services.auth import AuthManager
from mediahub.services.orchestrator import MediaOrchestrator
from mediahub.services.worker import WorkerManager


@dataclass
class AppContainer:
    db: Database
    repo: MediaRepository
    config_manager: RuntimeConfigManager
    orchestrator: MediaOrchestrator
    worker_manager: WorkerManager
    auth_manager: AuthManager


def get_container(request: Request) -> AppContainer:
    return request.app.state.container
