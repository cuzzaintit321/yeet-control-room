'use strict';

const ALLOWED_STATUSES = new Set(['healthy', 'degraded', 'down']);
const REQUEST_TIMEOUT_MS = 4000;
const POLL_INTERVAL_MS = 2000;

let state = null;
let selectedId = null;
let busy = false;

const $ = id => document.getElementById(id);

const formatTime = ts => {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) {
    return '--:--:--';
  }
  return new Date(ts * 1000).toISOString().slice(11, 19);
};

const el = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.textContent = String(text);
  }
  if (cls) {
    node.className = cls;
  }
  return node;
};

async function fetchWithTimeout(url, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

function findings(frame) {
  const out = [];
  if (frame.services.some(s => s.id === 'db' && s.status === 'down')) {
    out.push(
      'Database is down. The API, gateway, and archive depend on it in this demo. ' +
      'Check database availability first.'
    );
  }
  [
    ['cpu_pct', 'CPU'],
    ['memory_pct', 'Memory'],
    ['disk_pct', 'Disk'],
  ].forEach(([key, label]) => {
    const val = frame.metrics[key];
    if (typeof val === 'number' && Number.isFinite(val) && val >= 90) {
      out.push(`${label} exceeds 90%. Inspect the workload or capacity before making changes.`);
    }
  });
  return out.length
    ? out
    : ['No configured threshold or dependency rule is triggered in this frame.'];
}

function render() {
  const frames = state?.frames;
  if (!Array.isArray(frames) || !frames.length) {
    return;
  }

  let index = selectedId === null ? frames.length - 1 : frames.findIndex(f => f.id === selectedId);
  if (index < 0) {
    index = 0;
    selectedId = frames[0].id;
  }

  const f = frames[index];
  const live = selectedId === null;

  $('mode').textContent = f.mode === 'demo' ? 'DEMO UNIVERSE' : 'LOCAL HOST / READ ONLY';
  const attention =
    f.services.some(s => s.status !== 'healthy') ||
    Object.entries(f.metrics).some(
      ([k, v]) => k.endsWith('_pct') && typeof v === 'number' && Number.isFinite(v) && v >= 90
    );
  $('health').textContent = attention ? 'ATTENTION REQUIRED' : 'MISSION NOMINAL';
  $('view').textContent = live ? 'LIVE FEED / 2s' : 'REPLAY / FRAME ' + f.id;

  const metricsRoot = $('metrics');
  metricsRoot.replaceChildren();
  [
    ['cpu_pct', 'CPU LOAD', '%'],
    ['memory_pct', 'MEMORY', '%'],
    ['disk_pct', 'DISK USED', '%'],
    ['network_rx_kbps', 'NETWORK RX', 'KiB/s'],
  ].forEach(([key, label, unit]) => {
    const v = f.metrics[key];
    const hasVal = typeof v === 'number' && Number.isFinite(v);
    const isWarn = hasVal && key !== 'network_rx_kbps' && v >= 90;
    const card = el('div', undefined, 'metric' + (isWarn ? ' warn' : ''));
    card.append(el('span', label, 'metric-label'));
    const number = el('strong', hasVal ? v.toFixed(1) : '—');
    number.append(el('small', unit));
    card.append(number);
    const meter = el('div', undefined, 'meter');
    const fill = el('b');
    const pct = !hasVal ? 0 : Math.max(0, Math.min(100, key === 'network_rx_kbps' ? v / 4 : v));
    fill.style.width = pct + '%';
    meter.append(fill);
    card.append(meter);
    metricsRoot.append(card);
  });

  const nodesRoot = $('nodes');
  nodesRoot.replaceChildren();
  const names = Object.fromEntries(f.services.map(s => [s.id, s.name]));
  f.services.forEach(s => {
    const safeStatus = ALLOWED_STATUSES.has(s.status) ? s.status : 'degraded';
    const node = el('div', undefined, 'node ' + safeStatus);
    node.title = String(s.reason ?? '');
    node.append(
      el('small', s.kind),
      el('strong', s.name),
      el('p', safeStatus.toUpperCase() + ' / ' + s.latency_ms + ' ms'),
      el(
        'em',
        s.depends.length
          ? '→ ' + s.depends.map(id => names[id] ?? id).join(', ')
          : '● No upstream dependency'
      )
    );
    nodesRoot.append(node);
  });
  if (!f.services.length) {
    nodesRoot.append(el('p', 'Host telemetry only. Service discovery is not enabled.', 'caption'));
  }

  $('topology-note').textContent =
    f.mode === 'demo'
      ? 'Fictional services · arrows point to dependencies'
      : (f.notes || []).join(' ');

  document.querySelectorAll('[data-scenario]').forEach(btn => {
    btn.disabled = state.mode !== 'demo' || busy || !live;
  });
  $('chaos-note').textContent =
    state.mode !== 'demo'
      ? 'Host mode has no service controls.'
      : live
        ? 'Demo controls never change real services.'
        : 'Return to live to run another simulation.';

  const scrubber = $('scrubber');
  scrubber.max = String(frames.length - 1);
  scrubber.value = String(index);
  $('time-start').textContent = formatTime(frames[0].ts);
  $('time-end').textContent = formatTime(frames[frames.length - 1].ts);
  $('selected-time').textContent = formatTime(f.ts) + ' UTC / ' + f.scenario;
  $('report').href = '/api/report?frame=' + encodeURIComponent(String(f.id));

  const chart = $('chart');
  chart.replaceChildren();
  // Downsample to at most 120 bars, preserving the selected frame as its own bar.
  const step = Math.max(1, Math.ceil(frames.length / 119));
  const indices = new Set([index]);
  for (let i = 0; i < frames.length; i += step) {
    indices.add(i);
  }
  const sorted = [...indices].sort((a, b) => a - b);
  sorted.forEach(i => {
    const cpuVal = frames[i].metrics.cpu_pct;
    const heightPct =
      typeof cpuVal === 'number' && Number.isFinite(cpuVal)
        ? Math.min(100, Math.max(2, cpuVal))
        : 2;
    const bar = el('div', undefined, 'bar' + (i === index ? ' selected' : ''));
    bar.style.height = heightPct + '%';
    bar.title = formatTime(frames[i].ts) + ' CPU ' + (cpuVal ?? 'unavailable');
    chart.append(bar);
  });
  chart.setAttribute('aria-label', `CPU history chart (${frames.length} retained samples)`);

  $('findings').replaceChildren(...findings(f).map(msg => el('p', msg)));

  const eventsRoot = $('events');
  eventsRoot.replaceChildren(
    ...state.events
      .filter(e => (e.frame_id === null ? e.ts <= f.ts : e.frame_id <= f.id))
      .slice(0, 15)
      .map(e => {
        const row = el('div', undefined, 'event');
        row.append(el('time', formatTime(e.ts)), el('span', e.message));
        return row;
      })
  );

  $('scope').textContent =
    state.mode === 'demo'
      ? 'SIMULATED TELEMETRY · NO EXTERNAL REQUESTS'
      : 'LOCAL /PROC + DISK · NO SERVICE CONTROL';
}

async function refresh() {
  try {
    const response = await fetchWithTimeout('/api/state', { cache: 'no-store' });
    if (!response.ok) {
      throw new Error('Telemetry request failed');
    }
    state = await response.json();
    $('connection').textContent = 'TELEMETRY ONLINE';
    $('connection-box').classList.remove('offline');
    $('error').hidden = true;
    render();
  } catch (err) {
    $('connection').textContent = 'OFFLINE';
    $('connection-box').classList.add('offline');
    const msg = err?.name === 'AbortError' ? 'Telemetry request timed out' : err?.message || 'Telemetry offline';
    $('error').textContent = msg + ' — retrying in 2 seconds.';
    $('error').hidden = false;
  }
}

document.querySelectorAll('[data-scenario]').forEach(btn =>
  btn.addEventListener('click', async () => {
    if (!state || busy) {
      return;
    }
    busy = true;
    render();
    try {
      const response = await fetchWithTimeout('/api/scenario', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Mission-Token': state.token,
        },
        body: JSON.stringify({ scenario: btn.dataset.scenario }),
      });
      if (!response.ok) {
        throw new Error('Scenario change failed');
      }
      selectedId = null;
      await refresh();
    } catch (err) {
      $('error').textContent = err?.message || 'Scenario change failed';
      $('error').hidden = false;
    } finally {
      busy = false;
      render();
    }
  })
);

$('scrubber').addEventListener('input', e => {
  if (state) {
    selectedId = state.frames[Number(e.target.value)]?.id ?? null;
    render();
  }
});

$('live').addEventListener('click', () => {
  selectedId = null;
  if (state) {
    render();
  }
});

setInterval(() => {
  $('clock').textContent = new Date().toISOString().slice(11, 19) + ' UTC';
}, 1000);

(async function poll() {
  await refresh();
  setTimeout(poll, POLL_INTERVAL_MS);
})();
