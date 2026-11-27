"""FastAPI API & Web UI integration tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from mediahub.config import Settings
from mediahub.integrations.qbittorrent import extract_magnet_hash
from mediahub.main import create_app
from mediahub.providers.indexers import MockIndexer
from mediahub.providers.metadata import MockMetadataProvider


class _StubJellyfin:
    is_configured = True

    async def ping(self) -> dict[str, Any]:
        return {"ServerName": "StubJF", "Version": "10.9"}

    async def list_movies(self) -> list[dict[str, Any]]:
        return []

    async def list_series(self) -> list[dict[str, Any]]:
        return []

    async def list_episodes(self, series_id: str | None = None) -> list[dict[str, Any]]:
        return []

    async def refresh_library(self, item_id: str | None = None) -> None:
        return None

    async def get_primary_image(
        self, item_id: str, *, max_width: int = 342
    ) -> tuple[bytes, str] | None:
        if item_id == "jf-1":
            return (b"\xff\xd8\xffstub", "image/jpeg")
        return None


class _StubQBittorrent:
    is_configured = True

    def __init__(self) -> None:
        self.torrents: dict[str, dict[str, Any]] = {}

    async def ping(self) -> dict[str, Any]:
        return {"version": "v4.6"}

    async def ensure_category(self, category: str, save_path: str | None = None) -> None:
        return None

    async def add_torrent(
        self,
        url_or_magnet: str,
        category: str,
        tags: list[str] | None = None,
        save_path: str | None = None,
    ) -> None:
        thash = extract_magnet_hash(url_or_magnet) or "abcd" * 10
        self.torrents[thash] = {
            "hash": thash,
            "name": url_or_magnet,
            "category": category,
            "state": "downloading",
            "progress": 0.1,
            "amount_left": 1000,
            "content_path": "",
            "save_path": "",
        }

    async def list_torrents(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        hashes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return [
            t
            for t in self.torrents.values()
            if (not category or t["category"] == category)
            and (not hashes or t["hash"].lower() in {h.lower() for h in hashes})
        ]

    async def delete_torrent(self, torrent_hash: str, delete_files: bool = False) -> None:
        self.torrents.pop(torrent_hash.lower(), None)


def test_api_end_to_end_endpoints(media_dirs: dict[str, Path], test_settings: Settings) -> None:
    jf = _StubJellyfin()
    qbit = _StubQBittorrent()
    app = create_app(
        test_settings,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
        qbit_client=qbit,  # type: ignore[arg-type]
    )

    with TestClient(app) as client:
        # Dashboard & Health & Static Assets
        home = client.get("/")
        assert home.status_code == 200
        assert "MediaHub" in home.text
        assert 'data-tab="requests"' in home.text
        assert 'id="ready-section"' in home.text
        assert 'id="modal-root-folder"' in home.text
        assert 'id="delete-modal"' in home.text
        assert 'id="auth-screen"' in home.text
        assert "/static/app.js?v=12" in home.text
        assert client.get("/static/styles.css").status_code == 200
        assert client.get("/static/app.js").status_code == 200

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["database"] == "ok"
        assert "jellyfin_url" in health.json()["integrations"]

        jf_img = client.get("/api/v1/jellyfin/image/jf-1")
        assert jf_img.status_code == 200
        assert jf_img.headers["content-type"].startswith("image/jpeg")
        assert "max-age=86400" in jf_img.headers["cache-control"]
        assert jf_img.content == b"\xff\xd8\xffstub"
        assert client.get("/api/v1/jellyfin/image/missing-id").status_code == 404
        assert client.get("/api/v1/jellyfin/image/bad!id").status_code == 400

        # Settings masking, quality/size limits persistence & non-overwrite of masked secrets
        initial_settings = client.get("/api/v1/settings").json()
        assert initial_settings["max_movie_size_gb"] == 8.0
        assert initial_settings["max_episode_size_gb"] == 2.0
        assert initial_settings["max_season_pack_size_gb"] == 20.0
        assert initial_settings["reject_remux"] is True
        assert initial_settings["prefer_x265"] is False

        r_set = client.put(
            "/api/v1/settings",
            json={
                "jellyfin_url": "http://jellyfin:8096",
                "jellyfin_api_key": "super-secret-jf-key",
                "auto_approve_requests": False,
                "max_movie_size_gb": 6.5,
                "max_episode_size_gb": 1.5,
                "max_season_pack_size_gb": 15.0,
                "reject_remux": False,
                "prefer_x265": True,
            },
        )
        assert r_set.status_code == 200
        body = r_set.json()
        assert body["jellyfin_api_key"] == "********"
        assert body["jellyfin_api_key_configured"] is True
        assert body["max_movie_size_gb"] == 6.5
        assert body["max_episode_size_gb"] == 1.5
        assert body["max_season_pack_size_gb"] == 15.0
        assert body["reject_remux"] is False
        assert body["prefer_x265"] is True

        persisted_settings = client.get("/api/v1/settings").json()
        assert persisted_settings["max_movie_size_gb"] == 6.5
        assert persisted_settings["prefer_x265"] is True

        # Health endpoint exposes jellyfin_url when public URL is unset, then prefers jellyfin_public_url
        assert client.get("/health").json()["integrations"]["jellyfin_url"] == "http://jellyfin:8096"
        pub_res = client.put(
            "/api/v1/settings",
            json={"jellyfin_public_url": "https://jellyfin.home.lab/"},
        )
        assert pub_res.status_code == 200
        assert pub_res.json()["jellyfin_url"] == "http://jellyfin:8096"
        assert pub_res.json()["jellyfin_public_url"] == "https://jellyfin.home.lab/"
        assert client.get("/health").json()["integrations"]["jellyfin_url"] == "https://jellyfin.home.lab"
        client.put("/api/v1/settings", json={"jellyfin_public_url": ""})

        # Root folders API & extra named folders persistence
        kids_dir = media_dirs["root"] / "media" / "kids_movies"
        kids_dir.mkdir(parents=True, exist_ok=True)
        client.put("/api/v1/settings", json={"extra_movie_roots": f"Kids Movies={kids_dir}"})
        rf_res = client.get("/api/v1/root-folders")
        assert rf_res.status_code == 200
        movie_roots = rf_res.json()["movie"]
        assert any(r["name"] == "Kids Movies" and r["path"] == str(kids_dir) for r in movie_roots)

        bad_rf_req = client.post(
            "/api/v1/requests",
            json={
                "media_type": "movie",
                "tmdb_id": 27205,
                "root_folder": "/nonexistent/outside",
            },
        )
        assert bad_rf_req.status_code == 422

        # Re-saving with masked value keeps real secret intact
        r_set2 = client.put(
            "/api/v1/settings",
            json={
                "jellyfin_api_key": "********",
                "default_quality_profile": "2160p",
            },
        )
        assert r_set2.status_code == 200
        assert r_set2.json()["default_quality_profile"] == "2160p"
        assert (
            app.state.container.config_manager.get_effective().jellyfin_api_key
            == "super-secret-jf-key"
        )

        # Live naming preview
        preview = client.post(
            "/api/v1/settings/preview-naming",
            json={},
        )
        assert preview.status_code == 200
        assert "Dune - Part Two (2024)" in preview.json()["movie_example"]
        assert "Severance/Season 01/Severance - S01E02.mkv" == preview.json()["tv_example"]

        # Discovery feeds, pagination & Request lifecycle
        disc = client.get("/api/v1/discover/search", params={"q": "Inception"})
        assert disc.status_code == 200
        assert disc.json()[0]["tmdb_id"] == 27205

        trending_p2 = client.get("/api/v1/discover/trending", params={"page": 2})
        assert trending_p2.status_code == 200
        assert trending_p2.json() == []

        top_rated = client.get("/api/v1/discover/top-rated", params={"media_type": "tv"})
        assert top_rated.status_code == 200
        assert len(top_rated.json()) >= 1
        assert top_rated.json()[0]["media_type"] == "tv"

        upcoming = client.get("/api/v1/discover/upcoming")
        assert upcoming.status_code == 200
        assert len(upcoming.json()) >= 1
        assert upcoming.json()[0]["media_type"] == "movie"

        movie_detail = client.get("/api/v1/discover/movie/693134")
        assert movie_detail.status_code == 200
        md = movie_detail.json()
        assert md["imdb_id"] == "tt15239678"
        assert md["runtime_minutes"] == 166
        assert md["director_or_creator"] == "Denis Villeneuve"
        assert "Zendaya" in md["cast"]
        assert "Science Fiction" in md["genres"]
        assert md["overview"]

        create_req = client.post(
            "/api/v1/requests",
            json={"media_type": "movie", "tmdb_id": 27205, "quality_profile": "1080p"},
        )
        assert create_req.status_code == 201
        req_id = create_req.json()["id"]
        assert create_req.json()["status"] == "pending"

        # Approve request -> grabs torrent
        approve = client.post(f"/api/v1/requests/{req_id}/approve", json={"approved_by": "admin"})
        assert approve.status_code == 200
        assert approve.json()["status"] == "downloading"

        # Downloads list reflects queued torrent
        dls = client.get("/api/v1/downloads")
        assert dls.status_code == 200
        assert len(dls.json()) == 1
        thash = dls.json()[0]["torrent_hash"]

        # Library list & detail patch
        lib = client.get("/api/v1/library", params={"media_type": "movie"})
        assert lib.status_code == 200
        assert len(lib.json()) == 1
        media_id = lib.json()[0]["id"]

        patch_res = client.patch(
            f"/api/v1/library/{media_id}",
            json={"monitored": False, "quality_profile": "2160p"},
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["monitored"] is False
        assert patch_res.json()["quality_profile"] == "2160p"

        # Complete torrent & trigger poll-downloads operation
        dl_file = media_dirs["downloads"] / "Inception.2010.1080p.mkv"
        dl_file.write_bytes(b"inception-movie-bytes")
        dl_sub = media_dirs["downloads"] / "Inception.2010.1080p.en.srt"
        dl_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nDream\n", encoding="utf-8")
        qbit.torrents[thash].update(
            {
                "state": "uploading",
                "progress": 1.0,
                "amount_left": 0,
                "content_path": str(dl_file),
                "save_path": str(media_dirs["downloads"]),
            }
        )

        poll = client.post("/api/v1/operations/poll-downloads")
        assert poll.status_code == 200
        assert poll.json()["details"]["imported"] == 1
        imported_subs = list(media_dirs["movies"].rglob("*.en.srt"))
        assert len(imported_subs) == 1
        assert "Inception (2010)" in imported_subs[0].name

        available_lib = client.get("/api/v1/library", params={"status": "available"})
        assert available_lib.status_code == 200
        assert any(
            item["title"] == "Inception" and item["status"] == "available"
            for item in available_lib.json()
        )

        imports = client.get("/api/v1/imports")
        assert imports.status_code == 200
        assert len(imports.json()) == 1
        assert imports.json()[0]["import_mode"] == "hardlink"

        dl_id = client.get("/api/v1/downloads").json()[0]["id"]
        del_dl = client.delete(f"/api/v1/downloads/{dl_id}")
        assert del_dl.status_code == 200
        assert del_dl.json()["deleted"] is True
        assert client.delete("/api/v1/downloads/999999").status_code == 404

        # Sync operation endpoint & connection test endpoints
        sync_jf = client.post("/api/v1/operations/sync-jellyfin")
        assert sync_jf.status_code == 200
        assert client.post("/api/v1/settings/test-jellyfin").json()["ok"] is True
        assert client.post("/api/v1/settings/test-qbittorrent").json()["ok"] is True
        assert client.post("/api/v1/settings/test-indexer").json()["ok"] is True

        # Reject/delete request path
        req2 = client.post(
            "/api/v1/requests",
            json={"media_type": "tv", "tmdb_id": 83867, "seasons": [1]},
        )
        assert req2.status_code == 201
        req2_id = req2.json()["id"]
        rej = client.post(f"/api/v1/requests/{req2_id}/reject", json={"notes": "later"})
        assert rej.status_code == 200
        assert rej.json()["status"] == "rejected"
        assert client.delete(f"/api/v1/requests/{req2_id}").json()["deleted"] is True

        # Safe delete removes imported Inception video + sidecar subtitle from disk
        inc_lib_item = client.get("/api/v1/library", params={"media_type": "movie"}).json()[0]
        assert Path(inc_lib_item["file_path"]).exists()
        del_media = client.delete(
            f"/api/v1/library/{inc_lib_item['id']}",
            params={"delete_files": "true"},
        )
        assert del_media.status_code == 200
        del_body = del_media.json()
        assert del_body["deleted"] is True
        assert any(p.endswith(".mkv") for p in del_body["deleted_files"])
        assert any(p.endswith(".en.srt") for p in del_body["deleted_files"])
        assert not Path(inc_lib_item["file_path"]).exists()
