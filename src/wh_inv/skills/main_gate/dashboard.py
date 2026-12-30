MAIN_GATE_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Main Gate Vehicle Counter — Cars &amp; Trucks</title>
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
    .tab-btn { background:transparent; border:none; border-radius:6px; padding:6px 13px; color:var(--muted); font-weight:600; font-size:12.5px; text-decoration:none; display:inline-flex; align-items:center; }
    .tab-btn.active { background:var(--card); color:var(--accent); box-shadow:0 1px 2px rgba(0,0,0,0.08); }
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px 18px; margin-bottom:16px; }
    .card h2 { margin:0 0 10px 0; font-size:15px; }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin-bottom:16px; }
    .two-col { display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:14px; }
    .hero-total {
      background:linear-gradient(135deg,#0969da,#1f6feb); color:#fff; border:none;
      display:flex; flex-direction:column; justify-content:center;
    }
    .hero-total .label { font-size:11px; text-transform:uppercase; opacity:.85; font-weight:700; letter-spacing:.04em; }
    .hero-total .val { font-size:40px; font-weight:800; line-height:1.08; margin:4px 0; }
    .hero-total .hint { font-size:12px; opacity:.85; }
    .kpi .label { font-size:11px; color:var(--muted); text-transform:uppercase; font-weight:700; }
    .kpi .val { font-size:28px; font-weight:800; margin-top:4px; }
    .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; border:1px solid var(--border); background:var(--subtle); }
    .pill.ok { background:var(--ok-soft); color:var(--ok); border-color:#4ac26b66; }
    .pill.warn { background:var(--warn-soft); color:var(--warn); border-color:#d4a72c66; }
    .pill.bad { background:var(--bad-soft); color:var(--bad); border-color:#ff818266; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); }
    th { background:var(--subtle); color:var(--muted); font-size:11px; text-transform:uppercase; }
    td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
    .hidden { display:none !important; }
    .empty { padding:22px; text-align:center; color:var(--muted); background:var(--subtle); border:1px dashed var(--border); border-radius:8px; font-size:13px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Main Gate Vehicle Counter</h1>
      <div class="sub">Cross-verified unified report &bull; Camera 49 &amp; Camera 51 supplement each other (no double-counting) &bull; Asia/Kolkata</div>
    </div>
    <div class="row">
      <div class="nav-tabs">
        <button id="tOverview" class="tab-btn active" onclick="showTab('overview')">Overview</button>
        <button id="tLive" class="tab-btn" onclick="showTab('live')">Live Gate CCTV</button>
        <button id="tAnalytics" class="tab-btn" onclick="showTab('analytics')">Analytics &amp; History</button>
      </div>
      <input type="date" id="datePicker" onchange="refreshAll()" />
      <button class="btn-primary" onclick="exportExcel()">Export Day (.xlsx)</button>
      <button onclick="exportAllExcel()">Export All Dates (.xlsx)</button>
      <button onclick="exportCsv()">Export CSV</button>
      <a class="tab-btn" href="/drums">Drum Tilt Counter</a>
      <a class="tab-btn" href="/">&larr; Main Console</a>
    </div>
  </header>

  <section id="paneOverview">
    <div class="grid">
      <div class="card hero-total" style="margin-bottom:0;">
        <div class="label">TOTAL VEHICLES</div>
        <div class="val" id="heroTotal">0</div>
        <div class="hint" id="heroDate">Selected date</div>
      </div>
      <div class="card kpi" style="margin-bottom:0;">
        <div class="label">Cars Counted</div>
        <div class="val" id="kpiCars" style="color:var(--ok);">0</div>
        <div class="sub">Class 0 (car)</div>
      </div>
      <div class="card kpi" style="margin-bottom:0;">
        <div class="label">Trucks Counted</div>
        <div class="val" id="kpiTrucks" style="color:var(--accent);">0</div>
        <div class="sub">Class 1 (truck)</div>
      </div>
      <div class="card kpi" style="margin-bottom:0;">
        <div class="label">Leaving (OUT) / Entering (IN)</div>
        <div class="val" id="kpiDir">0 / 0</div>
        <div class="sub">Line crossings</div>
      </div>
      <div class="card kpi" style="margin-bottom:0;">
        <div class="label">Cross-Cam Verified</div>
        <div class="val" id="kpiVerified">0 / 0</div>
        <div class="sub">Both cams / single cam</div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <h2>Hourly Vehicle Flow (Cars &amp; Trucks)</h2>
        <div id="hourlyChart"></div>
      </div>
      <div class="card">
        <h2>Daily Totals (Last 14 Active Days)</h2>
        <div id="dailyChart"></div>
      </div>
    </div>

    <div class="card">
      <h2>Model &amp; Camera Status</h2>
      <div class="row" id="modelStatus" style="gap:16px;font-size:13px;"></div>
    </div>

    <div class="card">
      <h2>Recent Verified Vehicle Events</h2>
      <table>
        <thead><tr><th>First Seen (IST)</th><th>Verified At (IST)</th><th>Vehicle</th><th>Direction</th><th>Verification</th><th class="num">Confidence</th></tr></thead>
        <tbody id="recentEventsBody"></tbody>
      </table>
    </div>
  </section>

  <section id="paneLive" class="hidden">
    <div class="card">
      <h2>Live Gate CCTV — YOLO Vehicle Counting (models/vehicle_gate/best.pt)</h2>
      <div class="sub" style="margin-bottom:12px;">Streams load only while this tab is open. Start either camera to run live detection and counting. Yellow gate lines are calibrated in config/main_gate.yaml; corrupted decoder frames are skipped automatically.</div>
      <div class="two-col" id="camGrid"></div>
    </div>
  </section>

  <section id="paneAnalytics" class="hidden">
    <div class="grid" id="analyticsKpis"></div>
    <div class="card">
      <h2>Historical Verified Vehicle Log</h2>
      <table>
        <thead><tr><th>Date</th><th>First Seen (IST)</th><th>Verified At (IST)</th><th>Vehicle</th><th>Direction</th><th>Verification</th><th class="num">Confidence</th></tr></thead>
        <tbody id="histEventsBody"></tbody>
      </table>
    </div>
  </section>

<script>
const camStreams = new Set();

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
  refreshAll();
}

function exportExcel() {
  const d = document.getElementById('datePicker').value;
  window.location.href = '/api/v1/gate/export.xlsx' + (d ? '?date=' + encodeURIComponent(d) : '');
}
function exportAllExcel() {
  window.location.href = '/api/v1/gate/export.xlsx';
}
function exportCsv() {
  const d = document.getElementById('datePicker').value;
  window.location.href = '/api/v1/gate/export.csv' + (d ? '?date=' + encodeURIComponent(d) : '');
}

async function startCam(camId) {
  const inp = document.getElementById('src_' + camId);
  const src = inp ? inp.value.trim() : '';
  const res = await fetch('/api/v1/gate/cameras/' + camId + '/start', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(src ? { source: src } : {})
  });
  if (!res.ok) {
    const e = await res.json().catch(() => ({}));
    alert(e.detail || 'Failed to start camera');
    return;
  }
  camStreams.delete(camId);
  refreshAll();
}

async function stopCam(camId) {
  await fetch('/api/v1/gate/cameras/' + camId + '/stop', { method: 'POST' });
  camStreams.delete(camId);
  refreshAll();
}

function renderCameras(cams) {
  const grid = document.getElementById('camGrid');
  if (!grid.dataset.ready) {
    grid.innerHTML = cams.map(c => `
      <div class="card" style="background:var(--subtle);margin-bottom:0;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <strong>${c.display_name}</strong>
          <span class="pill" id="gb_${c.camera_id}">OFFLINE</span>
        </div>
        <img id="gi_${c.camera_id}" src="/api/v1/gate/cameras/${c.camera_id}/snapshot" alt="${c.camera_id}"
             style="width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:8px;border:1px solid var(--border);background:#eaeef2;" />
        <div class="sub" id="gm_${c.camera_id}" style="margin:6px 0;">FPS: 0 &bull; Frames: 0</div>
        <div class="row">
          <input type="text" id="src_${c.camera_id}" placeholder="Leave blank for ${c.env_key} from .env" style="flex:1;" />
          <button class="btn-primary" onclick="startCam('${c.camera_id}')">Start</button>
          <button onclick="stopCam('${c.camera_id}')">Stop</button>
        </div>
      </div>`).join('');
    grid.dataset.ready = '1';
  }
  const liveVisible = !document.getElementById('paneLive').classList.contains('hidden');
  cams.forEach(c => {
    const b = document.getElementById('gb_' + c.camera_id);
    const m = document.getElementById('gm_' + c.camera_id);
    const img = document.getElementById('gi_' + c.camera_id);
    if (b) {
      b.textContent = c.capturing ? 'LIVE' : 'IDLE';
      b.className = 'pill ' + (c.capturing ? 'ok' : 'warn');
    }
    if (m) {
      const ln = c.line ? ` &bull; Gate (${c.line.a[0]},${c.line.a[1]})&rarr;(${c.line.b[0]},${c.line.b[1]})` : '';
      m.innerHTML = `FPS: <strong>${c.fps}</strong> &bull; Counted frames: <strong>${c.frames_captured}</strong> &bull; Corrupt skipped: <strong>${c.corrupt_frames ?? 0}</strong>${ln}` + (c.last_error ? ` &bull; <span style="color:var(--bad);">${c.last_error}</span>` : '');
    }
    if (liveVisible && img) {
      if (c.capturing && !camStreams.has(c.camera_id)) {
        img.src = '/api/v1/gate/cameras/' + c.camera_id + '/stream?t=' + Date.now();
        camStreams.add(c.camera_id);
      } else if (!c.capturing) {
        img.src = '/api/v1/gate/cameras/' + c.camera_id + '/snapshot?t=' + Date.now();
        camStreams.delete(c.camera_id);
      }
    }
  });
}

function fmtIST(iso) {
  return (iso || '').slice(0, 19).replace('T', ' ');
}

async function refreshAll() {
  const d = document.getElementById('datePicker').value;
  const q = d ? '?date=' + encodeURIComponent(d) : '';
  const [st, an, ev] = await Promise.all([
    fetch('/api/v1/gate/status' + q).then(r => r.json()),
    fetch('/api/v1/gate/analytics' + q).then(r => r.json()),
    fetch('/api/v1/gate/events' + q).then(r => r.json()),
  ]);

  const ds = st.daily_summary;
  document.getElementById('heroTotal').textContent = ds.total;
  document.getElementById('heroDate').textContent = `${ds.date} • Cars (${ds.cars}) + Trucks (${ds.trucks})`;
  document.getElementById('kpiCars').textContent = ds.cars;
  document.getElementById('kpiTrucks').textContent = ds.trucks;
  document.getElementById('kpiDir').textContent = `${ds.out_count} / ${ds.in_count}`;
  document.getElementById('kpiVerified').textContent = `${ds.verified_both_count} / ${ds.single_cam_count}`;

  const mdl = st.model;
  document.getElementById('modelStatus').innerHTML =
    `<span>Model: <span class="pill ${mdl.weights_exists ? 'ok' : 'bad'}">${mdl.weights_exists ? 'READY' : 'MISSING'}</span></span>` +
    `<span>Weights: <code>${mdl.weights_path}</code></span>` +
    st.cameras.map(c => `<span>${c.display_name}: <span class="pill ${c.capturing ? 'ok' : 'warn'}">${c.capturing ? 'LIVE' : 'IDLE'}</span></span>`).join('');

  renderCameras(st.cameras);

  const maxH = Math.max(1, ...an.hourly_distribution.map(x => x.count));
  const hBars = an.hourly_distribution.map((h, i) => {
    const bh = Math.round((h.count / maxH) * 90);
    const x = 14 + i * 22;
    return `<rect x="${x}" y="${105 - bh}" width="16" height="${bh}" fill="${h.count ? '#0969da' : '#eaeef2'}" rx="2"><title>${i}:00 | Cars: ${h.cars} | Trucks: ${h.trucks}</title></rect>` +
           (i % 3 === 0 ? `<text x="${x+8}" y="120" text-anchor="middle" font-size="9" fill="#59636e">${i}</text>` : '');
  }).join('');
  document.getElementById('hourlyChart').innerHTML = `<svg viewBox="0 0 555 128" style="width:100%;height:auto;background:#fafbfc;border:1px solid #d8dee4;border-radius:8px;">${hBars}</svg>`;

  const hist = an.daily_history;
  if (!hist.length) {
    document.getElementById('dailyChart').innerHTML = '<div class="empty">No vehicle events recorded yet.</div>';
  } else {
    const maxD = Math.max(1, ...hist.map(x => x.total));
    const slotW = 520 / Math.max(1, hist.length);
    const dBars = hist.map((x, i) => {
      const bw = Math.min(28, Math.max(8, slotW - 10));
      const cx = 18 + i * slotW + slotW / 2;
      const bh = Math.round((x.total / maxD) * 90);
      return `<rect x="${cx - bw/2}" y="${105 - bh}" width="${bw}" height="${bh}" fill="#1a7f37" rx="3"><title>${x.date} | Cars: ${x.cars} | Trucks: ${x.trucks} | Total: ${x.total}</title></rect>` +
             `<text x="${cx}" y="120" text-anchor="middle" font-size="9" fill="#59636e">${x.date.slice(5)}</text>`;
    }).join('');
    document.getElementById('dailyChart').innerHTML = `<svg viewBox="0 0 555 128" style="width:100%;height:auto;background:#fafbfc;border:1px solid #d8dee4;border-radius:8px;">${dBars}</svg>`;
  }

  document.getElementById('analyticsKpis').innerHTML = [
    ['Daily Total', an.daily.total],
    ['Weekly Total (7d)', an.weekly_total],
    ['Monthly Total', an.monthly_total],
  ].map(([l, v]) => `<div class="card kpi" style="margin-bottom:0;"><div class="label">${l}</div><div class="val">${v}</div></div>`).join('');

  const badgeFor = (st) => {
    if (st === 'VERIFIED_BOTH') return '<span class="pill ok">VERIFIED (BOTH CAMS)</span>';
    if (st === 'SINGLE_CAM_49') return '<span class="pill warn">SINGLE CAM (49)</span>';
    return '<span class="pill warn">SINGLE CAM (51)</span>';
  };

  document.getElementById('recentEventsBody').innerHTML = ev.items.length
    ? ev.items.slice(0, 15).map(e => `
      <tr>
        <td>${fmtIST(e.first_seen_iso)}</td>
        <td>${fmtIST(e.last_seen_iso)}</td>
        <td><span class="pill ${e.vehicle_class === 'car' ? 'ok' : 'warn'}">${e.vehicle_class.toUpperCase()}</span></td>
        <td>${e.direction}</td>
        <td>${badgeFor(e.verification_status)}</td>
        <td class="num">${(e.confidence * 100).toFixed(0)}%</td>
      </tr>`).join('')
    : '<tr><td colspan="6" class="empty">No verified vehicle events recorded for this date yet.</td></tr>';

  document.getElementById('histEventsBody').innerHTML = ev.items.length
    ? ev.items.map(e => `
      <tr>
        <td>${e.event_date}</td>
        <td>${fmtIST(e.first_seen_iso)}</td>
        <td>${fmtIST(e.last_seen_iso)}</td>
        <td><span class="pill ${e.vehicle_class === 'car' ? 'ok' : 'warn'}">${e.vehicle_class.toUpperCase()}</span></td>
        <td>${e.direction}</td>
        <td>${badgeFor(e.verification_status)}</td>
        <td class="num">${(e.confidence * 100).toFixed(0)}%</td>
      </tr>`).join('')
    : '<tr><td colspan="7" class="empty">No historical verified vehicle events found for this date.</td></tr>';
}

refreshAll();
setInterval(refreshAll, 5000);
</script>
</body>
</html>
"""
