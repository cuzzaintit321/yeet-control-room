#!/usr/bin/env python3
"""Loopback-only local server. Python 3.11+, no third-party packages."""
import argparse
from collections import OrderedDict, deque
import contextlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

from core import SCENARIOS, History, LinuxCollector, demo_frame, investigate, report

logger = logging.getLogger('yeet_control_room.server')

WEB = Path(__file__).parent / 'web'
WEB_ROOT = WEB.resolve()

MAX_CONCURRENT_REQUESTS = 32
MAX_BODY_BYTES = 1024
MAX_PATH_LEN = 2048
SOCKET_TIMEOUT_SECONDS = 5.0
DEFAULT_READ_RATE_LIMIT = (180, 10.0)
DEFAULT_WRITE_RATE_LIMIT = (30, 10.0)
MAX_RATE_LIMIT_CLIENTS = 256
DEFAULT_SAMPLE_INTERVAL = 2.0

STATIC_FILES: dict[str, tuple[str, str]] = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/favicon.svg': ('favicon.svg', 'image/svg+xml; charset=utf-8'),
}

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ('Cache-Control', 'no-store'),
    ('X-Content-Type-Options', 'nosniff'),
    ('X-Frame-Options', 'DENY'),
    ('Referrer-Policy', 'no-referrer'),
    (
        'Permissions-Policy',
        'accelerometer=(), autoplay=(), camera=(), display-capture=(), '
        'geolocation=(), gyroscope=(), magnetometer=(), microphone=(), '
        'midi=(), payment=(), usb=()',
    ),
    ('Cross-Origin-Resource-Policy', 'same-origin'),
    ('Cross-Origin-Opener-Policy', 'same-origin'),
    (
        'Content-Security-Policy',
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'",
    ),
)

_SAFE_ERROR_MESSAGES: dict[int, str] = {
    400: 'Bad request',
    403: 'Forbidden',
    404: 'Not found',
    414: 'URI too long',
    415: 'Unsupported media type',
    429: 'Rate limit exceeded; retry shortly',
    500: 'Internal server error',
    501: 'Unsupported method',
    503: 'Service unavailable',
}


def _reject_json_constant(value: str) -> None:
    raise ValueError(f'Invalid JSON constant: {value}')


