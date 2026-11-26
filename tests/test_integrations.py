"""Tests for JellyfinClient and QBittorrentClient using httpx.MockTransport."""

from __future__ import annotations

import httpx
import pytest

from mediahub.integrations.jellyfin import JellyfinAuthError, JellyfinClient
from mediahub.integrations.qbittorrent import (
    QBittorrentAuthError,
    QBittorrentClient,
    extract_magnet_hash,
    extract_torrent_infohash,
    normalize_qbit_state,
)


@pytest.mark.asyncio
async def test_jellyfin_client_sync_and_refresh() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.headers.get("X-Emby-Token") != "valid-token":
            return httpx.Response(401)
        if request.url.path == "/System/Info":
            return httpx.Response(200, json={"ServerName": "HomeJellyfin", "Version": "10.9.11"})
        if request.url.path == "/Items":
            item_type = request.url.params.get("IncludeItemTypes")
            if item_type == "Movie":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {
                                "Id": "jf-m1",
                                "Name": "Inception",
                                "ProductionYear": 2010,
                                "ProviderIds": {"Tmdb": "27205"},
                                "Path": "/data/media/movies/Inception (2010)/Inception.mkv",
                            }
                        ]
                    },
                )
            if item_type == "Series":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {
                                "Id": "jf-s1",
                                "Name": "Severance",
                                "ProductionYear": 2022,
                                "ProviderIds": {"Tmdb": "95396"},
                            }
                        ]
                    },
                )
            if item_type == "Episode":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {
                                "Id": "jf-e1",
                                "SeriesId": "jf-s1",
                                "ParentIndexNumber": 1,
                                "IndexNumber": 1,
                                "Name": "Good News About Hell",
                                "Path": "/data/media/tv/Severance/Season 01/S01E01.mkv",
                            }
                        ]
                    },
                )
        if request.url.path == "/Library/Refresh" and request.method == "POST":
            return httpx.Response(204)
        if request.url.path == "/Items/jf-m1/Images/Primary":
            return httpx.Response(
                200,
                content=b"jpeg-bytes",
                headers={"Content-Type": "image/jpeg; charset=utf-8"},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://jellyfin.local"
    ) as client:
        jf = JellyfinClient("http://jellyfin.local", "valid-token", client=client)
        info = await jf.ping()
        assert info["ServerName"] == "HomeJellyfin"
        movies = await jf.list_movies()
        assert jf.extract_tmdb_id(movies[0]) == 27205
        assert len(await jf.list_series()) == 1
        assert len(await jf.list_episodes()) == 1
        await jf.refresh_library()
        assert ("POST", "/Library/Refresh") in calls

        img = await jf.get_primary_image("jf-m1")
        assert img == (b"jpeg-bytes", "image/jpeg")
        assert await jf.get_primary_image("jf-missing") is None

        bad_jf = JellyfinClient("http://jellyfin.local", "wrong-token", client=client)
        with pytest.raises(JellyfinAuthError):
            await bad_jf.ping()


