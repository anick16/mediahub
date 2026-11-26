"""Tests for optional built-in username/password authentication and session security."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from mediahub.config import Settings
from mediahub.main import create_app
from mediahub.providers.indexers import MockIndexer
from mediahub.providers.metadata import MockMetadataProvider


def _make_auth_settings(
    media_dirs: dict[str, Path],
    tmp_path: Path,
    *,
    auth_username: str = "admin",
    auth_password: str = "s3cret-password",
    auth_secret_key: str = "",
) -> Settings:
    return Settings(
        enable_workers=False,
        database_url=f"sqlite:///{tmp_path / 'auth-test.db'}",
        downloads_root=str(media_dirs["downloads"]),
        movies_root=str(media_dirs["movies"]),
        tv_root=str(media_dirs["tv"]),
        metadata_provider="mock",
        indexer_provider="mock",
        jellyfin_url="http://jellyfin:8096",
        jellyfin_api_key="jf-secret",
        auth_username=auth_username,
        auth_password=auth_password,
        auth_secret_key=auth_secret_key,
    )


def test_auth_disabled_by_default(test_settings: Settings) -> None:
    app = create_app(
        test_settings,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
    )
    with TestClient(app) as client:
        status_res = client.get("/api/v1/auth/status")
        assert status_res.status_code == 200
        assert status_res.json() == {
            "auth_enabled": False,
            "authenticated": True,
            "username": None,
        }

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["integrations"]["auth_enabled"] is False
        assert client.get("/api/v1/settings").status_code == 200


def test_auth_cookie_session_basic_auth_and_password_rotation(
    media_dirs: dict[str, Path], tmp_path: Path
) -> None:
    app = create_app(
        _make_auth_settings(media_dirs, tmp_path),
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
    )

    saved_cookie = ""
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200

        st_unauth = client.get("/api/v1/auth/status")
        assert st_unauth.status_code == 200
        assert st_unauth.json() == {
            "auth_enabled": True,
            "authenticated": False,
            "username": None,
        }

        # /health remains reachable for probes, without leaking Jellyfin URL when unauthenticated
        health_unauth = client.get("/health")
        assert health_unauth.status_code == 200
        assert health_unauth.json()["integrations"]["auth_enabled"] is True
        assert health_unauth.json()["integrations"]["jellyfin_url"] == ""

        # Protected endpoints and OpenAPI docs require authentication
        for path in (
            "/api/v1/settings",
            "/api/v1/library",
            "/api/v1/discover/trending",
            "/docs",
            "/openapi.json",
        ):
            assert client.get(path).status_code == 401

        # Wrong password rejected
        bad_login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "wrong-password"},
        )
        assert bad_login.status_code == 401

        # Valid login issues HttpOnly session cookie
        good_login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "s3cret-password"},
        )
        assert good_login.status_code == 200
        assert good_login.json() == {
            "auth_enabled": True,
            "authenticated": True,
            "username": "admin",
        }
        set_cookie_hdr = good_login.headers.get("set-cookie", "")
        assert "mediahub_session=" in set_cookie_hdr
        assert "httponly" in set_cookie_hdr.lower()
        saved_cookie = client.cookies.get("mediahub_session", "")
        assert saved_cookie

        settings_res = client.get("/api/v1/settings")
        assert settings_res.status_code == 200
        assert "auth_password" not in settings_res.json()
        assert "auth_secret_key" not in settings_res.json()
        assert client.get("/docs").status_code == 200
        assert client.get("/health").json()["integrations"]["jellyfin_url"] == "http://jellyfin:8096"

        # Logout clears cookie and locks endpoints again
        logout_res = client.post("/api/v1/auth/logout")
        assert logout_res.status_code == 200
        assert logout_res.json() == {
            "auth_enabled": True,
            "authenticated": False,
            "username": None,
        }
        assert client.get("/api/v1/settings").status_code == 401

    # Fresh client without cookies supports HTTP Basic Auth for API scripts
    with TestClient(app) as api_client:
        good_basic = base64.b64encode(b"admin:s3cret-password").decode("ascii")
        bad_basic = base64.b64encode(b"admin:nope").decode("ascii")
        assert (
            api_client.get(
                "/api/v1/library", headers={"Authorization": f"Basic {good_basic}"}
            ).status_code
            == 200
        )
        assert (
            api_client.get(
                "/api/v1/library", headers={"Authorization": f"Basic {bad_basic}"}
            ).status_code
            == 401
        )

    # Rotating AUTH_PASSWORD invalidates previously issued session tokens
    rotated_app = create_app(
        _make_auth_settings(media_dirs, tmp_path, auth_password="rotated-password"),
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
    )
    with TestClient(rotated_app) as rotated_client:
        rotated_client.cookies.set("mediahub_session", saved_cookie)
        assert rotated_client.get("/api/v1/settings").status_code == 401


def test_auth_login_rate_limiting(media_dirs: dict[str, Path], tmp_path: Path) -> None:
    app = create_app(
        _make_auth_settings(media_dirs, tmp_path),
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
    )
    with TestClient(app) as client:
        for _ in range(10):
            resp = client.post(
                "/api/v1/auth/login",
                headers={"X-Forwarded-For": "203.0.113.5"},
                json={"username": "admin", "password": "wrong"},
            )
            assert resp.status_code == 401

        blocked = client.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": "203.0.113.5"},
            json={"username": "admin", "password": "s3cret-password"},
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1

        # Different client IP is unaffected
        other_ip = client.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": "203.0.113.99"},
            json={"username": "admin", "password": "s3cret-password"},
        )
        assert other_ip.status_code == 200
