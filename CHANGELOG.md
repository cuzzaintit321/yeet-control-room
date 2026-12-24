# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- `GET` / `HEAD /health` and `/healthz` readiness endpoints (with `503` degraded reporting when DB probes or metrics collection fail).
- `HEAD` method support across all read routes and static assets.
- `ControlRoomHTTPServer` bounded request concurrency (`BoundedSemaphore(32)`) returning `503` + `Retry-After` when saturated.
- Sliding-window per-client `RateLimiter` for read and write endpoints returning `429` + `Retry-After`.
- Environment variable configuration defaults (`YEET_MODE`, `YEET_PORT`, `YEET_DATA_DIR`, `YEET_SAMPLE_INTERVAL`) and `.env.example`.
- `SIGTERM` and `SIGINT` graceful shutdown coordination for HTTP server and background telemetry worker.
- Security response headers: `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, `Cross-Origin-Resource-Policy: same-origin`, `Cross-Origin-Opener-Policy: same-origin`, and strict `Content-Security-Policy`.
- SVG favicon (`web/favicon.svg`), skip navigation link, `aria-live` status regions, `noindex, nofollow` metadata, and `prefers-reduced-motion` support.
- `pyproject.toml`, `SECURITY.md`, `CONTRIBUTING.md`, `docs/ARCHITECTURE.md`, and expanded security/lifecycle/concurrency tests in `tests/test_mission.py`.
- CI workflow upgrades running `ruff check .`, `bandit -r core.py server.py`, `compileall`, `-W error::ResourceWarning` tests, `node --check`, and `bash -n`.

### Changed
- `History` in `core.py` now enables SQLite WAL mode, `busy_timeout`, `foreign_keys`, and explicitly closes every connection via a context manager to eliminate `ResourceWarning` leaks.
- `POST /api/scenario` rejects `Transfer-Encoding`, duplicate `Content-Length`, `NaN`/`Infinity` JSON constants, unknown payload fields, and invalid `Sec-Fetch-Site` headers.
- Error responses (`send_error` and unhandled exceptions) return masked JSON with security headers and `Server: yeet-control-room` without leaking Python version or stack traces.
- Formatted `web/index.html` and `web/style.css` for maintainability and added fetch timeout guards in `web/app.js`.

## [1.0.0] - 2026-12-14

### Added
- Initial release of YEET Control Room with demo scenario simulation, read-only Linux `/proc` collector, bounded SQLite history, flight recorder replay UI, incident rules, and Markdown report export.
- Recovery from collector failures and restricted local data directory/file permissions (`0700` / `0600`).