class RateLimiter:
    """Thread-safe bounded sliding-window rate limiter keyed by client and bucket."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        max_clients: int = MAX_RATE_LIMIT_CLIENTS,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self.max_clients:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                retry_after = max(1, math.ceil(self.window_seconds - (now - bucket[0])))
                return False, retry_after

            bucket.append(now)
            return True, 0


class Mission:
    """Coordinates periodic telemetry collection, state snapshots, and demo scenarios."""

    def __init__(
        self,
        database: str | Path,
        mode: str = 'demo',
        sample_interval: float = DEFAULT_SAMPLE_INTERVAL,
    ) -> None:
        self.history = History(database)
        self.mode = mode
        self.scenario = 'nominal'
        self.tick = 0
        self.sample_interval = sample_interval
        self.lock = threading.Lock()
        self.collector = LinuxCollector()
        self.token = secrets.token_urlsafe(32)
        self.closed = threading.Event()
        self.collection_failed = False
        self.history.event('startup', f'Session started in {mode} mode')
        self.sample()

    def sample(self) -> dict:
        with self.lock:
            frame = (
                demo_frame(self.tick, self.scenario)
                if self.mode == 'demo'
                else self.collector.sample()
            )
            self.tick += 1
            return self.history.save(frame)

    def snapshot(self) -> tuple[list[dict], list[dict]]:
        with self.lock:
            return self.history.frames(), self.history.events()

    def run(self) -> None:
        while not self.closed.wait(self.sample_interval):
            try:
                self.sample()
                self.collection_failed = False
            except Exception:
                self.collection_failed = True
                logger.exception('Metrics collection failed; retrying')

    def change(self, scenario: str) -> dict:
        if self.mode != 'demo':
            raise ValueError('Chaos is available only in demo mode')
        if scenario not in SCENARIOS:
            raise ValueError('Unknown scenario')
        with self.lock:
            self.scenario = scenario
            frame = self.history.save(demo_frame(self.tick, scenario))
            self.tick += 1
            self.history.event(
                'recovery' if scenario == 'nominal' else 'simulation',
                SCENARIOS[scenario],
                frame['id'],
            )
        return frame

    def close(self) -> None:
        self.closed.set()
        self.history.close()


class ControlRoomHTTPServer(ThreadingHTTPServer):
    """Bounded-concurrency ThreadingHTTPServer with daemon worker threads."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 32

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        max_concurrent_requests: int = MAX_CONCURRENT_REQUESTS,
    ) -> None:
        self._semaphore = threading.BoundedSemaphore(max_concurrent_requests)
        super().__init__(server_address, request_handler_class)

    def process_request(self, request, client_address) -> None:
        if not self._semaphore.acquire(timeout=0.05):
            self._reject_busy(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._semaphore.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._semaphore.release()

    def _reject_busy(self, request) -> None:
        body = json.dumps({'error': 'Server busy; retry shortly'}, allow_nan=False).encode('utf-8')
        headers = [
            'HTTP/1.0 503 Service Unavailable',
            'Server: yeet-control-room',
            'Content-Type: application/json; charset=utf-8',
            f'Content-Length: {len(body)}',
            'Retry-After: 1',
            'Connection: close',
            *(f'{k}: {v}' for k, v in SECURITY_HEADERS),
            '',
            '',
        ]
        try:
            request.sendall('\r\n'.join(headers).encode('ascii') + body)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)


