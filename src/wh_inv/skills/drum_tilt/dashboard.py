"""Industrial light-themed dashboard for the Drum Tilt Detection & Daily Counting System."""

DRUM_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Drum Tilt Counter — Dhoop Plant (DRUM_01 / DRUM_02 / DRUM_03)</title>
  <style>
    :root {
      --bg:#f4f6f9; --card:#ffffff; --subtle:#f6f8fa; --border:#d8dee4;
      --text:#1f2328; --muted:#59636e; --ok:#1a7f37; --ok-soft:#dafbe1;
      --warn:#9a6700; --warn-soft:#fff8c5; --bad:#cf222e; --bad-soft:#ffebe9;
      --accent:#0969da; --accent-soft:#ddf4ff; --purple:#6639ba;
    }
    * { box-sizing:border-box; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
    body { margin:0; padding:20px 24px; background:var(--bg); color:var(--text); }
    header {
      display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px;
      background:var(--card); border:1px solid var(--border); border-radius:12px;
      padding:14px 18px; margin-bottom:16px;
    }
    h1 { margin:0; font-size:19px; }
    .sub { color:var(--muted); font-size:12.5px; margin-top:3px; }
    .row { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
    button, input[type="date"], input[type="text"] {
      background:var(--card); color:var(--text); border:1px solid var(--border);
      border-radius:7px; padding:7px 12px; font-size:12.5px;
    }
    button { cursor:pointer; font-weight:600; }
    button:hover { border-color:var(--accent); color:var(--accent); }
    .btn-primary { background:var(--ok); color:#fff; border-color:var(--ok); }
    .btn-primary:hover { background:#166c2f; color:#fff; border-color:#166c2f; }
    .nav-tabs { display:inline-flex; background:var(--subtle); border:1px solid var(--border); border-radius:8px; padding:3px; gap:2px; }
    .tab-btn { background:transparent; border:none; border-radius:6px; padding:6px 13px; color:var(--muted); }
    .tab-btn.active { background:var(--card); color:var(--accent); box-shadow:0 1px 2px rgba(0,0,0,0.08); }
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px 18px; margin-bottom:16px; }
    .card h2 { margin:0 0 10px 0; font-size:15px; }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:12px; margin-bottom:16px; }
    .two-col { display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:14px; }
    .hero-total {
      background:linear-gradient(135deg,#0969da,#1f6feb); color:#fff; border:none;
      display:flex; flex-direction:column; justify-content:center;
    }
    .hero-total .label { font-size:11.5px; text-transform:uppercase; opacity:.85; font-weight:700; letter-spacing:.04em; }
    .hero-total .val { font-size:44px; font-weight:800; line-height:1.05; margin:4px 0; }
    .hero-total .hint { font-size:12px; opacity:.85; }
    .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; border:1px solid var(--border); background:var(--subtle); }
    .pill.ok { background:var(--ok-soft); color:var(--ok); border-color:#4ac26b66; }
    .pill.warn { background:var(--warn-soft); color:var(--warn); border-color:#d4a72c66; }
    .pill.bad { background:var(--bad-soft); color:var(--bad); border-color:#ff818266; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); }
    th { background:var(--subtle); color:var(--muted); font-size:11px; text-transform:uppercase; }
    .hidden { display:none !important; }
    .empty { padding:22px; text-align:center; color:var(--muted); background:var(--subtle); border:1px dashed var(--border); border-radius:8px; font-size:13px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Drum Tilt Detection &amp; Daily Counter</h1>
      <div class="sub">Dhoop Plant &bull; DRUM_01 + DRUM_02 + DRUM_03 &bull; Timezone: Asia/Kolkata &bull; Autonomous Local-First</div>
    </div>
    <div class="row">
      <div class="nav-tabs">
        <button id="tOverview" class="tab-btn active" onclick="showTab('overview')">Overview</button>
        <button id="tLive" class="tab-btn" onclick="showTab('live')">Live CCTV</button>
        <button id="tAnalytics" class="tab-btn" onclick="showTab('analytics')">Analytics &amp; History</button>
        <a class="tab-btn" href="/pouches" style="text-decoration:none;display:inline-flex;align-items:center;">Pouch Manufacturing</a>
      </div>
      <input type="date" id="datePicker" onchange="refreshAll()" />
      <button class="btn-primary" onclick="exportExcel()">Export Day (.xlsx)</button>
      <button onclick="exportAllExcel()">Export All Dates (.xlsx)</button>
      <button onclick="exportCsv()">Export CSV</button>
      <span class="pill" id="wsBadge">WS CONNECTING</span>
      <a href="/main-gate" style="font-size:12.5px;color:var(--accent);text-decoration:none;font-weight:600;">Main Gate</a>
      <a href="/" style="font-size:12.5px;color:var(--accent);text-decoration:none;font-weight:600;">&larr; Main Console</a>
    </div>
  </header>

  <!-- OVERVIEW TAB -->
  <section id="paneOverview">
    <div class="grid">
      <div class="card hero-total" style="margin-bottom:0;">
        <div class="label">TOTAL_DAILY_TILT_EVENTS</div>
        <div class="val" id="heroTotal">0</div>
        <div class="hint" id="heroDate">DRUM_01 + DRUM_02 + DRUM_03</div>
      </div>
      <div id="drumCards" style="display:contents;"></div>
    </div>
    <div class="card">
      <h2>System &amp; Camera Health</h2>
      <div class="row" id="healthBar" style="gap:18px;font-size:13px;"></div>
      <div class="sub" id="modelStatus" style="margin-top:8px;"></div>
    </div>
    <div class="card">
      <h2>Recent Confirmed Tilt Events</h2>
      <table>
        <thead><tr><th>Confirmed At</th><th>Drum</th><th>Duration</th><th>Max Angle</th><th>Confidence</th><th>Status</th></tr></thead>
        <tbody id="recentEventsBody"></tbody>
      </table>
    </div>
  </section>

  <!-- LIVE CCTV TAB -->
  <section id="paneLive" class="hidden">
    <div class="card">
      <h2>Live CCTV View — Dhoop Plant (DRUM_01 / DRUM_02 / DRUM_03 Overlays)</h2>
      <img id="liveImg" src="/api/v1/drums/camera/snapshot" alt="Dhoop Plant CCTV"
           style="width:100%;max-height:520px;object-fit:contain;background:#181e26;border:1px solid var(--border);border-radius:8px;display:block;" />
      <div class="sub" id="liveMeta" style="margin:8px 0;">FPS: 0</div>
      <div class="row">
        <input type="text" id="camSrc" placeholder="Leave blank to use DRUM_CAM_RTSP_URI from .env (or paste rtsp:// / video.mp4)" style="flex:1;min-width:260px;" />
        <button class="btn-primary" onclick="startCam()">Start Camera</button>
        <button onclick="stopCam()">Stop</button>
      </div>
    </div>
  </section>

  <!-- ANALYTICS & HISTORY TAB -->
  <section id="paneAnalytics" class="hidden">
    <div class="grid" id="analyticsKpis"></div>
    <div class="two-col">
      <div class="card">
        <h2>Individual Drum Comparison (Selected Date)</h2>
        <div id="drumCompBars"></div>
      </div>
      <div class="card">
        <h2>Hourly Event Distribution (Asia/Kolkata)</h2>
        <div id="hourlyChart"></div>
      </div>
    </div>
    <div class="card">
      <h2>Historical Event Log</h2>
      <table>
        <thead><tr><th>Event Time</th><th>Drum</th><th>Duration</th><th>Max Angle</th><th>Confidence</th><th>Cal Ver</th><th>Model</th><th>Evidence</th></tr></thead>
        <tbody id="histEventsBody"></tbody>
      </table>
    </div>
  </section>

<script>
let streamStarted = false;
function todayIST() {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).formatToParts(new Date());
  const y = parts.find(p => p.type === 'year').value;
  const m = parts.find(p => p.type === 'month').value;
  const d = parts.find(p => p.type === 'day').value;
  return `${y}-${m}-${d}`;
}
document.getElementById('datePicker').value = todayIST();

function showTab(tab) {
  ['overview','live','analytics'].forEach(t => {
    document.getElementById('pane' + t[0].toUpperCase() + t.slice(1)).classList.toggle('hidden', t !== tab);
    document.getElementById('t' + t[0].toUpperCase() + t.slice(1)).classList.toggle('active', t === tab);
  });
  if (tab === 'live') {
    const img = document.getElementById('liveImg');
    img.src = streamStarted ? '/api/v1/drums/camera/stream?t=' + Date.now() : '/api/v1/drums/camera/snapshot?t=' + Date.now();
  }
  refreshAll();
}

function statePillClass(s) {
  if (s === 'UPRIGHT' || s === 'UPRIGHT_CONFIRMED') return 'ok';
  if (s === 'TILTED_CONFIRMED' || s === 'ROTATING') return 'bad';
  return 'warn';
}

function exportExcel() {
  const d = document.getElementById('datePicker').value;
  window.location.href = '/api/v1/drums/export.xlsx' + (d ? '?date=' + encodeURIComponent(d) : '');
}

function exportAllExcel() {
  window.location.href = '/api/v1/drums/export.xlsx';
}

function exportCsv() {
  const d = document.getElementById('datePicker').value;
  window.location.href = '/api/v1/drums/export.csv' + (d ? '?date=' + encodeURIComponent(d) : '');
}

async function startCam() {
  const src = document.getElementById('camSrc').value.trim();
  const res = await fetch('/api/v1/drums/camera/start', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(src ? { source: src } : {})
  });
  if (!res.ok) {
    const e = await res.json().catch(() => ({}));
    alert(e.detail || 'Failed to start camera');
    return;
  }
  streamStarted = true;
  document.getElementById('liveImg').src = '/api/v1/drums/camera/stream?t=' + Date.now();
  refreshAll();
}

async function stopCam() {
  await fetch('/api/v1/drums/camera/stop', { method: 'POST' });
  streamStarted = false;
  document.getElementById('liveImg').src = '/api/v1/drums/camera/snapshot?t=' + Date.now();
  refreshAll();
}

async function refreshAll() {
  const d = document.getElementById('datePicker').value;
  const q = d ? '?date=' + encodeURIComponent(d) : '';
  const [st, an, ev] = await Promise.all([
    fetch('/api/v1/drums/status' + q).then(r => r.json()),
    fetch('/api/v1/drums/analytics' + q).then(r => r.json()),
    fetch('/api/v1/drums/events' + q).then(r => r.json()),
  ]);

  document.getElementById('heroTotal').textContent = st.total_daily_tilt_events;
  document.getElementById('heroDate').textContent = `${st.daily_summary.date} • DRUM_01 (${st.daily_summary.drum_01_count}) + DRUM_02 (${st.daily_summary.drum_02_count}) + DRUM_03 (${st.daily_summary.drum_03_count})`;

  document.getElementById('drumCards').innerHTML = st.drums.map(dr => `
    <div class="card" style="margin-bottom:0;">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>${dr.drum_id}</strong>
        <span class="pill ${statePillClass(dr.state)}">${dr.state}</span>
      </div>
      <div class="sub">${dr.display_name}</div>
      <div style="display:flex;gap:18px;margin-top:10px;">
        <div><div class="sub">Today</div><div style="font-size:24px;font-weight:800;">${dr.daily_count}</div></div>
        <div><div class="sub">Angle</div><div style="font-size:20px;font-weight:700;">${dr.angular_displacement_deg != null ? dr.angular_displacement_deg.toFixed(1) + '°' : '—'}</div></div>
        <div><div class="sub">Conf</div><div style="font-size:20px;font-weight:700;">${(dr.confidence * 100).toFixed(0)}%</div></div>
      </div>
      <div class="sub" style="margin-top:8px;">Tilt &ge; ${dr.tilt_threshold_deg}° &bull; Reset &le; ${dr.reset_threshold_deg}° &bull; ${dr.calibration_version}</div>
    </div>`).join('');

  const h = st.camera_health;
  document.getElementById('healthBar').innerHTML = `
    <span>Camera: <span class="pill ${h.connection_status==='ONLINE'?'ok':'warn'}">${h.connection_status}</span></span>
    <span>FPS: <strong>${st.runtime.fps}</strong></span>
    <span>Dropped: <strong>${h.dropped_frames}</strong></span>
    <span>Last Frame: <strong>${h.last_frame_timestamp ? h.last_frame_timestamp.slice(0,19).replace('T',' ') : 'None'}</strong></span>
    <span>Model: <span class="pill ${st.model.model_ready?'ok':'warn'}">${st.model.model_ready ? 'READY' : 'AWAITING CUSTOM WEIGHTS'}</span></span>`;
  document.getElementById('modelStatus').textContent = st.model.status_message;
  document.getElementById('liveMeta').innerHTML = `FPS: <strong>${st.runtime.fps}</strong> &bull; Status: <strong>${st.runtime.capturing ? 'LIVE' : 'IDLE'}</strong>${st.runtime.last_error ? ' &bull; ' + st.runtime.last_error : ''}`;

  const renderEventRow = (e, extra) => `
    <tr>
      <td>${e.event_confirmation_timestamp.slice(0,19).replace('T',' ')}</td>
      <td><strong>${e.drum_id}</strong></td>
      <td>${e.duration_s != null ? e.duration_s + 's' : 'Active'}</td>
      <td>${Number(e.maximum_angular_displacement).toFixed(1)}°</td>
      <td>${(e.confidence * 100).toFixed(0)}%</td>
      ${extra ? `<td>${e.calibration_version}</td><td>${e.model_version}</td><td>${e.evidence_image_path || '—'}</td>` : `<td><span class="pill ok">${e.event_status}</span></td>`}
    </tr>`;
  document.getElementById('recentEventsBody').innerHTML = ev.items.length
    ? ev.items.slice(0, 12).map(e => renderEventRow(e, false)).join('')
    : '<tr><td colspan="6" class="empty">No confirmed tilt events for this date yet.</td></tr>';
  document.getElementById('histEventsBody').innerHTML = ev.items.length
    ? ev.items.map(e => renderEventRow(e, true)).join('')
    : '<tr><td colspan="8" class="empty">No historical events found for this date.</td></tr>';

  document.getElementById('analyticsKpis').innerHTML = [
    ['Daily Total', an.daily.combined_count],
    ['Weekly Total (7d)', an.weekly_total],
    ['Monthly Total', an.monthly_total],
  ].map(([l, v]) => `<div class="card" style="margin-bottom:0;"><div class="sub">${l}</div><div style="font-size:28px;font-weight:800;">${v}</div></div>`).join('');

  const maxDrum = Math.max(1, ...an.drum_comparison.map(x => x.count));
  document.getElementById('drumCompBars').innerHTML = an.drum_comparison.map(x => `
    <div style="margin-bottom:10px;">
      <div style="display:flex;justify-content:space-between;font-size:13px;"><span>${x.drum_id}</span><strong>${x.count}</strong></div>
      <div style="background:#eaeef2;height:10px;border-radius:5px;overflow:hidden;"><div style="width:${Math.round((x.count/maxDrum)*100)}%;height:100%;background:#0969da;"></div></div>
    </div>`).join('');

  const maxH = Math.max(1, ...an.hourly_distribution.map(x => x.count));
  const bars = an.hourly_distribution.map((h, i) => {
    const bh = Math.round((h.count / maxH) * 90);
    const x = 14 + i * 22;
    return `<rect x="${x}" y="${105 - bh}" width="16" height="${bh}" fill="${h.count ? '#0969da' : '#eaeef2'}" rx="2" />` +
           (i % 3 === 0 ? `<text x="${x+8}" y="120" text-anchor="middle" font-size="9" fill="#59636e">${i}</text>` : '');
  }).join('');
  document.getElementById('hourlyChart').innerHTML = `<svg viewBox="0 0 555 128" style="width:100%;height:auto;background:#fafbfc;border:1px solid #d8dee4;border-radius:8px;">${bars}</svg>`;
}

function connectWs() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/api/v1/drums/ws`);
  const badge = document.getElementById('wsBadge');
  ws.onopen = () => { badge.textContent = 'WS LIVE'; badge.className = 'pill ok'; refreshAll(); };
  ws.onmessage = () => refreshAll();
  ws.onclose = () => { badge.textContent = 'WS RECONNECTING'; badge.className = 'pill warn'; setTimeout(connectWs, 3000); };
}

refreshAll();
connectWs();
</script>
</body>
</html>
"""
