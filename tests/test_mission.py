import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import History, LinuxCollector, demo_frame, investigate, report
from server import WEB, Mission, _env_port, _env_sample_interval, make_server


class CoreTests(unittest.TestCase):
    def test_dependency_failure_and_recovery(self):
        failed = demo_frame(1, 'database')
        self.assertEqual(next(s['status'] for s in failed['services'] if s['id'] == 'db'), 'down')
        self.assertTrue(
            all(s['status'] == 'degraded' for s in failed['services'] if s['id'] != 'db')
        )
        self.assertIn('Database is down', investigate(failed)[0])
        self.assertTrue(all(s['status'] == 'healthy' for s in demo_frame(2)['services']))

    def test_thresholds_and_invalid_inputs(self):
        self.assertIn('CPU exceeds', investigate(demo_frame(0, 'cpu'))[0])
        self.assertIn('Disk exceeds', investigate(demo_frame(0, 'disk'))[0])
        mem_frame = demo_frame(0, 'nominal')
        mem_frame['metrics']['memory_pct'] = 92.5
        self.assertIn('Memory exceeds', investigate(mem_frame)[0])
        with self.assertRaises(ValueError):
            demo_frame(0, 'oops')
        for bad_tick in (True, float('nan'), float('inf'), '1'):
            with self.assertRaises(ValueError):
                demo_frame(bad_tick, 'nominal')

    def test_history_persistence_retention_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'history.db'
            h = History(path)
            self.assertTrue(h.ping())
            with h.connect() as db:
                mode = db.execute('PRAGMA journal_mode').fetchone()[0]
                self.assertEqual(mode.lower(), 'wal')
            first = h.save(demo_frame(0, 'database'))
            h.event('simulation', 'Database unavailable', first['id'])
            recovered = h.save(demo_frame(1))
            h.event('recovery', 'Recovered', recovered['id'])
            text = report(first, h.events())
            self.assertIn('Database unavailable', text)
            self.assertNotIn(': Recovered', text)
            self.assertEqual(len(History(path).frames()), 2)
            for i in range(725):
                h.save(demo_frame(i))
            self.assertEqual(len(h.frames()), 720)
            h.close()

    def test_history_in_memory_and_event_validation(self):
        h = History(':memory:')
        try:
            self.assertTrue(h.ping())
            frame = h.save(demo_frame(0))
            h.event('startup', 'Line1\nLine2', frame['id'])
            out = report(frame, h.events())
            self.assertIn('- ', out)
            self.assertNotIn('Line1\nLine2', out)
            with self.assertRaises(ValueError):
                h.event('', 'empty kind')
            with self.assertRaises(ValueError):
                h.event('startup', '   ')
        finally:
            h.close()

    def test_collector_missing_proc(self):
        with tempfile.TemporaryDirectory() as d:
            f = LinuxCollector(d).sample()
            self.assertIsNone(f['metrics']['cpu_pct'])
            self.assertIsNone(f['metrics']['memory_pct'])
            self.assertEqual(f['services'], [])
            self.assertTrue(f['notes'])

    def test_collector_real_counters_with_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'net').mkdir()
            (root / 'stat').write_text('cpu  10 0 10 80 0 0 0 0 0 0\n', encoding='utf-8')
            (root / 'meminfo').write_text(
                'MalformedLineWithoutColon\nMemTotal: 1000 kB\nMemAvailable: 400 kB\n',
                encoding='utf-8',
            )
            (root / 'net/dev').write_text(
                'header\nheader\n eth0: 100 0 0 0\n lo: 9000 0 0\n',
                encoding='utf-8',
            )
            collector = LinuxCollector(root)
            self.assertIsNone(collector.sample()['metrics']['cpu_pct'])
            (root / 'stat').write_text('cpu  30 0 10 160 0 0 0 0 0 0\n', encoding='utf-8')
            (root / 'net/dev').write_text('header\nheader\n eth0: 200 0 0 0\n', encoding='utf-8')
            frame = collector.sample()
            self.assertEqual(frame['metrics']['cpu_pct'], 20)
            self.assertEqual(frame['metrics']['memory_pct'], 60)
            self.assertGreater(frame['metrics']['network_rx_kbps'], 0)

            # Counter wrap / MemTotal=0 must produce None rather than negative or NaN values.
            (root / 'meminfo').write_text('MemTotal: 0 kB\nMemAvailable: 0 kB\n', encoding='utf-8')
            (root / 'net/dev').write_text('header\nheader\n eth0: 50 0 0 0\n', encoding='utf-8')
            wrapped = collector.sample()
            self.assertIsNone(wrapped['metrics']['memory_pct'])
            self.assertIsNone(wrapped['metrics']['network_rx_kbps'])


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mission = Mission(Path(self.tmp.name) / 'mission.db')
        self.server = make_server(self.mission, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        self.mission.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def request_raw(self, path, method='GET', body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.request(method, path, body, headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, data, resp_headers
        finally:
            conn.close()

    def request(self, path, method='GET', body=None, headers=None):
        status, data, _ = self.request_raw(path, method=method, body=body, headers=headers)
        return status, data

    def post(self, scenario, headers=None):
        h = {
            'Content-Type': 'application/json',
            'Origin': f'http://127.0.0.1:{self.port}',
            'X-Mission-Token': self.mission.token,
        }
        if headers:
            h.update(headers)
        return self.request('/api/scenario', 'POST', json.dumps({'scenario': scenario}), h)

    def test_complete_incident_replay_report_recovery(self):
        self.assertEqual(self.request('/')[0], 200)
        original = json.loads(self.request('/api/state')[1])['frames'][-1]
        status, data = self.post('database')
        self.assertEqual(status, 200)
        failed = json.loads(data)
        self.assertEqual(failed['scenario'], 'database')
        self.post('nominal')
        state = json.loads(self.request('/api/state')[1])
        self.assertEqual(state['frames'][0]['id'], original['id'])
        self.assertEqual(state['frames'][-1]['scenario'], 'nominal')
        status, data = self.request('/api/report?frame=' + str(failed['id']))
        self.assertEqual(status, 200)
        self.assertIn(b'Database is down', data)
        self.assertNotIn(b'All systems nominal', data)

    def test_health_and_head_support(self):
        for path in ('/health', '/healthz'):
            status, data, _ = self.request_raw(path)
            self.assertEqual(status, 200)
            payload = json.loads(data)
            self.assertEqual(payload, {'status': 'ok', 'mode': 'demo'})
            self.assertNotIn('token', payload)

        head_paths = (
            '/',
            '/app.js',
            '/style.css',
            '/favicon.svg',
            '/health',
            '/api/state',
            '/api/report',
        )
        for path in head_paths:
            status, data, headers = self.request_raw(path, method='HEAD')
            self.assertEqual(status, 200, msg=f'HEAD {path} failed')
            self.assertEqual(data, b'')
            self.assertGreater(int(headers['content-length']), 0)

        self.mission.collection_failed = True
        self.assertEqual(self.request('/health')[0], 503)
        self.assertEqual(self.request('/api/state')[0], 503)
        self.mission.collection_failed = False

    def test_security_headers_csp_and_static_safety(self):
        status, html_bytes, headers = self.request_raw('/')
        self.assertEqual(status, 200)
        csp = headers['content-security-policy']
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn('unsafe-inline', csp)
        self.assertNotIn('unsafe-eval', csp)
        self.assertEqual(headers['x-frame-options'], 'DENY')
        self.assertEqual(headers['x-content-type-options'], 'nosniff')
        self.assertEqual(headers['referrer-policy'], 'no-referrer')
        self.assertEqual(headers['cross-origin-resource-policy'], 'same-origin')
        self.assertEqual(headers['cross-origin-opener-policy'], 'same-origin')
        self.assertEqual(headers['cache-control'], 'no-store')
        self.assertIn('camera=()', headers['permissions-policy'])
        self.assertEqual(headers['server'], 'yeet-control-room')

        html = html_bytes.decode('utf-8')
        self.assertIn('noindex, nofollow', html)
        self.assertIn('class="skip-link"', html)
        self.assertIn('href="/favicon.svg"', html)

        js_text = (WEB / 'app.js').read_text(encoding='utf-8')
        for sink in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval('):
            self.assertNotIn(sink, js_text)

    def test_session_origin_host_and_sec_fetch_guards(self):
        self.assertEqual(self.post('cpu', {'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.post('cpu', {'X-Mission-Token': 'wrong'})[0], 403)
        self.assertEqual(self.post('cpu', {'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.post('cpu', {'Sec-Fetch-Site': 'same-origin'})[0], 200)
        self.assertEqual(self.request('/api/state', headers={'Host': 'evil.example'})[0], 403)
        self.assertEqual(
            self.request('/api/state', headers={'Sec-Fetch-Site': 'cross-site'})[0],
            403,
        )
        self.assertEqual(self.request('/api/scenario', 'POST', '{}')[0], 403)

        # Duplicate Host header must be rejected even if the first looks valid.
        with socket.create_connection(('127.0.0.1', self.port), timeout=3) as sock:
            raw_req = (
                f'GET /health HTTP/1.0\r\n'
                f'Host: 127.0.0.1:{self.port}\r\n'
                f'Host: evil.example\r\n\r\n'
            ).encode('ascii')
            sock.sendall(raw_req)
            resp = sock.recv(4096)
        self.assertIn(b'403', resp.splitlines()[0])

    def test_invalid_payloads_smuggling_methods_and_missing_frames(self):
        self.assertEqual(self.post('not-a-scenario')[0], 400)
        self.assertEqual(self.post('cpu', {'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(
            self.post('cpu', {'Content-Type': 'application/json; charset=utf-8'})[0],
            200,
        )
        self.assertEqual(
            self.post('cpu', {'Content-Type': 'application/json; charset=latin-1'})[0],
            415,
        )

        h = {
            'Content-Type': 'application/json',
            'Origin': f'http://127.0.0.1:{self.port}',
            'X-Mission-Token': self.mission.token,
        }
        bad_bodies = [
            '[1]',
            '{bad',
            'x' * 1025,
            '{"scenario": NaN}',
            '{"scenario": 1}',
            '{"scenario": "cpu", "x": 1}',
        ]
        for body in bad_bodies:
            self.assertEqual(self.request('/api/scenario', 'POST', body, h)[0], 400)

        # Transfer-Encoding must be explicitly rejected to prevent request smuggling.
        with socket.create_connection(('127.0.0.1', self.port), timeout=3) as sock:
            smuggle = (
                f'POST /api/scenario HTTP/1.1\r\n'
                f'Host: 127.0.0.1:{self.port}\r\n'
                f'Origin: http://127.0.0.1:{self.port}\r\n'
                f'X-Mission-Token: {self.mission.token}\r\n'
                f'Content-Type: application/json\r\n'
                f'Transfer-Encoding: chunked\r\n'
                f'Content-Length: 18\r\n\r\n'
                f'{{"scenario":"cpu"}}'
            ).encode('ascii')
            sock.sendall(smuggle)
            resp = sock.recv(4096)
        self.assertIn(b'400', resp.splitlines()[0])

        # Unsupported HTTP methods return masked JSON error, not Python version HTML.
        status, data, headers = self.request_raw(
            '/api/scenario', method='PUT', body='{}', headers=h
        )
        self.assertEqual(status, 501)
        self.assertEqual(headers['x-frame-options'], 'DENY')
        self.assertEqual(json.loads(data), {'error': 'Unsupported method'})

        self.assertEqual(self.request('/api/report?frame=999999')[0], 404)
        self.assertEqual(self.request('/api/report?frame=-1')[0], 404)
        self.assertEqual(self.request('/api/scenario?x=1', 'POST', '{"scenario":"cpu"}', h)[0], 404)
        self.assertEqual(self.request('/' + 'a' * 2100)[0], 414)
        self.assertEqual(self.request('/../../core.py')[0], 404)
        self.assertEqual(self.request('/%2e%2e/core.py')[0], 404)
        self.assertEqual(self.request('/data/demo.sqlite3')[0], 404)

        # Duplicate Content-Length and negative Content-Length must be rejected.
        with socket.create_connection(('127.0.0.1', self.port), timeout=3) as sock:
            dup_cl = (
                f'POST /api/scenario HTTP/1.0\r\n'
                f'Host: 127.0.0.1:{self.port}\r\n'
                f'Origin: http://127.0.0.1:{self.port}\r\n'
                f'X-Mission-Token: {self.mission.token}\r\n'
                f'Content-Type: application/json\r\n'
                f'Content-Length: 18\r\n'
                f'Content-Length: 18\r\n\r\n'
                f'{{"scenario":"cpu"}}'
            ).encode('ascii')
            sock.sendall(dup_cl)
            resp = sock.recv(4096)
        self.assertIn(b'400', resp.splitlines()[0])

    def test_rate_limiting_and_concurrency(self):
        limited = make_server(
            self.mission,
            0,
            read_rate_limit=(3, 10.0),
            write_rate_limit=(2, 10.0),
        )
        t = threading.Thread(target=limited.serve_forever, daemon=True)
        t.start()
        try:
            port = limited.server_port
            for _ in range(3):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                conn.request('GET', '/health')
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 200)

            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
            conn.request('GET', '/health')
            resp = conn.getresponse()
            resp.read()
            retry_after = resp.getheader('Retry-After')
            conn.close()
            self.assertEqual(resp.status, 429)
            self.assertIsNotNone(retry_after)

            post_headers = {
                'Content-Type': 'application/json',
                'Origin': f'http://127.0.0.1:{port}',
                'X-Mission-Token': self.mission.token,
            }
            for _ in range(2):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                conn.request('POST', '/api/scenario', '{"scenario":"cpu"}', post_headers)
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 200)

            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
            conn.request('POST', '/api/scenario', '{"scenario":"nominal"}', post_headers)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, 429)
        finally:
            limited.shutdown()
            limited.server_close()
            t.join(timeout=3)

        # Concurrent requests succeed cleanly without socket/thread leaks.
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(lambda _: self.request('/health')[0], range(16)))
        self.assertEqual(statuses, [200] * 16)

        # Exhausted BoundedSemaphore triggers 503 busy rejection cleanly.
        self.assertTrue(self.server._semaphore._value > 0)
        acquired = [self.server._semaphore.acquire(blocking=False) for _ in range(32)]
        try:
            status, body, headers = self.request_raw('/health')
            self.assertEqual(status, 503)
            self.assertEqual(headers.get('retry-after'), '1')
            self.assertEqual(json.loads(body), {'error': 'Server busy; retry shortly'})
        finally:
            for ok in acquired:
                if ok:
                    self.server._semaphore.release()

    def test_host_mode_rejects_chaos(self):
        self.mission.mode = 'host'
        self.assertEqual(self.post('database')[0], 400)
        f = self.mission.sample()
        self.assertEqual(f['mode'], 'host')
        self.assertEqual(f['services'], [])


class LifecycleTests(unittest.TestCase):
    def test_sigterm_graceful_shutdown_and_permissions(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'mission-data'
            proc = subprocess.Popen(
                [sys.executable, 'server.py', '--port', '0', '--data', str(data_dir)],
                cwd=repo_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready_line = proc.stdout.readline().strip()
                self.assertIn('http://127.0.0.1:', ready_line)
                port = int(ready_line.rsplit(':', 1)[1])

                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                try:
                    conn.request('GET', '/health')
                    resp = conn.getresponse()
                    body = json.loads(resp.read())
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(body['status'], 'ok')
                finally:
                    conn.close()

                db_file = data_dir / 'demo.sqlite3'
                self.assertTrue(db_file.exists())
                if os.name == 'posix':
                    self.assertEqual(data_dir.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(db_file.stat().st_mode & 0o777, 0o600)

                proc.terminate()
                rc = proc.wait(timeout=5)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

    def test_env_var_validation(self):
        orig_port = os.environ.get('YEET_PORT')
        orig_interval = os.environ.get('YEET_SAMPLE_INTERVAL')
        try:
            os.environ['YEET_PORT'] = '9001'
            self.assertEqual(_env_port(), 9001)
            os.environ['YEET_PORT'] = '70000'
            with self.assertRaises(SystemExit):
                _env_port()

            os.environ['YEET_SAMPLE_INTERVAL'] = '1.5'
            self.assertEqual(_env_sample_interval(), 1.5)
            os.environ['YEET_SAMPLE_INTERVAL'] = '0.01'
            with self.assertRaises(SystemExit):
                _env_sample_interval()
        finally:
            if orig_port is None:
                os.environ.pop('YEET_PORT', None)
            else:
                os.environ['YEET_PORT'] = orig_port
            if orig_interval is None:
                os.environ.pop('YEET_SAMPLE_INTERVAL', None)
            else:
                os.environ['YEET_SAMPLE_INTERVAL'] = orig_interval


if __name__ == '__main__':
    unittest.main()
