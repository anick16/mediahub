"""Tests for TMDB metadata client (caching + 429 retry) and Torznab/Mock indexers."""

from __future__ import annotations

import httpx
import pytest

from mediahub.db.repository import MediaRepository
from mediahub.models.schemas import ReleaseCandidate
from mediahub.providers.indexers import (
    IndexerError,
    MockIndexer,
    ProwlarrIndexer,
    ReleaseRanker,
    TorznabIndexer,
)
from mediahub.providers.metadata import (
    MetadataNotConfiguredError,
    MetadataRateLimitError,
    TMDBClient,
)


@pytest.mark.asyncio
async def test_tmdb_client_caching_and_429_backoff(repo: MediaRepository) -> None:
    calls: dict[str, int] = {"count": 0}
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        if request.url.path == "/3/search/multi":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 693134,
                            "media_type": "movie",
                            "title": "Dune: Part Two",
                            "release_date": "2024-02-27",
                            "overview": "Paul Atreides...",
                            "vote_average": 8.2,
                        }
                    ]
                },
            )
        if request.url.path == "/3/tv/95396":
            return httpx.Response(
                200,
                json={
                    "id": 95396,
                    "name": "Severance",
                    "first_air_date": "2022-02-18",
                    "tagline": "We are here because we are not all there.",
                    "episode_run_time": [55],
                    "created_by": [{"name": "Dan Erickson"}],
                    "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 9}],
                    "external_ids": {"tvdb_id": 371980, "imdb_id": "tt11280740"},
                    "credits": {"cast": [{"name": "Adam Scott"}, {"name": "Britt Lower"}]},
                },
            )
        if request.url.path == "/3/movie/693134":
            return httpx.Response(
                200,
                json={
                    "id": 693134,
                    "title": "Dune: Part Two",
                    "release_date": "2024-02-27",
                    "tagline": "Long live the fighters.",
                    "runtime": 166,
                    "status": "Released",
                    "genres": [{"name": "Science Fiction"}],
                    "external_ids": {"imdb_id": "tt15239678"},
                    "credits": {
                        "cast": [{"name": "Timothée Chalamet"}, {"name": "Zendaya"}],
                        "crew": [{"name": "Denis Villeneuve", "job": "Director"}],
                    },
                },
            )
        if request.url.path == "/3/tv/95396/season/1":
            return httpx.Response(
                200,
                json={
                    "episodes": [
                        {
                            "season_number": 1,
                            "episode_number": 1,
                            "name": "Good News About Hell",
                            "air_date": "2022-02-18",
                        }
                    ]
                },
            )
        if request.url.path == "/3/movie/top_rated":
            page = request.url.params.get("page", "1")
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 100 + int(page),
                            "title": f"Top Rated Page {page}",
                            "release_date": "2024-01-01",
                            "vote_average": 9.0,
                        }
                    ]
                },
            )
        if request.url.path == "/3/movie/upcoming":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 2001,
                            "title": "Upcoming Feature",
                            "release_date": "2026-12-01",
                            "vote_average": 7.5,
                        }
                    ]
                },
            )
        if request.url.path == "/3/movie/101":
            return httpx.Response(200, json={"id": 101, "title": "Minimal Movie"})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.themoviedb.org/3"
    ) as client:
        tmdb = TMDBClient(
            "v3-test-key",
            repository=repo,
            client=client,
            sleep_fn=fake_sleep,
        )
        # First search hits 429 once, backs off 2s, then succeeds
        results = await tmdb.search("Dune")
        assert len(results) == 1
        assert results[0].title == "Dune: Part Two"
        assert sleeps == [2.0]
        assert calls["count"] == 2

        # Second identical search hits cache -> no additional HTTP request
        cached_results = await tmdb.search("Dune")
        assert len(cached_results) == 1
        assert calls["count"] == 2

        # Details & season parsing (TV and Movie, with and without full credits)
        details = await tmdb.get_details("tv", 95396)
        assert details.tvdb_id == 371980
        assert details.seasons[0].season_number == 1
        assert details.tagline == "We are here because we are not all there."
        assert details.runtime_minutes == 55
        assert details.release_date == "2022-02-18"
        assert details.director_or_creator == "Dan Erickson"
        assert details.cast == ["Adam Scott", "Britt Lower"]

        movie_details = await tmdb.get_details("movie", 693134)
        assert movie_details.runtime_minutes == 166
        assert movie_details.director_or_creator == "Denis Villeneuve"
        assert movie_details.cast == ["Timothée Chalamet", "Zendaya"]
        assert movie_details.imdb_id == "tt15239678"

        minimal_movie = await tmdb.get_details("movie", 101)
        assert minimal_movie.title == "Minimal Movie"
        assert minimal_movie.cast == []
        assert minimal_movie.director_or_creator == ""
        assert minimal_movie.runtime_minutes is None

        eps = await tmdb.get_season_episodes(95396, 1)
        assert eps[0].title == "Good News About Hell"

        # Top rated pagination (distinct cache keys per page) & upcoming feed
        tr_p1 = await tmdb.top_rated("movie", page=1)
        tr_p2 = await tmdb.top_rated("movie", page=2)
        assert tr_p1[0].tmdb_id == 101
        assert tr_p2[0].tmdb_id == 102
        up = await tmdb.upcoming(page=1)
        assert up[0].title == "Upcoming Feature"
        assert up[0].media_type == "movie"


