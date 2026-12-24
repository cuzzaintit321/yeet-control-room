# Contributing to YEET Control Room

Thank you for your interest in improving YEET Control Room.

## Development Principles

- **Zero runtime dependencies**: `core.py` and `server.py` use Python **3.11+** standard library modules only. Do not introduce third-party runtime packages.
- **Read-only host inspection**: Host telemetry must read `/proc` and filesystem APIs directly without invoking shell commands, Docker sockets, or external network requests.
- **Strict browser safety**: Frontend code in `web/` must remain compatible with the strict CSP (no inline scripts/styles, no `innerHTML` sinks, no external CDN assets).

## Local Setup

```bash
git clone https://github.com/cuzzaintit321/yeet-control-room.git
cd yeet-control-room
python3 server.py
```

Optional dev tools (`ruff` and `bandit`) may be installed in a local virtual environment:

```bash
python3 -m venv .venv
.venv/bin/pip install ruff bandit
```

## Verification Checklist

Run every check below before opening a pull request:

```bash
ruff check .
bandit -r core.py server.py
python3 -m compileall -q .
python3 -W error::ResourceWarning -m unittest discover -s tests -v
node --check web/app.js
bash -n publish.sh
```

## Pull Request Guidelines

1. Keep changes focused and add unit/integration tests in `tests/test_mission.py` for new behavior or security checks.
2. Update `README.md`, `docs/ARCHITECTURE.md`, and `CHANGELOG.md` when changing APIs, configuration, or architecture.
3. Never commit `.env` files, runtime `data/` directories, or `.sqlite3` databases.

## Licensing

See [LICENSE](LICENSE) for repository licensing terms. Contributions must align with the repository's copyright and licensing terms.
