# Changelog

All notable changes to MediaHub are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `SECURITY.md`, issue and pull request templates, and Dependabot for pip, GitHub Actions and Docker.
- `ruff` linting in CI, and README sections on project status, security notes and how the project is built.

## [0.2.0] - 2026-11-30

First tagged release with a published Docker image
(`ghcr.io/anick16/mediahub:0.2.0`, `linux/amd64` and `linux/arm64`).

### Fixed
- File imports, including multi-GB copy fallbacks, run in a worker thread, so the UI, API and `/health` keep responding while a download is imported.
- Request processing, download polling and Jellyfin sync can no longer run at the same time as their manual counterparts, which prevents duplicate grabs and imports. Rejecting a request while its search is running is no longer overwritten.
- Downloads stuck in `importing` and requests stuck in `searching` are recovered at startup, and one failing request no longer stops the rest of a batch.
- PostgreSQL: reads no longer leave sessions `idle in transaction`, and one failed query no longer breaks every later one.
- The TMDB metadata cache is bounded: expired database rows are purged hourly and the in-memory cache is capped at 500 entries.

### Added
- Optional `TRUSTED_PROXIES` setting that makes login rate limiting ignore a spoofed `X-Forwarded-For`. When unset, behaviour is unchanged.
- A CI job that runs the whole test suite against PostgreSQL.
- A demo GIF in the README, and poster art for the built-in mock catalog.

[Unreleased]: https://github.com/anick16/mediahub/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/anick16/mediahub/releases/tag/v0.2.0
