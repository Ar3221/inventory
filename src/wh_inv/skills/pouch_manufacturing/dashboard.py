"""Light-themed Pouch Manufacturing Counter Dashboard (CONE 2 & CONE 3)."""

POUCH_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Pouch Manufacturing Counter — CONE 2 &amp; CONE 3</title>
  <style>
    :root { --bg:#f4f6f9; --card:#fff; --subtle:#f6f8fa; --border:#d8dee4; --text:#1f2328; --muted:#59636e; --ok:#1a7f37; --accent:#0969da; }
    * { box-sizing:border-box; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
    body { margin:0; padding:20px 24px; background:var(--bg); color:var(--text); }
    header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 18px; margin-bottom:16px; }
    h1 { margin:0; font-size:19px; } .sub { color:var(--muted); font-size:12.5px; margin-top:3px; }
    .row { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
    button, input[type="date"], input[type="text"] { background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:7px; padding:7px 12px; font-size:12.5px; }
    button { cursor:pointer; font-weight:600; } button:hover { border-color:var(--accent); color:var(--accent); }
    .btn-primary { background:var(--ok); color:#fff; border-color:var(--ok); }
    .nav-tabs { display:inline-flex; background:var(--subtle); border:1px solid var(--border); border-radius:8px; padding:3px; gap:2px; }
    .tab-btn { background:transparent; border:none; border-radius:6px; padding:6px 13px; color:var(--muted); text-decoration:none; font-size:12.5px; font-weight:600; }
    .tab-btn.active { background:var(--card); color:var(--accent); box-shadow:0 1px 2px rgba(0,0,0,0.08); }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:12px; margin-bottom:16px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px 18px; margin-bottom:16px; }
    .hero { background:linear-gradient(135deg,#1a7f37,#2da44e); color:#fff; border:none; }
    .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; border:1px solid var(--border); background:var(--subtle); }
    .pill.ok { background:#dafbe1; color:var(--ok); border-color:#4ac26b66; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); }
    th { background:var(--subtle); color:var(--muted); font-size:11px; text-transform:uppercase; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Pouch Manufacturing Counter</h1>
      <div class="sub">PRAMA CONE 2 (Ch 201) &amp; CONE 3 (Ch 701) &bull; Timezone: Asia/Kolkata</div>
    </div>
    <div class="row">
      <div class="nav-tabs">
        <a class="tab-btn" href="/">Main Console</a>
        <a class="tab-btn" href="/drums">Drum Tilt Counter</a>
        <a class="tab-btn active" href="/pouches">Pouch Manufacturing</a>
      </div>
      <input type="date" id="datePicker" onchange="refreshAll()" />
      <button class="btn-primary" onclick="exportExcel()">Export Excel (.xlsx)</button>
      <button onclick="exportCsv()">Export CSV</button>
    </div>
  </header>

  <div class="grid">
    <div class="card hero" style="margin-bottom:0;">
      <div style="font-size:11.5px;text-transform:uppercase;font-weight:700;opacity:.9;">TOTAL_DAILY_POUCHES</div>
      <div id="heroTotal" style="font-size:44px;font-weight:800;margin:4px 0;">0</div>
      <div id="heroDate" style="font-size:12px;opacity:.9;">CONE_2 + CONE_3</div>
    </div>
    <div id="camCards" style="display:contents;"></div>
  </div>

  <div class="card">
    <h2 style="margin:0 0 10px;font-size:15px;">Live Chute Feeds (Orange = ROI, Red = Counting Line, Green = Detected Pouch)</h2>
    <div class="grid" id="feedsGrid" style="margin-bottom:0;"></div>
  </div>

  <div class="card">
    <h2 style="margin:0 0 10px;font-size:15px;">Hourly Pouch Output (Asia/Kolkata)</h2>
    <div id="hourlyChart"></div>
  </div>

  <div class="card">
    <h2 style="margin:0 0 10px;font-size:15px;">Recent Pouch Count Log</h2>
    <table><thead><tr><th>Time (IST)</th><th>Camera</th><th>Quantity</th><th>Method</th></tr></thead><tbody id="eventsBody"></tbody></table>
  </div>

<script>
const liveStreams = new Set();
function todayIST() {
  const p = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).formatToParts(new Date());
  return `${p.find(x=>x.type==='year').value}-${p.find(x=>x.type==='month').value}-${p.find(x=>x.type==='day').value}`;
}
document.getElementById('datePicker').value = todayIST();
function exportExcel() { const d = document.getElementById('datePicker').value; location.href = '/api/v1/pouches/export.xlsx' + (d ? '?date=' + d : ''); }
function exportCsv() { const d = document.getElementById('datePicker').value; location.href = '/api/v1/pouches/export.csv' + (d ? '?date=' + d : ''); }
async function startCam(id) {
  const res = await fetch('/api/v1/pouches/camera/' + id + '/start', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
  if (!res.ok) { const e = await res.json().catch(()=>({})); alert(e.detail || 'Failed'); return; }
  liveStreams.delete(id); refreshAll();
}
async function stopCam(id) { await fetch('/api/v1/pouches/camera/' + id + '/stop', { method: 'POST' }); liveStreams.delete(id); refreshAll(); }
async function refreshAll() {
  const d = document.getElementById('datePicker').value;
  const q = d ? '?date=' + d : '';
  const [st, an, ev] = await Promise.all([
    fetch('/api/v1/pouches/status' + q).then(r => r.json()),
    fetch('/api/v1/pouches/analytics' + q).then(r => r.json()),
    fetch('/api/v1/pouches/events' + q).then(r => r.json()),
  ]);
  document.getElementById('heroTotal').textContent = st.total_daily_pouches;
  document.getElementById('heroDate').textContent = `${st.daily_summary.date} • CONE_2 (${st.daily_summary.cone_2_count}) + CONE_3 (${st.daily_summary.cone_3_count})`;
  document.getElementById('camCards').innerHTML = st.cameras.map(c => `
    <div class="card" style="margin-bottom:0;">
      <div style="display:flex;justify-content:space-between;align-items:center;"><strong>${c.camera_id}</strong><span class="pill ${c.capturing?'ok':''}">${c.capturing?'LIVE':'IDLE'}</span></div>
      <div class="sub">${c.display_name}</div>
      <div style="font-size:32px;font-weight:800;margin:8px 0;">${c.daily_count}</div>
      <div class="sub">FPS: ${c.fps} ${c.last_error ? '• ' + c.last_error : ''}</div>
    </div>`).join('');
  const fg = document.getElementById('feedsGrid');
  if (!fg.dataset.init) {
    fg.innerHTML = st.cameras.map(c => `
      <div class="card" style="background:var(--subtle);margin-bottom:0;">
        <div style="display:flex;justify-content:space-between;margin-bottom:6px;"><strong>${c.camera_id} (Ch ${c.nvr_channel})</strong>
          <div class="row"><button class="btn-primary" onclick="startCam('${c.camera_id}')">Start</button><button onclick="stopCam('${c.camera_id}')">Stop</button></div>
        </div>
        <img id="pimg_${c.camera_id}" src="/api/v1/pouches/camera/${c.camera_id}/snapshot" style="width:100%;aspect-ratio:16/9;object-fit:contain;background:#181e26;border-radius:8px;" />
      </div>`).join('');
    fg.dataset.init = '1';
  }
  st.cameras.forEach(c => {
    const img = document.getElementById('pimg_' + c.camera_id);
    if (!img) return;
    if (c.capturing && !liveStreams.has(c.camera_id)) { img.src = '/api/v1/pouches/camera/' + c.camera_id + '/stream?t=' + Date.now(); liveStreams.add(c.camera_id); }
    else if (!c.capturing) { img.src = '/api/v1/pouches/camera/' + c.camera_id + '/snapshot?t=' + Date.now(); liveStreams.delete(c.camera_id); }
  });
  const maxH = Math.max(1, ...an.hourly_distribution.map(x => x.count));
  const bars = an.hourly_distribution.map((h, i) => {
    const bh = Math.round((h.count / maxH) * 90), x = 14 + i * 22;
    return `<rect x="${x}" y="${105-bh}" width="16" height="${bh}" fill="${h.count?'#1a7f37':'#eaeef2'}" rx="2" />` + (i%3===0?`<text x="${x+8}" y="120" text-anchor="middle" font-size="9" fill="#59636e">${i}</text>`:'');
  }).join('');
  document.getElementById('hourlyChart').innerHTML = `<svg viewBox="0 0 555 128" style="width:100%;height:auto;background:#fafbfc;border:1px solid #d8dee4;border-radius:8px;">${bars}</svg>`;
  document.getElementById('eventsBody').innerHTML = ev.items.length ? ev.items.slice(0, 40).map(e => `
    <tr><td>${e.detected_at.slice(0,19).replace('T',' ')}</td><td><strong>${e.camera_id}</strong></td><td>+${e.quantity}</td><td>${e.method}</td></tr>`).join('')
    : '<tr><td colspan="4" class="sub" style="text-align:center;">No pouches counted yet for this date.</td></tr>';
}
refreshAll();
setInterval(refreshAll, 3000);
</script>
</body>
</html>
"""
