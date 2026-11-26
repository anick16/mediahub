"""Media filename parsing, sanitization, and naming template renderer."""

from __future__ import annotations

import re
from pathlib import Path

_FORBIDDEN_CHARS_RE = re.compile(r'[/\\?*"<>|\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_EPISODE_RE_LIST = (
    re.compile(r"(?i)\bS(\d{1,2})[._ -]?E(\d{1,3})\b"),
    re.compile(r"(?i)\b(\d{1,2})x(\d{1,3})\b"),
)


def sanitize_segment(name: str) -> str:
    """Sanitize a single path segment so it cannot escape directories or use illegal chars."""
    cleaned = name.replace(":", " -")
    cleaned = _FORBIDDEN_CHARS_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Path segment resolves to empty or unsafe value: {name!r}")
    return cleaned


def extract_quality(text: str, default: str = "1080p") -> str:
    """Extract normalized video resolution tag from a release or filename."""
    upper = text.upper()
    if re.search(r"\b(2160P|4K|UHD)\b", upper):
        return "2160p"
    if re.search(r"\b1080P\b", upper):
        return "1080p"
    if re.search(r"\b720P\b", upper):
        return "720p"
    if re.search(r"\b(480P|SD)\b", upper):
        return "480p"
    return default


def parse_episode_numbers(filename: str) -> tuple[int, int] | None:
    """Parse (season_number, episode_number) from a release or video filename."""
    for pattern in _EPISODE_RE_LIST:
        match = pattern.search(filename)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def _normalize_extension(extension: str) -> str:
    ext = extension.strip().lower()
    if not ext:
        return ".mkv"
    if not ext.startswith("."):
        ext = f".{ext}"
    if any(ch in ext for ch in ("/", "\\", "..")) or len(ext) > 10:
        raise ValueError(f"Unsafe file extension: {extension!r}")
    return ext


def _sanitize_relative_template_path(rendered: str, extension: str) -> Path:
    parts = [p for p in re.split(r"[/\\]+", rendered.strip()) if p.strip()]
    if not parts:
        raise ValueError("Rendered naming template produced an empty path")
    sanitized = [sanitize_segment(part) for part in parts]
    ext = _normalize_extension(extension)
    sanitized[-1] = sanitize_segment(f"{sanitized[-1]}") + ext
    return Path(*sanitized)


def render_movie_relative_path(
    template: str,
    title: str,
    year: int | None,
    quality: str = "1080p",
    extension: str = ".mkv",
) -> Path:
    """Render a safe relative movie path from a Radarr-style naming template."""
    safe_title = sanitize_segment(title)
    safe_quality = sanitize_segment(quality or "1080p")

    rendered = template
    if year is not None:
        rendered = rendered.replace("{Year}", str(year))
    else:
        rendered = rendered.replace("({Year})", "").replace("{Year}", "")

    rendered = rendered.replace("{Title}", safe_title)
    rendered = rendered.replace("{Quality}", safe_quality)
    return _sanitize_relative_template_path(rendered, extension)


def render_tv_relative_path(
    template: str,
    series_title: str,
    season: int,
    episode: int,
    episode_title: str = "",
    quality: str = "1080p",
    extension: str = ".mkv",
) -> Path:
    """Render a safe relative TV episode path from a Sonarr-style naming template."""
    safe_series = sanitize_segment(series_title)
    safe_quality = sanitize_segment(quality or "1080p")
    safe_ep_title = sanitize_segment(episode_title) if episode_title.strip() else ""

    # Replace context-aware {00} / {0} tokens BEFORE substituting series/episode titles
    # so letters inside titles (e.g. "WALL-E") cannot affect token matching.
    rendered = template
    rendered = re.sub(
        r"(?i)(season\s*|s)\{(0+)\}",
        lambda m: f"{m.group(1)}{season:0{len(m.group(2))}d}",
        rendered,
    )
    rendered = re.sub(
        r"(?i)(episode\s*|e)\{(0+)\}",
        lambda m: f"{m.group(1)}{episode:0{len(m.group(2))}d}",
        rendered,
    )

    rendered = rendered.replace("{Season:00}", f"{season:02d}")
    rendered = rendered.replace("{Season}", str(season))
    rendered = rendered.replace("{Episode:00}", f"{episode:02d}")
    rendered = rendered.replace("{Episode}", str(episode))
    rendered = rendered.replace("{Quality}", safe_quality)

    if safe_ep_title:
        rendered = rendered.replace("{Episode Title}", safe_ep_title)
    else:
        rendered = re.sub(r"\s*-\s*\{Episode Title\}", "", rendered)
        rendered = rendered.replace("{Episode Title}", "")

    rendered = rendered.replace("{Series Title}", safe_series)
    rendered = rendered.replace("{Title}", safe_series)
    return _sanitize_relative_template_path(rendered, extension)