@pytest.mark.asyncio
async def test_qbittorrent_cookie_relogin_and_operations() -> None:
    state = {"authed": False, "login_count": 0, "added": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v2/auth/login":
            state["login_count"] += 1
            state["authed"] = True
            return httpx.Response(200, text="Ok.", headers={"Set-Cookie": "SID=abc123; Path=/"})

        if not state["authed"]:
            return httpx.Response(403, text="Forbidden")

        if path == "/api/v2/app/version":
            return httpx.Response(200, text="v4.6.5")
        if path == "/api/v2/torrents/createCategory":
            return httpx.Response(409, text="Conflict")
        if path == "/api/v2/torrents/add":
            body = request.content.decode("utf-8")
            state["added"].append(body)
            return httpx.Response(200, text="Ok.")
        if path == "/api/v2/torrents/info":
            return httpx.Response(
                200,
                json=[
                    {
                        "hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "name": "Dune.Part.Two.2024.1080p",
                        "state": "uploading",
                        "progress": 1.0,
                        "amount_left": 0,
                        "content_path": "/data/downloads/Dune",
                        "save_path": "/data/downloads",
                    }
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://qbit.local"
    ) as client:
        qbit = QBittorrentClient(
            "http://qbit.local", username="admin", password="pw", client=client
        )
        ver = await qbit.ping()
        assert ver["version"] == "v4.6.5"
        assert state["login_count"] == 1

        # Simulate expired session cookie on server; client must auto re-login on 403
        state["authed"] = False
        await qbit.ensure_category("mediahub-movies")
        assert state["login_count"] == 2

        await qbit.add_torrent(
            "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            category="mediahub-movies",
            tags=["mediahub"],
        )
        assert len(state["added"]) == 1

        torrents = await qbit.list_torrents(category="mediahub-movies")
        assert len(torrents) == 1
        assert torrents[0]["state"] == "uploading"


@pytest.mark.asyncio
async def test_qbittorrent_v52_204_login_and_401_relogin() -> None:
    state = {"authed": False, "login_count": 0, "fail_login": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v2/auth/login":
            if state["fail_login"]:
                return httpx.Response(200, text="Fails.")
            state["login_count"] += 1
            state["authed"] = True
            return httpx.Response(204, headers={"Set-Cookie": "QBT_SID_8085=xyz; Path=/"})

        if not state["authed"]:
            return httpx.Response(401, text="Unauthorized")

        if path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.2.0")
        if path == "/api/v2/torrents/info":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://qbit.local"
    ) as client:
        qbit = QBittorrentClient(
            "http://qbit.local", username="admin", password="pw", client=client
        )
        ver = await qbit.ping()
        assert ver["version"] == "v5.2.0"
        assert state["login_count"] == 1

        # Simulate expired session returning 401 -> must re-login via 204 and retry
        state["authed"] = False
        torrents = await qbit.list_torrents(category="mediahub-movies")
        assert torrents == []
        assert state["login_count"] == 2

        # "Fails." on 200 must still raise QBittorrentAuthError
        state["fail_login"] = True
        with pytest.raises(QBittorrentAuthError):
            await qbit.login()


def test_qbittorrent_state_mapping_and_magnet_hash() -> None:
    assert normalize_qbit_state("uploading", 1.0, 0) == ("completed", True)
    assert normalize_qbit_state("pausedUP", 1.0, 0) == ("completed", False)
    assert normalize_qbit_state("stoppedUP", 1.0, 0) == ("completed", False)
    assert normalize_qbit_state("downloading", 0.45, 5000) == ("downloading", False)
    assert normalize_qbit_state("stalledDL", 0.2, 8000) == ("stalled", False)
    assert normalize_qbit_state("error", 0.1, 9000) == ("failed", False)
    # Guard incomplete UP state
    assert normalize_qbit_state("uploading", 0.8, 1024) == ("downloading", False)

    hex_hash = extract_magnet_hash(
        "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=Movie"
    )
    assert hex_hash == "0123456789abcdef0123456789abcdef01234567"

    # Base32 infohash (32 chars -> 40 hex chars)
    b32_hash = extract_magnet_hash(
        "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=X"
    )
    assert b32_hash == "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.asyncio
async def test_extract_torrent_infohash_and_multipart_upload() -> None:
    import hashlib

    info_dict = b"d4:name9:test.file12:piece lengthi16384e6:pieces20:12345678901234567890e"
    torrent_payload = b"d8:announce19:http://tracker/test4:info" + info_dict + b"e"
    expected_hash = hashlib.sha1(info_dict).hexdigest().lower()

    assert extract_torrent_infohash(torrent_payload) == expected_hash
    assert extract_torrent_infohash(b"not-bencode") is None

    captured: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/torrents/add":
            captured["body"] = request.content
            return httpx.Response(200, text="Ok.")
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://qbit.local"
    ) as client:
        qbit = QBittorrentClient("http://qbit.local", client=client)
        await qbit.add_torrent(
            category="mediahub-movies",
            tags=["mediahub"],
            torrent_bytes=torrent_payload,
            filename="scarface.torrent",
        )
        assert b"scarface.torrent" in captured["body"]
        assert torrent_payload in captured["body"]
