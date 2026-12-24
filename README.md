# YEET Control Room ↗

[![Mission checks](https://github.com/cuzzaintit321/yeet-control-room/actions/workflows/checks.yml/badge.svg)](https://github.com/cuzzaintit321/yeet-control-room/actions/workflows/checks.yml)

![yeet-control-room project banner](docs/project-banner.webp)

**Your Linux infrastructure, reimagined as a mission control deck.**

A local-first observability and incident simulation app: live telemetry cards, a service dependency constellation, a flight recorder, historical replay, failure simulations, and downloadable Markdown incident reports — built with Python **3.11+** standard library modules only.

## Launch in 10 seconds

Requires Python **3.11+**. No pip, npm, API key, cloud account, Docker socket, or administrator access is needed.

```bash
python3 server.py
```

Open **http://127.0.0.1:8787**. The default mode is a fictional demo universe. Telemetry is generated every two seconds on a background worker thread, not on browser requests.

1. Click **Database outage**. The database goes down and its fictional dependents degrade.
2. Click **Restore nominal** to recover the simulated services.
3. Drag the flight recorder slider to revisit a retained frame. Replay stays anchored to that frame as new samples arrive.
4. Click **Export report** to download the selected frame's metrics, observations, and preceding recorded scenario events.
5. Try **CPU saturation** or **Disk pressure**. Only one scenario is active at a time.

The UI includes a responsive dark flight deck, skip navigation link, ARIA live status regions, CPU history bars, UTC timestamps, status colors, textual health indicators, and keyboard-accessible controls. The two-column service cards show arrows to named dependencies; they represent a fixed demo topology, not automated host discovery.

## Real Linux telemetry

```bash
python3 server.py --mode host
```

Host mode reads CPU counters (`/proc/stat`), available memory (`/proc/meminfo`), aggregate received network bytes excluding loopback (`/proc/net/dev`), and disk usage (`shutil.disk_usage('/')`). It invokes **no shell commands**, sends no network probes, and cannot restart or stop services. CPU and network rates display unavailable until two samples exist; inaccessible counters remain unavailable rather than showing fabricated data.

**Host mode has no container or systemd service discovery.** The topology is empty and chaos controls are rejected on the server. In a container, host metrics describe the container's visible environment, so run directly on Linux for host-level measurements. CPU percentages reflect `/proc/stat` counters rather than cgroup quotas, and network receive rates sum non-loopback interfaces (which can double-count virtual bridges).

Demo and host histories use separate SQLite files (`demo.sqlite3` and `host.sqlite3`) so simulated readings never mix with real measurements.

## Configuration

CLI arguments override environment variables when both are specified:

| Option | Env Variable | Default | Description |
| --- | --- | --- | --- |
| `--mode` | `YEET_MODE` | `demo` | `demo` (simulated scenarios) or `host` (read-only Linux telemetry) |
| `--port` | `YEET_PORT` | `8787` | IPv4 loopback listen port (`0` selects an ephemeral port) |
| `--data` | `YEET_DATA_DIR` | `data` | Directory for SQLite WAL database files (`0700` permissions) |
| — | `YEET_SAMPLE_INTERVAL` | `2.0` | Background sampling interval in seconds (`0.2` to `60.0`) |

See [.env.example](.env.example) for an environment template.

## HTTP API & Health Probe

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`, `HEAD` | `/` | Web dashboard (`index.html`), plus `/app.js`, `/style.css`, `/favicon.svg` |
| `GET`, `HEAD` | `/health`, `/healthz` | Readiness probe returning `200 {"status": "ok"}` or `503` if degraded/closed |
| `GET`, `HEAD` | `/api/state` | Snapshot of retained frames, recent events, findings, scenarios, and session token |
| `GET`, `HEAD` | `/api/report?frame=<id>` | Downloadable Markdown incident report up to the selected frame |
| `POST` | `/api/scenario` | Switch demo scenario (`nominal`, `database`, `cpu`, `disk`); requires local `Origin`, `Sec-Fetch-Site: same-origin` (if sent), and `X-Mission-Token` |

## Local data, security, and access

- **Loopback only**: Binds strictly to `127.0.0.1` with bounded request concurrency (`32` workers), 5-second socket timeouts, and per-client sliding-window rate limiting (`429 Too Many Requests` with `Retry-After`).
- **Storage & retention**: Default storage is `data/demo.sqlite3` or `data/host.sqlite3` in SQLite WAL mode with `0700` directory and `0600` file permissions. Retains the latest **720 frames** (~24 minutes at 2s sampling) and **1000 events** (newest 100 returned by `/api/state`).
- **Browser & transport headers**: Enforces `Content-Security-Policy` without `unsafe-inline` or `unsafe-eval`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, `Cross-Origin-Resource-Policy: same-origin`, `Cross-Origin-Opener-Policy: same-origin`, and `Cache-Control: no-store`.
- **Request validation**: Rejects `Transfer-Encoding`, duplicate `Host`/`Content-Length`/`Origin` headers, `NaN`/`Infinity` JSON constants, bodies over 1 KiB, and paths with traversal tokens.
- **Remote Linux inspection**: Forward via SSH instead of exposing the server publicly:
  ```bash
  ssh -L 8787:127.0.0.1:8787 user@server
  ```
- **Graceful shutdown**: Handles `SIGINT` and `SIGTERM` cleanly, closing the HTTP server, worker loop, and SQLite connections.

See [SECURITY.md](SECURITY.md) for the full threat model and security policy.

## Backup and recovery

Because history runs in SQLite WAL mode, back up the database safely while the server is running using SQLite's online backup command (avoid copying raw `.sqlite3` files without their `-wal`/`-shm` sidecars):

```bash
sqlite3 data/host.sqlite3 ".backup data/host-backup.sqlite3"
```

To restore from a backup while the server is stopped:

```bash
rm -f data/host.sqlite3 data/host.sqlite3-wal data/host.sqlite3-shm
cp data/host-backup.sqlite3 data/host.sqlite3
chmod 600 data/host.sqlite3
```

## Incident detective

The detective uses deterministic threshold and dependency rules: a down demo database explains downstream dependency degradation, and CPU/memory/disk readings at or above 90% trigger investigation guidance. It does not read raw logs, discover host changes, invoke an LLM, or establish root cause.

## Project structure

| File | Responsibility |
| --- | --- |
| `core.py` | Demo generator, read-only Linux `/proc` collector, SQLite WAL history, incident rules, Markdown reports |
| `server.py` | Bounded loopback HTTP server, rate limiter, CSRF/framing guards, `/health` probe, signal handling |
| `web/` | Accessible dark flight deck UI (`index.html`, `app.js`, `style.css`, `favicon.svg`) |
| `tests/test_mission.py` | Unit, HTTP API, security header/CSP, smuggling, rate-limit, concurrency, and `SIGTERM` tests |
| `docs/ARCHITECTURE.md` | System architecture diagram, endpoint contract, storage and concurrency details |
| `.github/workflows/checks.yml` | CI pipeline running `ruff`, `bandit`, `compileall`, `unittest`, `node --check`, and `bash -n` |

## Verify

```bash
ruff check .
bandit -r core.py server.py
python3 -m compileall -q .
python3 -W error::ResourceWarning -m unittest discover -s tests -v
node --check web/app.js
bash -n publish.sh
```

## Documentation

- [Architecture Overview](docs/ARCHITECTURE.md)
- [Security Policy](SECURITY.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Changelog](CHANGELOG.md)

## Publish to GitHub

With GitHub CLI authenticated as `cuzzaintit321`, run `bash publish.sh` in a fresh uninitialized export folder to create and push the public repository with an explicit source allowlist (excluding `data/` and `.sqlite3` files).

## Commercial Licensing

Original proprietary material is reserved to Jason Paul Edwards. Commercial use, redistribution, resale and white-label licensing require prior written authorization and agreed licensing fees, except where existing licenses, applicable law or GitHub terms permit otherwise. Third-party materials retain their respective licenses.

For pricing and licensing inquiries, visit [jasonpauledwards.com](https://jasonpauledwards.com/). See [LICENSE](LICENSE) for applicable terms.