@pytest.mark.asyncio
async def test_tmdb_missing_key_and_persistent_429_error() -> None:
    tmdb_empty = TMDBClient("")
    with pytest.raises(MetadataNotConfiguredError):
        await tmdb_empty.trending()

    async def no_sleep(_d: float) -> None:
        return None

    def always_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(always_429), base_url="https://api.themoviedb.org/3"
    ) as client:
        tmdb = TMDBClient("key", client=client, max_retries=1, sleep_fn=no_sleep)
        with pytest.raises(MetadataRateLimitError):
            await tmdb.popular("movie")


@pytest.mark.asyncio
async def test_torznab_xml_parsing_and_release_ranker() -> None:
    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/database">
      <channel>
        <item>
          <title>Dune.Part.Two.2024.1080p.HDCAM.x264-BAD</title>
          <enclosure url="magnet:?xt=urn:btih:1111111111111111111111111111111111111111" length="1500000000" type="application/x-bittorrent" />
          <torznab:attr name="seeders" value="250" />
        </item>
        <item>
          <title>Dune.Part.Two.2024.2160p.UHD.BluRay.x265-GROUP</title>
          <enclosure url="magnet:?xt=urn:btih:2222222222222222222222222222222222222222" length="18000000000" type="application/x-bittorrent" />
          <torznab:attr name="seeders" value="15" />
          <torznab:attr name="infohash" value="2222222222222222222222222222222222222222" />
        </item>
        <item>
          <title>Dune.Part.Two.2024.1080p.WEB-DL.DDP5.1-GOOD</title>
          <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:3333333333333333333333333333333333333333" />
          <torznab:attr name="size" value="5400000000" />
          <torznab:attr name="seeders" value="90" />
        </item>
      </channel>
    </rss>"""

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sample_xml)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://prowlarr.local"
    ) as client:
        indexer = TorznabIndexer("http://prowlarr.local", "idx-key", client=client)
        candidates = await indexer.search_movie("Dune: Part Two", year=2024, tmdb_id=693134)
        assert len(candidates) == 3

        ranked = ReleaseRanker.rank(candidates, preferred_quality="1080p", min_seeders=1)
        # CAM release filtered out; 1080p WEB-DL wins over 2160p when preferred_quality=1080p
        assert len(ranked) == 2
        assert ranked[0].quality == "1080p"
        assert "GOOD" in ranked[0].title

    # MockIndexer sanity + zero-seeder filtering
    mock_idx = MockIndexer()
    tv_cands = await mock_idx.search_tv("Severance", season=1)
    assert len(tv_cands) == 3
    zero_seed = ReleaseCandidate(
        title="Severance.S01.1080p.WEB-DL",
        download_uri="magnet:?xt=urn:btih:4444444444444444444444444444444444444444",
        indexer="test",
        seeders=0,
        quality="1080p",
    )
    assert ReleaseRanker.rank([zero_seed], min_seeders=1) == []


@pytest.mark.asyncio
async def test_prowlarr_indexer_search_categories_fallback_and_ping() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, str(request.url.query)))
        if request.headers.get("X-Api-Key") != "prow-key":
            return httpx.Response(401)
        if request.url.path == "/api/v1/system/status":
            return httpx.Response(200, json={"version": "1.25.0"})
        if request.url.path == "/api/v1/indexer":
            return httpx.Response(
                200,
                json=[{"id": 1, "enable": True}, {"id": 2, "enable": False}],
            )
        if request.url.path == "/api/v1/search":
            # Simulate empty when categories=2000 is sent, succeed on fallback without categories
            if "categories=2000" in str(request.url.query):
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "title": "Scarface.1983.1080p.BluRay.nzb",
                        "protocol": "usenet",
                        "downloadUrl": "http://prowlarr.local/dl/1",
                        "seeders": 99,
                    },
                    {
                        "title": "Scarface.1983.1080p.BluRay.x264-GROUP",
                        "protocol": "torrent",
                        "indexer": "1337x",
                        "magnetUrl": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "downloadUrl": "http://prowlarr.local/1/download?x=1",
                        "size": 8500000000,
                        "seeders": 47,
                    },
                    {
                        "title": "Scarface.1983.720p.WEB-DL-ALT",
                        "protocol": "torrent",
                        "indexer": "YTS",
                        "downloadUrl": "http://prowlarr.local/2/download?x=2",
                        "size": 1500000000,
                        "seeders": 12,
                    },
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://prowlarr.local"
    ) as client:
        # Also verify stripping accidental /1/api Torznab suffix
        idx = ProwlarrIndexer("http://prowlarr.local/1/api", "prow-key", client=client)
        assert idx.base_url == "http://prowlarr.local"
        ping = await idx.ping()
        assert ping["enabled_indexers"] == 1
        assert ping["total_indexers"] == 2

        results = await idx.search_movie("Scarface", year=1983)
        assert len(results) == 2
        assert results[0].download_uri.startswith("magnet:")
        assert results[0].indexer == "1337x"
        assert results[1].download_uri == "http://prowlarr.local/2/download?x=2"


@pytest.mark.asyncio
async def test_torznab_error_xml_and_search_fallback() -> None:
    seen_types: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        t_param = request.url.params.get("t", "")
        seen_types.append(t_param)
        if request.url.params.get("q") == "badxml":
            return httpx.Response(200, text="<html><body>Not Torznab</body></html>")
        if t_param == "movie":
            return httpx.Response(
                200,
                text='<error code="202" description="No such function (movie)" />',
            )
        if t_param == "search":
            return httpx.Response(
                200,
                text="""<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/database">
                  <channel><item>
                    <title>Scarface.1983.1080p.BluRay</title>
                    <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" />
                    <torznab:attr name="seeders" value="25" />
                  </item></channel></rss>""",
            )
        return httpx.Response(200, text="<rss><channel /></rss>")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://torznab.local"
    ) as client:
        idx = TorznabIndexer("http://torznab.local/1/api", "key", client=client)
        results = await idx.search_movie("Scarface", year=1983)
        assert len(results) == 1
        assert seen_types == ["movie", "search"]

        with pytest.raises(IndexerError, match="prowlarr"):
            await idx._query({"t": "search", "q": "badxml"})


def test_release_ranker_size_caps_remux_and_x265() -> None:
    gb = 1024**3
    candidates = [
        ReleaseCandidate(
            title="Movie.2024.1080p.BluRay.REMUX-BIG",
            download_uri="magnet:?xt=urn:btih:1111111111111111111111111111111111111111",
            indexer="test",
            seeders=100,
            size_bytes=35 * gb,
            quality="1080p",
        ),
        ReleaseCandidate(
            title="Movie.2024.1080p.BluRay.x264-LARGE",
            download_uri="magnet:?xt=urn:btih:2222222222222222222222222222222222222222",
            indexer="test",
            seeders=90,
            size_bytes=14 * gb,
            quality="1080p",
        ),
        ReleaseCandidate(
            title="Movie.2024.1080p.WEB-DL.x264-MED",
            download_uri="magnet:?xt=urn:btih:3333333333333333333333333333333333333333",
            indexer="test",
            seeders=80,
            size_bytes=6 * gb,
            quality="1080p",
        ),
        ReleaseCandidate(
            title="Movie.2024.1080p.WEB-DL.x265-COMPACT",
            download_uri="magnet:?xt=urn:btih:4444444444444444444444444444444444444444",
            indexer="test",
            seeders=70,
            size_bytes=int(2.2 * gb),
            quality="1080p",
        ),
    ]

    capped = ReleaseRanker.rank(
        candidates,
        preferred_quality="1080p",
        min_seeders=1,
        max_size_gb=8.0,
        reject_remux=True,
        prefer_x265=True,
    )
    assert [c.title for c in capped] == [
        "Movie.2024.1080p.WEB-DL.x265-COMPACT",
        "Movie.2024.1080p.WEB-DL.x264-MED",
    ]

    # Backwards-compatible defaults allow REMUX and unlimited size
    unbounded = ReleaseRanker.rank(candidates, preferred_quality="1080p", min_seeders=1)
    assert len(unbounded) == 4
    assert unbounded[0].title == "Movie.2024.1080p.BluRay.REMUX-BIG"
