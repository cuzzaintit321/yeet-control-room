# Architecture Overview

YEET Control Room is a single-process, standard-library Python **3.11+** web application designed around strict local isolation and bounded resource usage.

## High-Level System Flow

```mermaid
flowchart LR
    Browser["Local Browser (127.0.0.1)"] -->|"GET / /app.js /style.css /favicon.svg"| HTTP["ControlRoomHTTPServer (BoundedSemaphore=32)"]
    Browser -->|"GET /api/state /api/report /health"| HTTP
    Browser -->|"POST /api/scenario (Origin + X-Mission-Token + Sec-Fetch-Site)"| HTTP
    HTTP --> Guard["Host / RateLimiter / JSON Validator"]
    Guard --> Mission["Mission Coordinator (threading.Lock)"]
    Worker["Background Telemetry Thread (2s loop)"] -->|"sample()"| Mission
    Mission -->|"demo mode"| Demo["demo_frame()"]
    Mission -->|"host mode"| Proc["LinuxCollector (/proc + disk_usage)"]
    Mission --> History["History Store (SQLite WAL)"]
    History --> DB["data/<mode>.sqlite3 (max 720 frames, 1000 events)"]
```

## Module Responsibilities

| Component | Responsibility |
| --- | --- |
| `core.py` | Deterministic `demo_frame()` generator, read-only `LinuxCollector`, SQLite WAL `History` store, rule-based `investigate()`, and Markdown `report()` formatter. |
| `server.py` | Bounded-concurrency `ControlRoomHTTPServer`, per-client `RateLimiter`, request/header/CSRF validation, static file allowlist, `/health` probe, `Mission` background loop, and `SIGINT`/`SIGTERM` shutdown. |
| `web/index.html` | Semantic HTML5 flight deck layout with skip link, ARIA live regions, and `noindex, nofollow` metadata. |
| `web/app.js` | Timeout-bounded polling, flight recorder scrubbing, and DOM updates using `document.createElement` / `textContent` only. |
| `web/style.css` | Dark mission control theme, responsive breakpoints (`1000px`, `600px`), `:focus-visible` indicators, and `prefers-reduced-motion` support. |
| `web/favicon.svg` | Static vector icon served under `'self'` CSP. |

## HTTP Endpoints

| Method | Path | Auth / Guards | Purpose |
| --- | --- | --- | --- |
| `GET`, `HEAD` | `/`, `/app.js`, `/style.css`, `/favicon.svg` | `Host`, read rate limit, allowlist + path containment | Serve static frontend assets |
| `GET`, `HEAD` | `/health`, `/healthz` | `Host`, read rate limit | Readiness probe checking closed flag, collector health, and SQLite `SELECT 1` |
| `GET`, `HEAD` | `/api/state` | `Host`, `Sec-Fetch-Site` (`same-origin`/`none`), read rate limit | Return current mode, session token, retained frames, events, findings, and scenarios |
| `GET`, `HEAD` | `/api/report?frame=<id>` | `Host`, `Sec-Fetch-Site` (`same-origin`/`none`), read rate limit | Download Markdown incident report through the selected frame |
| `POST` | `/api/scenario` | `Host`, `Origin`, `Sec-Fetch-Site: same-origin`, `X-Mission-Token`, write rate limit, `application/json` (<=1 KiB) | Trigger a demo scenario (`nominal`, `database`, `cpu`, `disk`) when in `demo` mode |

## Storage & Concurrency Model

- **SQLite WAL & connection lifecycle**: `History` enables `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = NORMAL`, `PRAGMA busy_timeout = 5000`, and `PRAGMA foreign_keys = ON`. Every transaction opens and explicitly closes its connection via a `@contextmanager` so file descriptors never leak.
- **Separate mode databases**: Demo sessions write to `data/demo.sqlite3` and host sessions write to `data/host.sqlite3` with `0700` directory and `0600` file permissions.
- **Retention bounds**: `History` retains the newest **720 frames** (~24 minutes at 2-second sampling) and newest **1000 events**; `/api/state` returns up to the 100 most recent events.
- **Graceful shutdown**: `main()` handles `SIGINT` and `SIGTERM` via a `threading.Event`, closes `Mission`, shuts down `ControlRoomHTTPServer`, and joins server/worker threads before exiting.
