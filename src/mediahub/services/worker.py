"""Background periodic workers with graceful cancellation and health tracking."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from mediahub.config import RuntimeConfigManager
from mediahub.services.orchestrator import MediaOrchestrator

logger = logging.getLogger(__name__)

_CACHE_CLEANUP_INTERVAL_SECONDS = 3600


class WorkerManager:
    """Coordinates periodic sync, request-processing, and download-import background loops."""

    def __init__(
        self,
        orchestrator: MediaOrchestrator,
        config_manager: RuntimeConfigManager,
    ) -> None:
        self.orchestrator = orchestrator
        self.config_manager = config_manager
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._status: dict[str, dict[str, Any]] = {
            "jellyfin_sync": {"running": False, "last_run_at": None, "last_error": None},
            "download_poll": {"running": False, "last_run_at": None, "last_error": None},
            "request_processor": {"running": False, "last_run_at": None, "last_error": None},
            "cache_cleanup": {"running": False, "last_run_at": None, "last_error": None},
        }

    def status_snapshot(self) -> dict[str, dict[str, Any]]:
        return {name: dict(info) for name, info in self._status.items()}

    async def _run_loop(
        self,
        name: str,
        fn: Callable[[], Awaitable[Any]],
        interval_getter: Callable[[], int],
        *,
        initial_delay: float = 2.0,
    ) -> None:
        self._status[name]["running"] = True
        try:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=initial_delay)
                return
            except asyncio.TimeoutError:
                pass

            while not self._stop_event.is_set():
                try:
                    await fn()
                    self._status[name]["last_run_at"] = datetime.now(timezone.utc).isoformat()
                    self._status[name]["last_error"] = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._status[name]["last_run_at"] = datetime.now(timezone.utc).isoformat()
                    self._status[name]["last_error"] = str(exc)
                    logger.exception("Background worker tick failed", extra={"worker": name})

                interval = max(2, int(interval_getter()))
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                    break
                except asyncio.TimeoutError:
                    continue
        finally:
            self._status[name]["running"] = False

    def start(self) -> None:
        if self._tasks:
            return
        self._stop_event.clear()
        self._tasks = [
            asyncio.create_task(
                self._run_loop(
                    "jellyfin_sync",
                    self.orchestrator.sync_jellyfin_library,
                    lambda: self.config_manager.get_effective().jellyfin_sync_interval_seconds,
                    initial_delay=2.0,
                ),
                name="mediahub-jellyfin-sync",
            ),
            asyncio.create_task(
                self._run_loop(
                    "download_poll",
                    self.orchestrator.poll_downloads_and_import,
                    lambda: self.config_manager.get_effective().download_poll_interval_seconds,
                    initial_delay=3.0,
                ),
                name="mediahub-download-poll",
            ),
            asyncio.create_task(
                self._run_loop(
                    "request_processor",
                    self.orchestrator.process_approved_requests,
                    lambda: self.config_manager.get_effective().request_process_interval_seconds,
                    initial_delay=4.0,
                ),
                name="mediahub-request-processor",
            ),
            asyncio.create_task(
                self._run_loop(
                    "cache_cleanup",
                    self.orchestrator.purge_expired_cache,
                    lambda: _CACHE_CLEANUP_INTERVAL_SECONDS,
                    initial_delay=10.0,
                ),
                name="mediahub-cache-cleanup",
            ),
        ]
        logger.info("Background worker loops started")

    async def stop(self, timeout: float = 15.0) -> None:
        if not self._tasks:
            return
        self._stop_event.set()
        done, pending = await asyncio.wait(self._tasks, timeout=timeout)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled():
                task.exception()
        self._tasks.clear()
        logger.info("Background worker loops stopped")
