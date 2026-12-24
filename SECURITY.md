# Security Policy

## Scope and Deployment Model

YEET Control Room is a **single-user, local-first observability lab**. It binds strictly to IPv4 loopback (`127.0.0.1`) and is not designed for public internet exposure, multi-tenant access, or untrusted local users.

For remote Linux inspection, use an SSH local port forward (`ssh -L 8787:127.0.0.1:8787 user@host`) rather than exposing the HTTP port externally.

## Implemented Controls

- **Network isolation**: Binds exclusively to `127.0.0.1` (`ControlRoomHTTPServer`).
- **Host & CSRF protection**:
  - Single-header `Host` validation allowing only `127.0.0.1:<port>` and `localhost:<port>`.
  - `POST /api/scenario` requires matching local `Origin`, per-session random `X-Mission-Token` (`secrets.token_urlsafe(32)`, compared via `secrets.compare_digest`), and `Sec-Fetch-Site: same-origin` (when sent by browsers).
  - `/api/state` and `/api/report` reject `Sec-Fetch-Site: cross-site` requests when the header is present.
- **Strict HTTP framing & input validation**:
  - Rejects `Transfer-Encoding` headers and duplicate `Content-Length` / `Host` / `Origin` headers.
  - Enforces a 1 KiB POST body limit (`MAX_BODY_BYTES = 1024`), 2048-byte URI path limit, `application/json` UTF-8 media type, strict JSON object keys (`{"scenario": ...}`), and rejects non-standard `NaN` / `Infinity` constants.
- **Browser & transport hardening**:
  - `Content-Security-Policy`: `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'` (zero `unsafe-inline` or `unsafe-eval`).
  - `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, `Cross-Origin-Resource-Policy: same-origin`, `Cross-Origin-Opener-Policy: same-origin`, and `Cache-Control: no-store`.
  - Frontend DOM rendering (`web/app.js`) uses `document.createElement` and `textContent` exclusively with zero `innerHTML` or HTML injection sinks.
- **Availability & resource bounds**:
  - Bounded request concurrency (`BoundedSemaphore(32)`), 5-second socket timeout, sliding-window rate limiting (`429` + `Retry-After`), and bounded SQLite history retention (720 frames, 1000 events).
  - Masked JSON error responses (`Server: yeet-control-room`) with no stack traces or Python version disclosure.
- **Local storage & host telemetry safety**:
  - Zero subprocess or shell invocations (`LinuxCollector` reads `/proc` and filesystem stats only).
  - Process `umask(0o077)`, `0700` data directory, and `0600` SQLite file permissions.
  - Static asset serving uses an explicit allowlist and canonical `Path.resolve().is_relative_to()` containment.

## Non-Goals

- Multi-user authentication, RBAC, or built-in TLS termination.
- Remote host administration or service lifecycle management.

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately to the repository owner via [jasonpauledwards.com](https://jasonpauledwards.com/) rather than opening a public issue with exploit details. Include reproduction steps, affected files, and impact assessment.
