"""Built-in optional username/password authentication and signed session tokens."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING

from fastapi import Request

if TYPE_CHECKING:
    from mediahub.config import Settings
    from mediahub.db.repository import MediaRepository

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "mediahub_session"
_RATE_LIMIT_WINDOW_SECONDS = 300.0
_MAX_FAILURES_PER_WINDOW = 10

_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxies(raw: str) -> list[_IPNetwork]:
    """Parse comma/space-separated IPs and CIDRs; invalid entries are logged and skipped."""
    networks: list[_IPNetwork] = []
    for entry in re.split(r"[\s,]+", raw or ""):
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXIES entry", extra={"entry": entry})
    return networks


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    # Treat IPv4-mapped IPv6 (::ffff:10.0.0.1) as the IPv4 address it wraps
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


class AuthManager:
    """Handles credential verification, HMAC session cookies, Basic Auth, and login rate limiting."""

    def __init__(self, settings: Settings, repository: MediaRepository) -> None:
        self._username = settings.auth_username.strip()
        self._password = settings.auth_password
        self._ttl_hours = int(settings.auth_session_ttl_hours)
        self._cookie_secure = bool(settings.auth_cookie_secure)
        self._trusted_proxies = parse_trusted_proxies(settings.trusted_proxies)
        self._lock = threading.RLock()
        self._failures: dict[str, list[float]] = {}
        self._secret_key = ""

        if self.enabled:
            explicit = settings.auth_secret_key.strip()
            if explicit:
                self._secret_key = explicit
            else:
                stored = repository.get_all_settings().get("_auth_secret_key", "").strip()
                if stored:
                    self._secret_key = stored
                else:
                    generated = secrets.token_hex(32)
                    repository.set_setting("_auth_secret_key", generated)
                    self._secret_key = generated

    @property
    def enabled(self) -> bool:
        return bool(self._username and self._password)

    @property
    def username(self) -> str:
        return self._username

    @property
    def session_max_age_seconds(self) -> int:
        return self._ttl_hours * 3600

    def password_fingerprint(self) -> str:
        digest = hashlib.sha256(
            f"{self._username}:{self._password}".encode("utf-8")
        ).hexdigest()
        return digest[:16]

    def verify_credentials(self, username: str, password: str) -> bool:
        if not self.enabled:
            return False
        user_ok = hmac.compare_digest(
            hashlib.sha256(username.encode("utf-8")).digest(),
            hashlib.sha256(self._username.encode("utf-8")).digest(),
        )
        pass_ok = hmac.compare_digest(
            hashlib.sha256(password.encode("utf-8")).digest(),
            hashlib.sha256(self._password.encode("utf-8")).digest(),
        )
        return user_ok and pass_ok

    def create_session_token(self, username: str) -> str:
        payload = {
            "sub": username,
            "exp": int(time.time()) + self.session_max_age_seconds,
            "ver": self.password_fingerprint(),
        }
        raw_payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(raw_payload).rstrip(b"=").decode("ascii")
        sig = hmac.new(
            self._secret_key.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
        return f"{payload_b64}.{sig_b64}"

    def verify_session_token(self, token: str | None) -> str | None:
        if not self.enabled or not token or "." not in token:
            return None
        payload_b64, sig_b64 = token.split(".", 1)
        if not payload_b64 or not sig_b64:
            return None

        expected_sig = hmac.new(
            self._secret_key.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).rstrip(b"=").decode("ascii")
        if not hmac.compare_digest(expected_sig_b64, sig_b64):
            return None

        try:
            padded = payload_b64 + ("=" * (-len(payload_b64) % 4))
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return None

        if not isinstance(data, dict):
            return None
        exp = int(data.get("exp") or 0)
        if exp <= int(time.time()):
            return None
        sub = str(data.get("sub") or "")
        ver = str(data.get("ver") or "")
        if not hmac.compare_digest(sub, self._username):
            return None
        if not hmac.compare_digest(ver, self.password_fingerprint()):
            return None
        return self._username

    def verify_basic_auth(self, auth_header: str | None) -> str | None:
        if not self.enabled or not auth_header:
            return None
        if not auth_header.lower().startswith("basic "):
            return None
        encoded = auth_header[6:].strip()
        if not encoded:
            return None
        try:
            decoded = base64.b64decode(encoded.encode("ascii"), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        if ":" not in decoded:
            return None
        username, password = decoded.split(":", 1)
        return self._username if self.verify_credentials(username, password) else None

    def authenticate_request(self, request: Request) -> str | None:
        if not self.enabled:
            return None
        cookie_user = self.verify_session_token(request.cookies.get(SESSION_COOKIE_NAME))
        if cookie_user is not None:
            return cookie_user
        return self.verify_basic_auth(request.headers.get("authorization"))

    def _is_trusted_proxy(self, value: str) -> bool:
        ip = _parse_ip(value)
        return ip is not None and any(ip in net for net in self._trusted_proxies)

    def extract_client_ip(self, request: Request) -> str:
        """Return the client address used for login rate limiting.

        Without TRUSTED_PROXIES (the default), the first X-Forwarded-For entry is used
        as-is. This suits a home LAN behind a single proxy, but a client can spoof the
        header to dodge the rate limit.

        With TRUSTED_PROXIES set, the header is honoured only when the direct peer is a
        trusted proxy, and is read right to left skipping trusted hops, so the first
        untrusted address (the one the outermost trusted proxy saw) is used and
        client-supplied entries further left are ignored.
        """
        peer = request.client.host if request.client else "unknown"
        hops = [
            hop.strip()
            for header in request.headers.getlist("x-forwarded-for")
            for hop in header.split(",")
            if hop.strip()
        ]

        if not self._trusted_proxies:
            return hops[0] if hops else peer

        if not self._is_trusted_proxy(peer):
            return peer
        for hop in reversed(hops):
            if not self._is_trusted_proxy(hop):
                return hop
        # Every hop was a trusted proxy (or there was no header): use the leftmost one.
        return hops[0] if hops else peer

    def check_rate_limit(self, client_ip: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
        with self._lock:
            recent = [t for t in self._failures.get(client_ip, []) if t > cutoff]
            if recent:
                self._failures[client_ip] = recent
            else:
                self._failures.pop(client_ip, None)
            if len(recent) >= _MAX_FAILURES_PER_WINDOW:
                retry_after = max(1, int(math.ceil(recent[0] + _RATE_LIMIT_WINDOW_SECONDS - now)))
                return False, retry_after
            return True, 0

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
        with self._lock:
            recent = [t for t in self._failures.get(client_ip, []) if t > cutoff]
            recent.append(now)
            self._failures[client_ip] = recent

    def clear_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)

    def should_set_secure_cookie(self, request: Request) -> bool:
        if self._cookie_secure:
            return True
        if request.url.scheme == "https":
            return True
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return forwarded_proto == "https"
