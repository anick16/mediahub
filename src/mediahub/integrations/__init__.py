"""External service integrations (Jellyfin and qBittorrent)."""

from mediahub.integrations.jellyfin import JellyfinAuthError, JellyfinClient, JellyfinError
from mediahub.integrations.qbittorrent import (
    QBittorrentAuthError,
    QBittorrentClient,
    QBittorrentError,
    extract_magnet_hash,
    extract_torrent_infohash,
    normalize_qbit_state,
)

__all__ = [
    "JellyfinAuthError",
    "JellyfinClient",
    "JellyfinError",
    "QBittorrentAuthError",
    "QBittorrentClient",
    "QBittorrentError",
    "extract_magnet_hash",
    "extract_torrent_infohash",
    "normalize_qbit_state",
]