def make_server(
    mission: Mission,
    port: int = 8787,
    *,
    max_concurrent_requests: int = MAX_CONCURRENT_REQUESTS,
    read_rate_limit: tuple[int, float] = DEFAULT_READ_RATE_LIMIT,
    write_rate_limit: tuple[int, float] = DEFAULT_WRITE_RATE_LIMIT,
) -> ControlRoomHTTPServer:
    read_limiter = RateLimiter(*read_rate_limit)
    write_limiter = RateLimiter(*write_rate_limit)

    class Handler(BaseHTTPRequestHandler):
        def version_string(self) -> str:
            return 'yeet-control-room'

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(SOCKET_TIMEOUT_SECONDS)

        def log_message(self, format: str, *args) -> None:
            return

        def send(
            self,
            status: int,
            body: bytes | dict,
            content_type: str = 'application/json; charset=utf-8',
            download: bool = False,
            head_only: bool = False,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            if not isinstance(body, bytes):
                body = json.dumps(body, allow_nan=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            for header, value in SECURITY_HEADERS:
                self.send_header(header, value)
            if download:
                self.send_header('Content-Disposition', 'attachment; filename="yeet-incident.md"')
            if extra_headers:
                for header, value in extra_headers.items():
                    self.send_header(header, value)
            self.end_headers()
            self.close_connection = True
            if not head_only and body:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
                    self.wfile.write(body)

        def send_error(
            self,
            code: int,
            message: str | None = None,
            explain: str | None = None,
        ) -> None:
            safe_msg = _SAFE_ERROR_MESSAGES.get(int(code))
            if safe_msg is None:
                try:
                    safe_msg = HTTPStatus(code).phrase
                except ValueError:
                    safe_msg = 'Request error'
            if getattr(self, 'request_version', 'HTTP/0.9') == 'HTTP/0.9':
                self.request_version = 'HTTP/1.0'
            head_only = getattr(self, 'command', None) == 'HEAD'
            with contextlib.suppress(OSError):
                self.send(int(code), {'error': safe_msg}, head_only=head_only)

        def valid_host(self) -> bool:
            hosts = self.headers.get_all('Host') or []
            if len(hosts) != 1:
                return False
            host = hosts[0].strip().lower()
            port_num = self.server.server_port
            return host in (f'127.0.0.1:{port_num}', f'localhost:{port_num}')

        def valid_origin(self) -> bool:
            origins = self.headers.get_all('Origin') or []
            if len(origins) != 1:
                return False
            origin = origins[0].strip().lower()
            port_num = self.server.server_port
            return origin in (f'http://127.0.0.1:{port_num}', f'http://localhost:{port_num}')

        def valid_sec_fetch_site(self, allowed: tuple[str, ...]) -> bool:
            values = self.headers.get_all('Sec-Fetch-Site') or []
            if not values:
                return True
            if len(values) != 1:
                return False
            return values[0].strip().lower() in allowed

        def _client_key(self, bucket: str) -> str:
            ip = self.client_address[0] if self.client_address else 'unknown'
            return f'{bucket}:{ip}'

        def _allow_request(self, bucket: str, *, head_only: bool = False) -> bool:
            limiter = write_limiter if bucket == 'write' else read_limiter
            allowed, retry_after = limiter.allow(self._client_key(bucket))
            if not allowed:
                self.send(
                    429,
                    {'error': 'Rate limit exceeded; retry shortly'},
                    head_only=head_only,
                    extra_headers={'Retry-After': str(retry_after)},
                )
                return False
            return True

        @staticmethod
        def _has_unsafe_path_tokens(raw_path: str) -> bool:
            decoded = unquote(raw_path)
            return any(
                token in candidate
                for candidate in (raw_path, decoded)
                for token in ('..', '\\', '\x00')
            )

        @staticmethod
        def _safe_static_path(filename: str) -> Path | None:
            candidate = (WEB_ROOT / filename).resolve()
            if not candidate.is_relative_to(WEB_ROOT) or not candidate.is_file():
                return None
            return candidate

        def _parse_json_content_type(self) -> bool:
            header = self.headers.get('Content-Type')
            if not header:
                return False
            parts = [part.strip() for part in header.split(';')]
            if parts[0].lower() != 'application/json':
                return False
            for param in parts[1:]:
                if '=' not in param:
                    continue
                name, value = param.split('=', 1)
                if name.strip().lower() == 'charset':
                    charset = value.strip().strip('"').lower()
                    if charset not in ('utf-8', 'utf8'):
                        return False
            return True

        def _handle_health(self, *, head_only: bool) -> None:
            if mission.closed.is_set() or mission.collection_failed:
                self.send(
                    503,
                    {'status': 'degraded', 'mode': mission.mode},
                    head_only=head_only,
                )
                return
            try:
                healthy = mission.history.ping()
            except (OSError, sqlite3.Error):
                logger.exception('Health check database probe failed')
                healthy = False
            if not healthy:
                self.send(
                    503,
                    {'status': 'degraded', 'mode': mission.mode},
                    head_only=head_only,
                )
                return
            self.send(200, {'status': 'ok', 'mode': mission.mode}, head_only=head_only)

        def _handle_read(self, *, head_only: bool) -> None:
            try:
                if len(self.path) > MAX_PATH_LEN:
                    self.send(414, {'error': 'URI too long'}, head_only=head_only)
                    return
                if not self.valid_host():
                    self.send(403, {'error': 'Local Host header required'}, head_only=head_only)
                    return
                if not self._allow_request('read', head_only=head_only):
                    return

                url = urlsplit(self.path)
                if self._has_unsafe_path_tokens(url.path):
                    self.send(404, {'error': 'Not found'}, head_only=head_only)
                    return

                if url.path in ('/health', '/healthz'):
                    self._handle_health(head_only=head_only)
                    return

                if url.path == '/api/state':
                    if not self.valid_sec_fetch_site(('same-origin', 'none')):
                        self.send(403, {'error': 'Cross-site access denied'}, head_only=head_only)
                        return
                    if mission.collection_failed:
                        self.send(
                            503,
                            {'error': 'Metrics collection unavailable; retry shortly'},
                            head_only=head_only,
                        )
                        return
                    frames, events = mission.snapshot()
                    findings = investigate(frames[-1]) if frames else []
                    self.send(
                        200,
                        {
                            'mode': mission.mode,
                            'token': mission.token,
                            'frames': frames,
                            'events': events,
                            'findings': findings,
                            'scenarios': SCENARIOS,
                        },
                        head_only=head_only,
                    )
                    return

                if url.path == '/api/report':
                    if not self.valid_sec_fetch_site(('same-origin', 'none')):
                        self.send(403, {'error': 'Cross-site access denied'}, head_only=head_only)
                        return
                    frames, events = mission.snapshot()
                    if not frames:
                        self.send(404, {'error': 'Frame no longer retained'}, head_only=head_only)
                        return
                    try:
                        params = parse_qs(url.query, keep_blank_values=True)
                        if 'frame' in params:
                            if len(params['frame']) != 1:
                                raise ValueError('Single frame parameter required')
                            frame_id = int(params['frame'][0])
                            if frame_id <= 0:
                                raise ValueError('Frame id must be positive')
                        else:
                            frame_id = frames[-1]['id']
                        frame = next(f for f in frames if f['id'] == frame_id)
                    except (ValueError, StopIteration):
                        self.send(404, {'error': 'Frame no longer retained'}, head_only=head_only)
                        return
                    self.send(
                        200,
                        report(frame, events).encode('utf-8'),
                        'text/markdown; charset=utf-8',
                        download=True,
                        head_only=head_only,
                    )
                    return

                if url.path in STATIC_FILES:
                    filename, mime = STATIC_FILES[url.path]
                    asset = self._safe_static_path(filename)
                    if asset is None:
                        self.send(404, {'error': 'Not found'}, head_only=head_only)
                        return
                    self.send(200, asset.read_bytes(), mime, head_only=head_only)
                    return

                self.send(404, {'error': 'Not found'}, head_only=head_only)
            except Exception:
                logger.exception('Unhandled error processing %s %s', self.command, self.path)
                self.send(500, {'error': 'Internal server error'}, head_only=head_only)

        def do_GET(self) -> None:
            self._handle_read(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_read(head_only=True)

        def do_POST(self) -> None:
            try:
                if len(self.path) > MAX_PATH_LEN:
                    self.send(414, {'error': 'URI too long'})
                    return
                if not self.valid_host():
                    self.send(403, {'error': 'Local Host header required'})
                    return
                if not self._allow_request('write'):
                    return

                tokens = self.headers.get_all('X-Mission-Token') or []
                if (
                    not self.valid_origin()
                    or not self.valid_sec_fetch_site(('same-origin',))
                    or len(tokens) != 1
                    or not secrets.compare_digest(tokens[0], mission.token)
                ):
                    self.send(403, {'error': 'Session token and local Origin required'})
                    return

                url = urlsplit(self.path)
                if url.path != '/api/scenario' or url.query:
                    self.send(404, {'error': 'Not found'})
                    return

                if self.headers.get_all('Transfer-Encoding'):
                    self.send(400, {'error': 'Transfer-Encoding is not supported'})
                    return

                if not self._parse_json_content_type():
                    self.send(415, {'error': 'JSON required'})
                    return

                cl_headers = self.headers.get_all('Content-Length') or []
                if len(cl_headers) != 1:
                    self.send(400, {'error': 'Invalid Content-Length header'})
                    return

                raw_size = cl_headers[0].strip()
                if not raw_size.isdigit():
                    self.send(400, {'error': 'Invalid body size'})
                    return

                size = int(raw_size)
                if not 0 < size <= MAX_BODY_BYTES:
                    self.send(400, {'error': 'Invalid body size'})
                    return

                raw_body = self.rfile.read(size)
                if len(raw_body) != size:
                    self.send(400, {'error': 'Incomplete request body'})
                    return

                payload = json.loads(
                    raw_body.decode('utf-8'),
                    parse_constant=_reject_json_constant,
                )
                if not isinstance(payload, dict):
                    raise TypeError('Expected JSON object')
                if set(payload.keys()) != {'scenario'} or not isinstance(payload['scenario'], str):
                    raise ValueError('Invalid scenario payload')

                frame = mission.change(payload['scenario'])
                self.send(200, frame)
            except (UnicodeDecodeError, ValueError, TypeError):
                self.send(400, {'error': 'Invalid scenario or request body; demo mode required'})
            except Exception:
                logger.exception('Unhandled error processing POST %s', self.path)
                self.send(500, {'error': 'Internal server error'})

    return ControlRoomHTTPServer(
        ('127.0.0.1', port),
        Handler,
        max_concurrent_requests=max_concurrent_requests,
    )


def _env_port(default: int = 8787) -> int:
    raw = os.environ.get('YEET_PORT')
    if raw is None or not raw.strip():
        return default
    try:
        port = int(raw.strip())
    except ValueError as exc:
        raise SystemExit(f'Invalid YEET_PORT value: {raw!r}') from exc
    if not 0 <= port <= 65535:
        raise SystemExit(f'YEET_PORT out of range (0-65535): {port}')
    return port


def _env_sample_interval(default: float = DEFAULT_SAMPLE_INTERVAL) -> float:
    raw = os.environ.get('YEET_SAMPLE_INTERVAL')
    if raw is None or not raw.strip():
        return default
    try:
        interval = float(raw.strip())
    except ValueError as exc:
        raise SystemExit(f'Invalid YEET_SAMPLE_INTERVAL value: {raw!r}') from exc
    if not math.isfinite(interval) or not 0.2 <= interval <= 60.0:
        raise SystemExit('YEET_SAMPLE_INTERVAL must be between 0.2 and 60.0 seconds')
    return interval


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    default_mode = os.environ.get('YEET_MODE', 'demo').strip() or 'demo'
    if default_mode not in ('demo', 'host'):
        raise SystemExit(f'Invalid YEET_MODE value: {default_mode!r}')

    default_data = Path(os.environ.get('YEET_DATA_DIR', 'data').strip() or 'data')

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['demo', 'host'], default=default_mode)
    parser.add_argument('--port', type=int, default=_env_port())
    parser.add_argument('--data', type=Path, default=default_data)
    args = parser.parse_args()

    if not 0 <= args.port <= 65535:
        parser.error('--port must be between 0 and 65535')

    sample_interval = _env_sample_interval()

    os.umask(0o077)
    args.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    db_path = args.data / f'{args.mode}.sqlite3'

    # Separate histories prevent simulated data being confused with real measurements.
    mission = Mission(db_path, args.mode, sample_interval=sample_interval)
    if db_path.exists():
        os.chmod(db_path, 0o600)

    server = make_server(mission, args.port)
    stop_event = threading.Event()
    prev_sigint = None
    prev_sigterm = None

    def _request_shutdown(signum: int, _frame) -> None:
        logger.info('Received signal %d; shutting down gracefully', signum)
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        prev_sigint = signal.signal(signal.SIGINT, _request_shutdown)
        prev_sigterm = signal.signal(signal.SIGTERM, _request_shutdown)

    server_thread = threading.Thread(
        target=server.serve_forever,
        name='yeet-http-server',
        daemon=True,
    )
    worker = threading.Thread(
        target=mission.run,
        name='yeet-telemetry-worker',
        daemon=True,
    )
    server_thread.start()
    worker.start()

    print(f'YEET Control Room [{args.mode}] → http://127.0.0.1:{server.server_port}', flush=True)
    try:
        while not stop_event.wait(0.5):
            if not server_thread.is_alive():
                break
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        mission.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)
        worker.join(timeout=3)
        if threading.current_thread() is threading.main_thread():
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
    return 0


if __name__ == '__main__':
    sys.exit(main())
