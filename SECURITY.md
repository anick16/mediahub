# Security Policy

## Supported versions

Security fixes are made against the latest release. Older versions are not patched, so please
update before reporting.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

Use GitHub's private reporting instead: open the repository's **Security** tab, choose
**Report a vulnerability**, and describe the problem. Helpful details:

- the MediaHub version (shown at `/health`) and how it is deployed
- what an attacker could do, and the steps to reproduce it
- any logs, with API keys, passwords and personal paths removed

MediaHub is maintained by one person in their spare time. Reports are handled on a best-effort
basis: expect an acknowledgement within about a week, and a fix or a decision as soon as it can
be made. A report made in good faith will be treated with respect, and the reporter will be
credited in the release notes if they wish.

## What MediaHub protects, and what it doesn't

MediaHub holds the credentials for your Jellyfin server, qBittorrent client, indexer and TMDB
account, and it can write and delete files in your media folders. Please read these notes before
exposing it beyond your home network.

- **Login is off by default.** Set `AUTH_USERNAME` and `AUTH_PASSWORD` to turn it on. Without
  them, anyone who can reach the port can use every feature, including changing settings and
  deleting library files.
- **There is one account.** Everyone who signs in has full control. There are no per-user
  accounts or roles yet.
- **Saved keys are not encrypted.** API keys and passwords entered on the Settings page are
  stored as plain text in the database (`/config/mediahub.db` by default). Protect that
  folder like you would protect the keys themselves. The settings API never returns them in
  full.
- **Use HTTPS if it is reachable from outside your home.** Put MediaHub behind a reverse proxy
  that provides TLS and set `TRUSTED_PROXIES` so the login rate limit sees real client
  addresses. Do not publish the port directly to the internet.
- **The container runs as a non-root user** and only needs read/write access to `/config` and
  your media folders.

## Hardening checklist

1. Enable built-in login with a long, unique password.
2. Keep MediaHub on your LAN or behind a VPN such as Tailscale. If you must publish it, use a
   reverse proxy with HTTPS and `TRUSTED_PROXIES` set.
3. Give the Jellyfin API key and the qBittorrent account only the access they need.
4. Keep the image up to date, and pin a version tag (for example `0.2`) instead of `latest` if
   you want to choose when to upgrade.
