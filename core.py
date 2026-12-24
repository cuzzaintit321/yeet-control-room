"""Deterministic mission simulation, SQLite history, and read-only Linux telemetry."""
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time

SERVICES = [
    {'id': 'edge', 'name': 'Nginx gateway', 'kind': 'PROXY', 'depends': ['api']},
    {'id': 'api', 'name': 'Mission API', 'kind': 'APPLICATION', 'depends': ['db']},
    {'id': 'db', 'name': 'PostgreSQL', 'kind': 'DATABASE', 'depends': []},
    {'id': 'archive', 'name': 'Archive worker', 'kind': 'BACKUP', 'depends': ['db']},
]
SCENARIOS = {
    'nominal': 'All systems nominal',
    'database': 'Database unavailable',
    'cpu': 'CPU saturation',
    'disk': 'Disk pressure',
}
MAX_FRAMES = 720
MAX_EVENTS = 1000
RECENT_EVENTS_LIMIT = 100
SQLITE_TIMEOUT_SECONDS = 5.0
SQLITE_BUSY_TIMEOUT_MS = 5000


def _clamp_percent(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def _format_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def demo_frame(tick: int | float, scenario: str = 'nominal') -> dict:
    if isinstance(tick, bool) or not isinstance(tick, (int, float)) or not math.isfinite(tick):
        raise ValueError('tick must be a finite number')
    if scenario not in SCENARIOS:
        raise ValueError('Unknown scenario')
    services = []
    for svc in SERVICES:
        status = 'healthy'
        reason = 'Responding within expected range'
        if scenario == 'database':
            status = 'down' if svc['id'] == 'db' else 'degraded'
            reason = (
                'Simulated database stop'
                if svc['id'] == 'db'
                else 'Database dependency unavailable'
            )
        elif scenario == 'cpu' and svc['id'] in ('api', 'edge'):
            status, reason = 'degraded', 'Simulated CPU contention'
        latency = round(
            15 + 8 * (1 + math.sin(tick / 5 + len(svc['id'])))
            + (230 if status == 'degraded' else 0),
            1,
        )
        services.append({**svc, 'status': status, 'reason': reason, 'latency_ms': latency})
    return {
        'mode': 'demo',
        'scenario': scenario,
        'services': services,
        'metrics': {
            'cpu_pct': 96 if scenario == 'cpu' else round(24 + 10 * math.sin(tick / 8), 1),
            'memory_pct': round(43 + 4 * math.sin(tick / 11), 1),
            'disk_pct': 94 if scenario == 'disk' else 36,
            'network_rx_kbps': round(120 + 50 * math.sin(tick / 6), 1),
        },
        'notes': ['Fictional service topology and telemetry. No host services are changed.'],
    }


class LinuxCollector:
    """Reads /proc and disk usage only. Never invokes shell commands or Docker."""

    def __init__(self, proc: str | Path = '/proc', disk_path: str | Path = '/') -> None:
        self.proc = Path(proc)
        self.disk_path = disk_path
        self.previous: tuple[float, tuple[int, int] | None, int | None] | None = None

    def sample(self) -> dict:
        metrics: dict[str, float | None] = dict.fromkeys(
            ['cpu_pct', 'memory_pct', 'disk_pct', 'network_rx_kbps']
        )
        notes: list[str] = []
        now = time.monotonic()
        cpu: tuple[int, int] | None = None
        rx: int | None = None

        try:
            stat_lines = (self.proc / 'stat').read_text(encoding='utf-8').splitlines()
            fields = stat_lines[0].split()[1:9]
            vals = [int(x) for x in fields]
            if len(vals) < 4:
                raise ValueError('Insufficient CPU stat fields')
            cpu = (sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0))
        except (OSError, ValueError, IndexError):
            notes.append('CPU telemetry unavailable')

        try:
            meminfo_lines = (self.proc / 'meminfo').read_text(encoding='utf-8').splitlines()
            mem = {}
            for line in meminfo_lines:
                if ':' not in line:
                    continue
                key, value = line.split(':', 1)
                parts = value.strip().split()
                if parts:
                    mem[key] = int(parts[0])
            if mem['MemTotal'] <= 0:
                raise ZeroDivisionError('MemTotal must be positive')
            metrics['memory_pct'] = _clamp_percent(
                100 * (1 - mem['MemAvailable'] / mem['MemTotal'])
            )
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            notes.append('Memory telemetry unavailable')

        try:
            usage = shutil.disk_usage(self.disk_path)
            if usage.total <= 0:
                raise ZeroDivisionError('Disk total must be positive')
            metrics['disk_pct'] = _clamp_percent(100 * usage.used / usage.total)
        except (OSError, ZeroDivisionError):
            notes.append('Disk telemetry unavailable')

        try:
            net_lines = (self.proc / 'net/dev').read_text(encoding='utf-8').splitlines()[2:]
            rx = sum(
                int(line.split(':', 1)[1].split()[0])
                for line in net_lines
                if ':' in line and line.split(':', 1)[0].strip() != 'lo'
            )
        except (OSError, ValueError, IndexError):
            notes.append('Network telemetry unavailable')

        if self.previous:
            prev_time, prev_cpu, prev_rx = self.previous
            if cpu and prev_cpu and cpu[0] > prev_cpu[0]:
                idle_delta = cpu[1] - prev_cpu[1]
                total_delta = cpu[0] - prev_cpu[0]
                metrics['cpu_pct'] = _clamp_percent(100 * (1 - idle_delta / total_delta))
            if rx is not None and prev_rx is not None and rx >= prev_rx and now > prev_time:
                metrics['network_rx_kbps'] = round((rx - prev_rx) / (now - prev_time) / 1024, 1)
        else:
            notes.append('CPU and network rates need two samples')

        self.previous = (now, cpu, rx)
        return {
            'mode': 'host',
            'scenario': 'read-only',
            'services': [],
            'metrics': metrics,
            'notes': [
                *notes,
                'Local host metrics only. Docker and systemd service discovery are not enabled.',
            ],
        }


