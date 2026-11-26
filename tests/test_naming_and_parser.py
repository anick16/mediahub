"""Tests for media naming templates, segment sanitization, quality & episode parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediahub.services.naming import (
    extract_quality,
    parse_episode_numbers,
    render_movie_relative_path,
    render_tv_relative_path,
    sanitize_segment,
)


def test_sanitize_segment_replaces_colons_and_unsafe_chars() -> None:
    assert sanitize_segment("Dune: Part Two") == "Dune - Part Two"
    assert sanitize_segment('Movie? Name* <2024>| "Cut"') == "Movie Name 2024 Cut"


def test_sanitize_segment_rejects_traversal_and_empty() -> None:
    with pytest.raises(ValueError):
        sanitize_segment("..")
    with pytest.raises(ValueError):
        sanitize_segment(".")
    with pytest.raises(ValueError):
        sanitize_segment("///...")


def test_movie_template_rendering() -> None:
    rel = render_movie_relative_path(
        "{Title} ({Year})/{Title} ({Year}) - {Quality}",
        title="Dune: Part Two",
        year=2024,
        quality="2160p",
        extension=".MKV",
    )
    assert rel == Path("Dune - Part Two (2024)/Dune - Part Two (2024) - 2160p.mkv")


def test_movie_template_sanitizes_traversal_chars_in_title() -> None:
    rel = render_movie_relative_path(
        "{Title} ({Year})/{Title} ({Year}) - {Quality}",
        title="../../etc/passwd",
        year=2024,
        quality="1080p",
        extension=".mkv",
    )
    assert ".." not in rel.parts
    assert len(rel.parts) == 2


def test_tv_template_rendering_default_and_episode_title() -> None:
    rel = render_tv_relative_path(
        "{Series Title}/Season {00}/{Series Title} - S{00}E{00}",
        series_title="WALL-E: The Series",
        season=1,
        episode=5,
        extension=".mkv",
    )
    assert rel == Path("WALL-E - The Series/Season 01/WALL-E - The Series - S01E05.mkv")

    rel_with_ep = render_tv_relative_path(
        "{Series Title}/Season {Season:00}/{Series Title} - S{Season:00}E{Episode:00} - {Episode Title}",
        series_title="Severance",
        season=2,
        episode=3,
        episode_title="Who Is Alive?",
        extension=".mp4",
    )
    assert rel_with_ep == Path(
        "Severance/Season 02/Severance - S02E03 - Who Is Alive.mp4"
    )


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Severance.S01E05.1080p.WEB-DL.mkv", (1, 5)),
        ("andor.s2e10.720p.mkv", (2, 10)),
        ("Show.3x07.HDTV.mp4", (3, 7)),
        ("Dune.Part.Two.2024.2160p.x265.mkv", None),
    ],
)
def test_parse_episode_numbers(filename: str, expected: tuple[int, int] | None) -> None:
    assert parse_episode_numbers(filename) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Movie.2024.2160p.UHD.BluRay.mkv", "2160p"),
        ("Movie.2024.4K.WEB-DL.mkv", "2160p"),
        ("Movie.2024.1080p.BluRay.mkv", "1080p"),
        ("Movie.2024.720p.HDTV.mkv", "720p"),
        ("Movie.2024.x264.mkv", "1080p"),
    ],
)
def test_extract_quality(text: str, expected: str) -> None:
    assert extract_quality(text) == expected