class History:
    """Bounded SQLite history store with WAL mode and explicit connection cleanup."""

    def __init__(self, path: str | Path) -> None:
        self.is_memory = str(path) == ':memory:'
        self.path = str(path) if self.is_memory else Path(path)
        self._memory_conn: sqlite3.Connection | None = (
            sqlite3.connect(':memory:', timeout=SQLITE_TIMEOUT_SECONDS, check_same_thread=False)
            if self.is_memory
            else None
        )
        with self.connect() as db:
            if not self.is_memory:
                db.execute('PRAGMA journal_mode = WAL')
                db.execute('PRAGMA synchronous = NORMAL')
            db.executescript(
                'CREATE TABLE IF NOT EXISTS frames ('
                'id INTEGER PRIMARY KEY, '
                'ts REAL NOT NULL, '
                'payload TEXT NOT NULL);'
                'CREATE TABLE IF NOT EXISTS events ('
                'id INTEGER PRIMARY KEY, '
                'ts REAL NOT NULL, '
                'kind TEXT NOT NULL, '
                'message TEXT NOT NULL, '
                'frame_id INTEGER);'
                'CREATE INDEX IF NOT EXISTS idx_events_frame_id ON events(frame_id);'
            )

    @contextmanager
    def connect(self):
        if self._memory_conn is not None:
            self._memory_conn.execute(f'PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}')
            self._memory_conn.execute('PRAGMA foreign_keys = ON')
            with self._memory_conn:
                yield self._memory_conn
            return
        conn = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            conn.execute(f'PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}')
            conn.execute('PRAGMA foreign_keys = ON')
            with conn:
                yield conn
        finally:
            conn.close()

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def ping(self) -> bool:
        with self.connect() as db:
            row = db.execute('SELECT 1').fetchone()
        return row == (1,)

    def save(self, frame: dict) -> dict:
        record = dict(frame, ts=time.time())
        payload = json.dumps(record, allow_nan=False)
        with self.connect() as db:
            cur = db.execute(
                'INSERT INTO frames(ts, payload) VALUES (?, ?)',
                (record['ts'], payload),
            )
            record['id'] = cur.lastrowid
            # Bound disk growth: last 720 samples and 1000 events, not an archival store.
            db.execute(
                'DELETE FROM frames WHERE id NOT IN '
                '(SELECT id FROM frames ORDER BY id DESC LIMIT ?)',
                (MAX_FRAMES,),
            )
        return record

    def frames(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute('SELECT id, payload FROM frames ORDER BY id').fetchall()
        return [dict(json.loads(payload), id=frame_id) for frame_id, payload in rows]

    def event(self, kind: str, message: str, frame_id: int | None = None) -> None:
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError('Event kind must be a non-empty string')
        if not isinstance(message, str) or not message.strip():
            raise ValueError('Event message must be a non-empty string')
        with self.connect() as db:
            db.execute(
                'INSERT INTO events(ts, kind, message, frame_id) VALUES (?, ?, ?, ?)',
                (time.time(), kind.strip(), message.strip(), frame_id),
            )
            db.execute(
                'DELETE FROM events WHERE id NOT IN '
                '(SELECT id FROM events ORDER BY id DESC LIMIT ?)',
                (MAX_EVENTS,),
            )

    def events(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                'SELECT id, ts, kind, message, frame_id FROM events ORDER BY id DESC LIMIT ?',
                (RECENT_EVENTS_LIMIT,),
            ).fetchall()
        return [
            {'id': row_id, 'ts': ts, 'kind': kind, 'message': message, 'frame_id': frame_id}
            for row_id, ts, kind, message, frame_id in rows
        ]


def investigate(frame: dict) -> list[str]:
    """Evidence-based rules; correlations are observations, not inferred root causes."""
    findings = []
    if any(s['id'] == 'db' and s['status'] == 'down' for s in frame.get('services', [])):
        findings.append(
            'Database is down; API, gateway, and archive depend on it in the demo topology. '
            'Check database availability before downstream services.'
        )
    metrics = frame.get('metrics', {})
    for key, threshold, message in [
        ('cpu_pct', 90, 'CPU exceeds 90%. Review workload and per-process usage.'),
        (
            'disk_pct',
            90,
            'Disk exceeds 90%. Review capacity and retention before deleting anything.',
        ),
        ('memory_pct', 90, 'Memory exceeds 90%. Inspect process usage and memory pressure.'),
    ]:
        val = metrics.get(key)
        if val is not None and val >= threshold:
            findings.append(message)
    return findings or ['No configured threshold or dependency rule is triggered in this frame.']


def _sanitize_line(text: object) -> str:
    return str(text).replace('\r', ' ').replace('\n', ' ')


def report(frame: dict, events: list[dict]) -> str:
    lines = [
        '# YEET Control Room — Incident report',
        '',
        f"Mode: {_sanitize_line(frame['mode'])}",
        f"Frame: {_sanitize_line(frame['id'])} / {_format_utc(frame['ts'])}",
        f"Scenario: {_sanitize_line(frame['scenario'])}",
        '',
        '## Metrics',
    ]
    lines += [
        f'- {_sanitize_line(k)}: {_sanitize_line(v) if v is not None else "unavailable"}'
        for k, v in frame['metrics'].items()
    ]
    lines += ['', '## Observations (rule-based; not proof of root cause)']
    lines += ['- ' + _sanitize_line(x) for x in investigate(frame)]
    lines += ['', '## Recorded events through selected frame']
    lines += [
        f"- {_format_utc(e['ts'])}: {_sanitize_line(e['message'])}"
        for e in reversed(events)
        if e['frame_id'] is not None and e['frame_id'] <= frame['id']
    ]
    lines += [
        '',
        '## Scope',
        'Demo events are simulated. Host mode reads only local /proc and disk usage.',
        'History is bounded. This report is an aid to investigation, not a complete audit log.',
    ]
    return '\n'.join(lines) + '\n'
