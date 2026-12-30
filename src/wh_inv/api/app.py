"""FastAPI backend, WebSocket stream, Prometheus metrics, and local dashboard."""

from __future__ import annotations

import io
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from prometheus_client import CollectorRegistry, Gauge, generate_latest
from pydantic import BaseModel, Field

from wh_inv.contracts import (
    CameraStatus,
    DiscrepancyStatus,
    WarehouseConfig,
    utc_now,
)
from wh_inv.db import InventoryStore
from wh_inv.ingestion import CameraManager
from wh_inv.pipeline import WarehousePipeline


class LedgerCorrectionRequest(BaseModel):
    corrects_entry_id: UUID | None = None
    zone_id: str
    delta_qty: int = Field(..., description="Non-zero stock delta appended to ledger.")
    reason_code: str = "PHYSICAL_AUDIT_ADJUSTMENT"
    rationale: str = Field(..., min_length=3)
    evidence_refs: list[str] = Field(default_factory=list)


class DiscrepancyResolveRequest(BaseModel):
    status: DiscrepancyStatus = DiscrepancyStatus.RESOLVED_NO_CHANGE
    note: str = Field(..., min_length=3)
    actor: str = "OPERATOR"


class CameraStatusUpdateRequest(BaseModel):
    status: CameraStatus


class CameraStartRequest(BaseModel):
    source: str | int | None = Field(
        default=None,
        description="Webcam index (e.g. '0'), RTSP URL (rtsp://...), or local video file path.",
    )


class BaselineRunRequest(BaseModel):
    auto_commit_eligible: bool = True


_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Autonomous Warehouse Inventory System — Business Analytics</title>
  <style>
    :root {
      --bg:#f4f6f9; --card:#ffffff; --subtle:#f6f8fa; --border:#d8dee4;
      --text:#1f2328; --muted:#59636e; --ok:#1a7f37; --ok-soft:#dafbe1;
      --warn:#9a6700; --warn-soft:#fff8c5; --bad:#cf222e; --bad-soft:#ffebe9;
      --accent:#0969da; --accent-soft:#ddf4ff; --indigo:#6639ba;
    }
    * { box-sizing:border-box; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
    body { margin:0; padding:22px 26px; background:var(--bg); color:var(--text); }
    header {
      display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:14px;
      background:var(--card); border:1px solid var(--border); border-radius:12px;
      padding:14px 18px; margin-bottom:18px; box-shadow:0 1px 3px rgba(31,35,40,0.05);
    }
    .brand h1 { margin:0; font-size:19px; letter-spacing:-0.01em; }
    .sub { color:var(--muted); font-size:12.5px; margin-top:3px; }
    .header-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
    .nav-tabs { display:inline-flex; background:var(--subtle); border:1px solid var(--border); border-radius:8px; padding:3px; gap:2px; }
    .tab-btn {
      background:transparent; border:none; border-radius:6px; padding:6px 13px;
      font-size:13px; font-weight:600; color:var(--muted); cursor:pointer;
    }
    .tab-btn.active { background:var(--card); color:var(--accent); box-shadow:0 1px 2px rgba(31,35,40,0.08); }
    .tab-btn:hover:not(.active) { color:var(--text); }
    button {
      background:var(--card); color:var(--text); border:1px solid var(--border);
      border-radius:7px; padding:7px 13px; cursor:pointer; font-weight:600; font-size:12.5px;
    }
    button:hover { border-color:var(--accent); color:var(--accent); }
    .btn-primary { background:var(--ok); color:#ffffff; border-color:var(--ok); }
    .btn-primary:hover { background:#166c2f; border-color:#166c2f; color:#ffffff; }
    .badge { padding:5px 10px; border-radius:999px; font-size:11.5px; font-weight:700; background:var(--accent-soft); color:var(--accent); border:1px solid #54aeff66; }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:12px; margin-bottom:16px; }
    .kpi-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:12px; margin-bottom:16px; }
    .card {
      background:var(--card); border:1px solid var(--border); border-radius:12px;
      padding:16px 18px; box-shadow:0 1px 3px rgba(31,35,40,0.04);
    }
    .card h2 { margin:0 0 12px 0; font-size:15px; letter-spacing:-0.01em; }
    .card-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px; margin-bottom:12px; }
    .card-head h2 { margin:0; }
    .kpi { padding:14px 16px; border-left:3px solid var(--border); }
    .kpi.accent { border-left-color:var(--accent); }
    .kpi.ok { border-left-color:var(--ok); }
    .kpi.bad { border-left-color:var(--bad); }
    .kpi.indigo { border-left-color:var(--indigo); }
    .kpi.warn { border-left-color:var(--warn); }
    .metric .label { font-size:11px; color:var(--muted); text-transform:uppercase; font-weight:600; letter-spacing:0.03em; }
    .metric .val { font-size:24px; font-weight:800; margin-top:4px; line-height:1.15; }
    .metric .hint { font-size:11.5px; color:var(--muted); margin-top:4px; }
    .metrics { display:flex; gap:18px; margin-top:10px; }
    .ok { color:var(--ok); } .warn { color:var(--warn); } .bad { color:var(--bad); } .accent { color:var(--accent); }
    .seg-group { display:inline-flex; background:var(--subtle); border:1px solid var(--border); border-radius:7px; padding:2px; }
    .seg-btn { background:transparent; border:none; border-radius:5px; padding:5px 12px; font-size:12px; font-weight:600; color:var(--muted); cursor:pointer; }
    .seg-btn.active { background:var(--accent); color:#ffffff; }
    .chart-legend { display:flex; flex-wrap:wrap; gap:14px; font-size:12px; color:var(--muted); margin-top:8px; align-items:center; }
    .legend-dot { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:5px; vertical-align:middle; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); }
    th { color:var(--muted); font-weight:700; font-size:11px; text-transform:uppercase; letter-spacing:0.02em; background:var(--subtle); }
    td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
    .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; border:1px solid var(--border); background:var(--subtle); }
    .pill.ok { background:var(--ok-soft); border-color:#4ac26b66; color:var(--ok); }
    .pill.warn { background:var(--warn-soft); border-color:#d4a72c66; color:var(--warn); }
    .pill.bad { background:var(--bad-soft); border-color:#ff818266; color:var(--bad); }
    .section { margin-bottom:16px; }
    .two-col { display:grid; grid-template-columns:repeat(auto-fit,minmax(310px,1fr)); gap:14px; margin-bottom:16px; }
    .hidden { display:none !important; }
    .scroll-table { max-height:280px; overflow-y:auto; border:1px solid var(--border); border-radius:8px; }
    .scroll-table table thead th { position:sticky; top:0; z-index:1; }
    .empty-box { padding:28px; text-align:center; color:var(--muted); background:var(--subtle); border:1px dashed var(--border); border-radius:8px; font-size:13px; }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <h1>Warehouse Inventory Business Analytics</h1>
      <div class="sub">Autonomous CCTV-verified ledger &bull; Confirmed vs. observed telemetry &bull; Export-ready reporting</div>
    </div>
    <div class="header-actions">
      <div class="nav-tabs" role="tablist" aria-label="Dashboard views">
        <button id="tabAnalytics" class="tab-btn active" onclick="switchView('analytics')">Analytics Dashboard</button>
        <button id="tabCameras" class="tab-btn" onclick="switchView('cameras')">Live Cameras</button>
        <a class="tab-btn" href="/drums" style="text-decoration:none;display:inline-flex;align-items:center;">Drum Tilt Counter</a>
        <a class="tab-btn" href="/main-gate" style="text-decoration:none;display:inline-flex;align-items:center;">Main Gate</a>
        <a class="tab-btn" href="/pouches" style="text-decoration:none;display:inline-flex;align-items:center;">Pouch Manufacturing</a>
      </div>
      <button class="btn-primary" onclick="exportExcel()">Export Excel (.xlsx)</button>
      <button onclick="refresh()">Refresh</button>
      <span class="badge" id="statusBadge">ONLINE</span>
    </div>
  </header>

  <!-- VIEW 1: BUSINESS ANALYTICS DASHBOARD (DEFAULT FRONT PAGE) -->
  <main id="viewAnalytics">
    <div class="kpi-grid" id="analyticsKpis"></div>

    <div class="section card">
      <div class="card-head">
        <div>
          <h2>Stock Added vs. Removed</h2>
          <div class="sub">Excludes internal zone transfers so warehouse totals are never double-counted.</div>
        </div>
        <div class="seg-group" role="group" aria-label="Time granularity">
          <button id="gran_day" class="seg-btn active" onclick="setGranularity('day')">Day</button>
          <button id="gran_month" class="seg-btn" onclick="setGranularity('month')">Month</button>
          <button id="gran_year" class="seg-btn" onclick="setGranularity('year')">Year</button>
        </div>
      </div>
      <div id="flowChart"></div>
      <div class="chart-legend">
        <span><span class="legend-dot" style="background:#1a7f37;"></span>Stock Added (Inbound / Baseline / +Corr)</span>
        <span><span class="legend-dot" style="background:#cf222e;"></span>Stock Removed (Outbound / -Corr)</span>
        <span><span class="legend-dot" style="background:#0969da;"></span>Net Flow = Added &minus; Removed</span>
      </div>
      <div class="scroll-table" style="margin-top:14px;">
        <table>
          <thead>
            <tr>
              <th>Period</th>
              <th class="num">Added</th>
              <th class="num">Removed</th>
              <th class="num">Net Change</th>
              <th class="num">Internal Transfers</th>
            </tr>
          </thead>
          <tbody id="flowTableBody"></tbody>
        </table>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <h2>Confirmed vs. Observed by Zone</h2>
        <div id="zoneBars"></div>
      </div>
      <div class="card">
        <h2>Cumulative Stock Timeline</h2>
        <div id="timelineChart"></div>
      </div>
      <div class="card">
        <h2>Movement Mix &amp; Quality</h2>
        <div id="movementMix"></div>
      </div>
      <div class="card">
        <h2>Open Discrepancies by Type</h2>
        <div id="discBars"></div>
      </div>
    </div>

    <div class="section card">
      <h2>Zone Inventory Overview</h2>
      <div class="grid" id="zonesGrid" style="margin-bottom:0;"></div>
    </div>

    <div class="section card">
      <h2>Recent Movement Events</h2>
      <div class="scroll-table">
        <table><thead><tr><th>State</th><th>Type</th><th>Path</th><th class="num">Score</th><th>Rationale</th><th>Time</th></tr></thead><tbody id="eventsBody"></tbody></table>
      </div>
    </div>

    <div class="section card">
      <h2>Append-Only Inventory Ledger</h2>
      <div class="scroll-table">
        <table><thead><tr><th>Seq</th><th>Zone</th><th>Type</th><th class="num">Delta</th><th class="num">Evidence</th><th>Rationale</th><th>Committed</th></tr></thead><tbody id="ledgerBody"></tbody></table>
      </div>
    </div>
  </main>

  <!-- VIEW 2: PER-CAMERA WORKSPACE (SWITCHER + LIVE FEED / ANALYTICS TABS) -->
  <section id="viewCameras" class="hidden">
    <div class="section card">
      <div class="card-head">
        <div>
          <h2>Camera Workspace</h2>
          <div class="sub">Select a single camera to inspect its live feed or its own dedicated analytics.</div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <select id="cameraSelect" onchange="selectCamera(this.value)"
                  style="padding:7px 10px;border:1px solid var(--border);border-radius:7px;background:var(--card);color:var(--text);font-size:12.5px;font-weight:600;"></select>
          <button onclick="switchView('analytics')">&larr; Back to Overview</button>
        </div>
      </div>
      <div id="cameraPills" style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px;"></div>

      <div class="card" style="background:var(--subtle);padding:14px 16px;">
        <div class="card-head" style="margin-bottom:10px;">
          <div>
            <strong id="selCamTitle" style="font-size:15px;">Select a camera</strong>
            <div class="sub" id="selCamSub"></div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            <span class="pill" id="selCamBadge">IDLE</span>
            <div class="seg-group" role="tablist" aria-label="Camera view">
              <button id="camSubTabFeed" class="seg-btn active" onclick="switchCamSubTab('feed')">Live Feed</button>
              <button id="camSubTabAnalytics" class="seg-btn" onclick="switchCamSubTab('analytics')">Camera Analytics</button>
            </div>
          </div>
        </div>

        <!-- Sub-tab 1: Live Feed -->
        <div id="camFeedPane">
          <img id="selCamImg" src="" alt="Camera Feed"
               style="width:100%;max-height:460px;object-fit:contain;border-radius:8px;border:1px solid var(--border);background:#eaeef2;display:block;" />
          <div class="sub" id="selCamMeta" style="margin:8px 0;">FPS: 0 &bull; Frames: 0</div>
          <div style="display:flex;flex-wrap:wrap;gap:8px;">
            <input id="selCamSrc" placeholder="Using .env RTSP URL (leave blank) or paste 0 / rtsp://... / video.mp4"
                   style="flex:1;min-width:220px;background:#ffffff;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px 10px;font-size:12.5px;" />
            <button class="btn-primary" onclick="startSelectedCam()">Start</button>
            <button onclick="stopSelectedCam()">Stop</button>
          </div>
        </div>

        <!-- Sub-tab 2: Per-Camera Analytics -->
        <div id="camAnalyticsPane" class="hidden">
          <div class="kpi-grid" id="selCamKpis"></div>
          <div class="two-col">
            <div class="card">
              <h2 style="font-size:13px;color:var(--muted);text-transform:uppercase;">Assigned Zone Counts</h2>
              <div id="selCamZones"></div>
            </div>
            <div class="card">
              <h2 style="font-size:13px;color:var(--muted);text-transform:uppercase;">Movement Breakdown</h2>
              <div id="selCamMovements"></div>
            </div>
          </div>
          <div class="two-col" style="margin-bottom:0;">
            <div class="card">
              <h2 style="font-size:13px;color:var(--muted);text-transform:uppercase;">Open Discrepancies (This Camera)</h2>
              <div id="selCamDiscs"></div>
            </div>
            <div class="card">
              <h2 style="font-size:13px;color:var(--muted);text-transform:uppercase;">Recent Events (This Camera)</h2>
              <div class="scroll-table">
                <table>
                  <thead><tr><th>State</th><th>Type</th><th>Score</th><th>Rationale</th></tr></thead>
                  <tbody id="selCamEventsBody"></tbody>
                </table>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>

<script>
let activeView = 'analytics';
let activeGranularity = 'day';
let lastAnalytics = null;
const camStreamsRendered = new Set();

function switchView(view) {
  activeView = view;
  const isCam = view === 'cameras';
  document.getElementById('viewAnalytics').classList.toggle('hidden', isCam);
  document.getElementById('viewCameras').classList.toggle('hidden', !isCam);
  document.getElementById('tabAnalytics').classList.toggle('active', !isCam);
  document.getElementById('tabCameras').classList.toggle('active', isCam);
  if (isCam) {
    loadCameras();
  }
}

function exportExcel() {
  window.location.href = '/api/v1/analytics/export.xlsx';
}

function setGranularity(gran) {
  activeGranularity = gran;
  ['day', 'month', 'year'].forEach(g => {
    document.getElementById('gran_' + g).classList.toggle('active', g === gran);
  });
  if (lastAnalytics && lastAnalytics.flow_by_period) {
    renderFlowChart(lastAnalytics.flow_by_period);
  }
}

function fmtSigned(n) {
  return (n > 0 ? '+' : '') + n;
}

function renderFlowChart(flow) {
  const rows = (flow && flow[activeGranularity]) ? flow[activeGranularity] : [];
  const tbody = document.getElementById('flowTableBody');
  const container = document.getElementById('flowChart');

  if (!rows.length) {
    container.innerHTML = '<div class="empty-box">No ledger activity recorded yet for this period.</div>';
    tbody.innerHTML = '<tr><td colspan="5" class="sub" style="text-align:center;">No stock flow data yet.</td></tr>';
    return;
  }

  tbody.innerHTML = [...rows].reverse().map(r => `
    <tr>
      <td><strong>${r.period}</strong></td>
      <td class="num ok">+${r.added}</td>
      <td class="num bad">-${r.removed}</td>
      <td class="num ${r.net > 0 ? 'ok' : (r.net < 0 ? 'bad' : '')}"><strong>${fmtSigned(r.net)}</strong></td>
      <td class="num">${r.transfers}</td>
    </tr>`).join('');

  // Show up to most recent 18 periods in the chart for readability
  const chartRows = rows.slice(-18);
  const maxVal = Math.max(1, ...chartRows.map(r => Math.max(r.added, r.removed)));
  const W = 860, H = 250;
  const padL = 46, padR = 18, padT = 18, padB = 46;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const n = chartRows.length;
  const groupW = plotW / n;
  const barW = Math.min(28, Math.max(6, (groupW - 10) / 2));

  // Gridlines (4 steps)
  let gridSvg = '';
  for (let i = 0; i <= 4; i++) {
    const val = Math.round((maxVal * i) / 4);
    const y = padT + plotH - (plotH * i) / 4;
    gridSvg += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#e6ebf0" stroke-width="1" />`;
    gridSvg += `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="#59636e">${val}</text>`;
  }

  let barsSvg = '';
  const netPts = [];
  chartRows.forEach((r, i) => {
    const cx = padL + groupW * i + groupW / 2;
    const hAdd = (r.added / maxVal) * plotH;
    const hRem = (r.removed / maxVal) * plotH;
    const xAdd = cx - barW - 2;
    const xRem = cx + 2;
    const yAdd = padT + plotH - hAdd;
    const yRem = padT + plotH - hRem;

    barsSvg += `<g>`;
    barsSvg += `<rect x="${xAdd.toFixed(1)}" y="${yAdd.toFixed(1)}" width="${barW.toFixed(1)}" height="${hAdd.toFixed(1)}" rx="3" fill="#1a7f37"><title>${r.period} | Added: +${r.added} | Removed: -${r.removed} | Net: ${fmtSigned(r.net)}</title></rect>`;
    if (r.added > 0) {
      barsSvg += `<text x="${(xAdd + barW / 2).toFixed(1)}" y="${(yAdd - 4).toFixed(1)}" text-anchor="middle" font-size="10" font-weight="700" fill="#1a7f37">${r.added}</text>`;
    }
    barsSvg += `<rect x="${xRem.toFixed(1)}" y="${yRem.toFixed(1)}" width="${barW.toFixed(1)}" height="${hRem.toFixed(1)}" rx="3" fill="#cf222e"><title>${r.period} | Added: +${r.added} | Removed: -${r.removed} | Net: ${fmtSigned(r.net)}</title></rect>`;
    if (r.removed > 0) {
      barsSvg += `<text x="${(xRem + barW / 2).toFixed(1)}" y="${(yRem - 4).toFixed(1)}" text-anchor="middle" font-size="10" font-weight="700" fill="#cf222e">${r.removed}</text>`;
    }
    const label = activeGranularity === 'day' && chartRows.length > 8 ? r.period.slice(5) : r.period;
    barsSvg += `<text x="${cx.toFixed(1)}" y="${H - padB + 18}" text-anchor="middle" font-size="11" fill="#59636e">${label}</text>`;
    barsSvg += `</g>`;

    const netRatio = Math.max(0, r.net) / maxVal;
    const yNet = padT + plotH - netRatio * plotH;
    netPts.push(`${cx.toFixed(1)},${yNet.toFixed(1)}`);
  });

  const netLine = netPts.length > 1
    ? `<polyline fill="none" stroke="#0969da" stroke-width="2" stroke-dasharray="4 3" points="${netPts.join(' ')}" />`
    : '';

  container.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;max-height:290px;background:#fafbfc;border:1px solid #d8dee4;border-radius:8px;display:block;">
      ${gridSvg}
      ${barsSvg}
      ${netLine}
      <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#8c959f" stroke-width="1" />
    </svg>`;
}

function renderAnalytics(a) {
  lastAnalytics = a;
  const m = a.movement_totals;
  const ft = (a.flow_by_period && a.flow_by_period.totals) ? a.flow_by_period.totals : { added: 0, removed: 0, net: 0, transfers: 0 };

  document.getElementById('analyticsKpis').innerHTML = [
    ['Total Confirmed Stock', a.total_confirmed_qty, 'accent', 'Ledger-verified balance', ''],
    ['Total Stock Added', '+' + ft.added, 'ok', 'Inbound, baseline & +corr', 'ok'],
    ['Total Stock Removed', '-' + ft.removed, 'bad', 'Outbound & -corr', 'bad'],
    ['Net Stock Change', fmtSigned(ft.net), ft.net >= 0 ? 'ok' : 'bad', 'Added minus removed', ft.net >= 0 ? 'ok' : 'bad'],
    ['Internal Transfers', ft.transfers, 'indigo', 'Moved between zones', ''],
    ['Observed vs Confirmed', a.total_observed_qty, a.net_observation_delta ? 'warn' : 'ok', 'Delta: ' + fmtSigned(a.net_observation_delta), a.net_observation_delta ? 'warn' : 'ok'],
    ['Avg Evidence Score', (a.avg_evidence_score * 100).toFixed(0) + '%', a.avg_evidence_score >= 0.78 ? 'ok' : 'warn', `${a.events_committed} committed events`, a.avg_evidence_score >= 0.78 ? 'ok' : 'warn'],
  ].map(([label, val, borderCls, hint, valCls]) => `
    <div class="card kpi ${borderCls}">
      <div class="metric">
        <div class="label">${label}</div>
        <div class="val ${valCls}">${val}</div>
        <div class="hint">${hint}</div>
      </div>
    </div>`).join('');

  renderFlowChart(a.flow_by_period);

  const maxZ = Math.max(1, ...a.zone_breakdown.map(z => Math.max(z.confirmed_qty, z.observed_qty ?? 0)));
  document.getElementById('zoneBars').innerHTML = a.zone_breakdown.map(z => {
    const cw = Math.round((Math.max(0, z.confirmed_qty) / maxZ) * 100);
    const ow = Math.round((Math.max(0, z.observed_qty ?? 0) / maxZ) * 100);
    return `
      <div style="margin-bottom:12px;">
        <div style="display:flex;justify-content:space-between;font-size:12.5px;margin-bottom:4px;">
          <span><strong>${z.display_name}</strong> <span class="sub" style="margin:0;">(${z.share_pct}% share)</span></span>
          <span class="sub" style="margin:0;">Conf: <strong>${z.confirmed_qty}</strong> &bull; Obs: <strong>${z.observed_qty ?? '—'}</strong></span>
        </div>
        <div style="background:#eaeef2;border-radius:4px;height:9px;margin-bottom:3px;overflow:hidden;">
          <div style="width:${cw}%;height:100%;background:#1a7f37;"></div>
        </div>
        <div style="background:#eaeef2;border-radius:4px;height:6px;overflow:hidden;">
          <div style="width:${ow}%;height:100%;background:#0969da;"></div>
        </div>
      </div>`;
  }).join('') + '<div class="sub" style="font-size:11px;">Green = Confirmed Ledger &bull; Blue = Latest Observed</div>';

  const tl = a.ledger_timeline;
  if (!tl.length) {
    document.getElementById('timelineChart').innerHTML = '<div class="empty-box">No ledger entries yet.</div>';
  } else {
    const vals = [0, ...tl.map(p => p.total_confirmed_qty)];
    const minV = Math.min(...vals), maxV = Math.max(minV + 1, ...vals);
    const W = 420, H = 148, padL = 34, padR = 14, padT = 14, padB = 22;
    const pts = vals.map((v, i) => {
      const x = padL + (i / Math.max(1, vals.length - 1)) * (W - padL - padR);
      const y = padT + (H - padT - padB) - ((v - minV) / (maxV - minV)) * (H - padT - padB);
      return [x, y];
    });
    const linePts = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
    const areaPts = `${padL},${H - padB} ${linePts} ${pts[pts.length - 1][0].toFixed(1)},${H - padB}`;
    document.getElementById('timelineChart').innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;max-height:175px;background:#fafbfc;border:1px solid #d8dee4;border-radius:8px;display:block;">
        <text x="${padL - 6}" y="${padT + 4}" text-anchor="end" font-size="10" fill="#59636e">${maxV}</text>
        <text x="${padL - 6}" y="${H - padB}" text-anchor="end" font-size="10" fill="#59636e">${minV}</text>
        <polygon points="${areaPts}" fill="#0969da22" />
        <polyline fill="none" stroke="#0969da" stroke-width="2.5" points="${linePts}" />
        <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="#8c959f" stroke-width="1" />
      </svg>
      <div class="sub" style="font-size:11.5px;margin-top:6px;">${tl.length} ledger commits &bull; Range: ${minV}&ndash;${maxV} boxes</div>`;
  }

  const mixItems = [
    ['INBOUND', m.INBOUND, '#1a7f37'],
    ['OUTBOUND', m.OUTBOUND, '#cf222e'],
    ['TRANSFER', m.TRANSFER, '#6639ba'],
    ['BASELINE', m.BASELINE, '#0969da'],
    ['CORRECTION', m.CORRECTION, '#9a6700'],
  ];
  const maxMix = Math.max(1, ...mixItems.map(x => x[1]));
  document.getElementById('movementMix').innerHTML = mixItems.map(([label, qty, col]) => `
    <div style="margin-bottom:9px;">
      <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;">
        <span>${label}</span><strong>${qty}</strong>
      </div>
      <div style="background:#eaeef2;border-radius:4px;height:8px;overflow:hidden;">
        <div style="width:${Math.round((qty / maxMix) * 100)}%;height:100%;background:${col};"></div>
      </div>
    </div>`).join('') + `<div class="sub" style="font-size:11.5px;margin-top:8px;">Unresolved: <strong>${a.events_unresolved}</strong> &bull; Duplicate Rejected: <strong>${a.events_duplicate_rejected}</strong></div>`;

  const dEntries = Object.entries(a.discrepancies_by_type);
  const maxD = Math.max(1, ...dEntries.map(([, c]) => c));
  document.getElementById('discBars').innerHTML = dEntries.length ? dEntries.map(([k, c]) => `
    <div style="margin-bottom:9px;">
      <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;">
        <span>${k}</span><strong>${c}</strong>
      </div>
      <div style="background:#eaeef2;border-radius:4px;height:8px;overflow:hidden;">
        <div style="width:${Math.round((c / maxD) * 100)}%;height:100%;background:#cf222e;"></div>
      </div>
    </div>`).join('') + `<div class="sub" style="font-size:11.5px;margin-top:8px;">Total open: <strong>${a.open_discrepancies}</strong> (${a.high_critical_discrepancies} high/critical)</div>`
    : '<div class="empty-box">No open discrepancies.</div>';
}

let selectedCameraId = null;
let activeCamSubTab = 'feed';
let lastCameras = [];

function selectCamera(camId) {
  selectedCameraId = camId;
  const sel = document.getElementById('cameraSelect');
  if (sel && sel.value !== camId) sel.value = camId;
  camStreamsRendered.clear();
  renderSelectedCamera();
  if (activeCamSubTab === 'analytics') {
    loadSelectedCameraAnalytics();
  }
}

function switchCamSubTab(tab) {
  activeCamSubTab = tab;
  const isFeed = tab === 'feed';
  document.getElementById('camFeedPane').classList.toggle('hidden', !isFeed);
  document.getElementById('camAnalyticsPane').classList.toggle('hidden', isFeed);
  document.getElementById('camSubTabFeed').classList.toggle('active', isFeed);
  document.getElementById('camSubTabAnalytics').classList.toggle('active', !isFeed);
  if (!isFeed && selectedCameraId) {
    loadSelectedCameraAnalytics();
  } else if (isFeed) {
    camStreamsRendered.clear();
    renderSelectedCamera();
  }
}

async function startSelectedCam() {
  if (!selectedCameraId) return;
  const input = document.getElementById('selCamSrc');
  const raw = input ? input.value.trim() : '';
  const body = raw ? { source: raw } : {};
  const res = await fetch('/api/v1/cameras/' + selectedCameraId + '/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed to start camera' }));
    alert(err.detail || 'Failed to start camera');
  }
  camStreamsRendered.clear();
  loadCameras();
}

async function stopSelectedCam() {
  if (!selectedCameraId) return;
  await fetch('/api/v1/cameras/' + selectedCameraId + '/stop', { method: 'POST' });
  camStreamsRendered.clear();
  loadCameras();
}

async function loadCameras() {
  const cams = await fetch('/api/v1/cameras').then(r => r.json());
  lastCameras = cams.items || [];
  if (!selectedCameraId && lastCameras.length) {
    selectedCameraId = lastCameras[0].camera_id;
  }
  renderCameras(lastCameras);
  if (activeCamSubTab === 'analytics' && selectedCameraId) {
    loadSelectedCameraAnalytics();
  }
}

function renderCameras(cams) {
  const sel = document.getElementById('cameraSelect');
  const pills = document.getElementById('cameraPills');
  if (sel) {
    sel.innerHTML = cams.map(c =>
      `<option value="${c.camera_id}" ${c.camera_id === selectedCameraId ? 'selected' : ''}>${c.camera_id} — ${c.display_name}</option>`
    ).join('');
  }
  if (pills) {
    pills.innerHTML = cams.map(c => {
      const active = c.camera_id === selectedCameraId;
      const dotCol = c.capturing ? '#1a7f37' : (c.status === 'ONLINE' ? '#0969da' : '#9a6700');
      return `<button onclick="selectCamera('${c.camera_id}')" style="border-color:${active ? 'var(--accent)' : 'var(--border)'};background:${active ? 'var(--accent-soft)' : 'var(--card)'};color:${active ? 'var(--accent)' : 'var(--text)'};">
        <span class="legend-dot" style="background:${dotCol};border-radius:999px;"></span>${c.camera_id}
      </button>`;
    }).join('');
  }
  renderSelectedCamera();
}

function renderSelectedCamera() {
  const c = lastCameras.find(x => x.camera_id === selectedCameraId);
  if (!c) return;
  document.getElementById('selCamTitle').textContent = `${c.camera_id} — ${c.display_name}`;
  document.getElementById('selCamSub').textContent = `Zones: ${(c.zone_ids || []).join(', ') || 'None'} • Resolution: ${c.resolution_w}x${c.resolution_h} @ ${c.target_fps} FPS`;
  const badge = document.getElementById('selCamBadge');
  badge.textContent = c.capturing ? 'LIVE' : c.status;
  badge.className = 'pill ' + (c.capturing ? 'ok' : (c.status === 'ONLINE' ? 'ok' : 'warn'));

  const errTxt = c.last_error ? ` &bull; <span class="bad">${c.last_error}</span>` : '';
  document.getElementById('selCamMeta').innerHTML =
    `FPS: <strong>${c.fps}</strong> &bull; Frames: <strong>${c.frames_captured}</strong> &bull; YOLO26: <strong>${c.detector_active ? 'ON' : 'Preview'}</strong>${errTxt}`;

  const srcInput = document.getElementById('selCamSrc');
  if (srcInput && !srcInput.dataset.touched) {
    srcInput.placeholder = c.source_configured
      ? 'Using .env RTSP URL (leave blank to start)'
      : '0 (webcam) or rtsp://... or video.mp4';
  }

  const img = document.getElementById('selCamImg');
  if (img && activeCamSubTab === 'feed') {
    if (c.capturing && !camStreamsRendered.has(c.camera_id)) {
      img.src = '/api/v1/cameras/' + c.camera_id + '/stream?t=' + Date.now();
      camStreamsRendered.add(c.camera_id);
    } else if (!c.capturing) {
      img.src = '/api/v1/cameras/' + c.camera_id + '/snapshot?t=' + Date.now();
      camStreamsRendered.delete(c.camera_id);
    }
  }
}

async function loadSelectedCameraAnalytics() {
  if (!selectedCameraId) return;
  const a = await fetch('/api/v1/cameras/' + selectedCameraId + '/analytics').then(r => r.json());
  const m = a.movement_totals || {};
  document.getElementById('selCamKpis').innerHTML = [
    ['Events Captured', a.events_total, 'accent', 'Scoped to ' + a.camera_id],
    ['Committed Events', a.events_committed, 'ok', 'Validated ledger commits'],
    ['Unresolved Events', a.events_unresolved, a.events_unresolved ? 'warn' : 'ok', 'Held for review'],
    ['Avg Evidence Score', (a.avg_evidence_score * 100).toFixed(0) + '%', a.avg_evidence_score >= 0.78 ? 'ok' : 'warn', 'Confidence gate'],
    ['Open Discrepancies', a.open_discrepancies_count, a.open_discrepancies_count ? 'bad' : 'ok', 'In camera zones'],
  ].map(([label, val, cls, hint]) => `
    <div class="card kpi ${cls}">
      <div class="metric">
        <div class="label">${label}</div>
        <div class="val ${cls}">${val}</div>
        <div class="hint">${hint}</div>
      </div>
    </div>`).join('');

  document.getElementById('selCamZones').innerHTML = (a.zones || []).length
    ? a.zones.map(z => `
      <div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid var(--border);font-size:13px;">
        <div><strong>${z.display_name}</strong><div class="sub">${z.zone_id} &bull; ${z.zone_health}</div></div>
        <div style="text-align:right;">
          <div>Conf: <strong class="ok">${z.confirmed_qty}</strong> &bull; Obs: <strong class="accent">${z.observed_qty ?? '—'}</strong></div>
          <div class="sub">Issues: ${z.open_discrepancies}</div>
        </div>
      </div>`).join('')
    : '<div class="empty-box">No zones assigned to this camera.</div>';

  const mix = [
    ['INBOUND', m.INBOUND || 0, '#1a7f37'],
    ['OUTBOUND', m.OUTBOUND || 0, '#cf222e'],
    ['TRANSFER', m.TRANSFER || 0, '#6639ba'],
    ['BASELINE', m.BASELINE || 0, '#0969da'],
    ['CORRECTION', m.CORRECTION || 0, '#9a6700'],
  ];
  const maxM = Math.max(1, ...mix.map(x => x[1]));
  document.getElementById('selCamMovements').innerHTML = mix.map(([l, q, col]) => `
    <div style="margin-bottom:8px;">
      <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:2px;"><span>${l}</span><strong>${q}</strong></div>
      <div style="background:#eaeef2;border-radius:4px;height:8px;overflow:hidden;"><div style="width:${Math.round((q/maxM)*100)}%;height:100%;background:${col};"></div></div>
    </div>`).join('');

  document.getElementById('selCamDiscs').innerHTML = (a.open_discrepancies || []).length
    ? a.open_discrepancies.map(d => `
      <div style="padding:7px 0;border-bottom:1px solid var(--border);font-size:12.5px;">
        <span class="pill ${d.severity==='HIGH'||d.severity==='CRITICAL'?'bad':'warn'}">${d.severity}</span>
        <strong>${d.discrepancy_type}</strong>
        <div class="sub">${d.summary}</div>
      </div>`).join('')
    : '<div class="empty-box">No open discrepancies for this camera.</div>';

  document.getElementById('selCamEventsBody').innerHTML = (a.recent_events || []).length
    ? a.recent_events.map(e => `
      <tr>
        <td><span class="pill ${e.state==='COMMITTED'?'ok':'warn'}">${e.state}</span></td>
        <td>${e.event_type}</td>
        <td>${Number(e.evidence_score).toFixed(2)}</td>
        <td>${e.rationale}</td>
      </tr>`).join('')
    : '<tr><td colspan="4" class="sub" style="text-align:center;">No events recorded from this camera yet.</td></tr>';
}

async function refresh() {
  const [zones, analytics, evs, led] = await Promise.all([
    fetch('/api/v1/zones').then(r => r.json()),
    fetch('/api/v1/analytics').then(r => r.json()),
    fetch('/api/v1/events?limit=25').then(r => r.json()),
    fetch('/api/v1/ledger?limit=40').then(r => r.json()),
  ]);
  renderAnalytics(analytics);
  document.getElementById('zonesGrid').innerHTML = zones.items.map(z => `
    <div class="card" style="background:#f6f8fa;">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>${z.display_name}</strong>
        <span class="pill ${z.zone_health === 'HEALTHY' ? 'ok' : (z.zone_health === 'STALE' ? 'warn' : 'bad')}">${z.zone_health}</span>
      </div>
      <div class="sub">${z.zone_id} &bull; ${z.zone_type}</div>
      <div class="metrics">
        <div class="metric"><div class="label">Confirmed</div><div class="val">${z.confirmed_qty}</div></div>
        <div class="metric"><div class="label">Observed</div><div class="val ${z.observation_delta ? 'warn' : 'ok'}">${z.observed_qty ?? '—'}</div></div>
        <div class="metric"><div class="label">Issues</div><div class="val ${z.open_discrepancies ? 'bad' : 'ok'}">${z.open_discrepancies}</div></div>
      </div>
      <div class="sub" style="margin-top:8px;">Coverage: ${(z.coverage_ratio * 100).toFixed(0)}% &bull; Obs Conf: ${z.observed_confidence != null ? (z.observed_confidence * 100).toFixed(0) + '%' : '—'}</div>
    </div>`).join('');
  document.getElementById('eventsBody').innerHTML = evs.items.length ? evs.items.map(e => `
    <tr>
      <td><span class="pill ${e.state === 'COMMITTED' ? 'ok' : 'warn'}">${e.state}</span></td>
      <td>${e.event_type}</td><td>${e.source_zone_id || 'EXT'} &rarr; ${e.destination_zone_id || 'EXT'}</td>
      <td class="num">${Number(e.evidence_score).toFixed(2)}</td><td>${e.rationale}</td><td>${e.detected_at.slice(0, 19)}</td>
    </tr>`).join('') : '<tr><td colspan="6" class="sub">No events yet.</td></tr>';
  document.getElementById('ledgerBody').innerHTML = led.items.length ? led.items.map(l => `
    <tr>
      <td>#${l.entry_seq}</td><td>${l.zone_id}</td><td>${l.event_type}</td>
      <td class="num ${l.delta_qty >= 0 ? 'ok' : 'bad'}"><strong>${fmtSigned(l.delta_qty)}</strong></td>
      <td class="num">${Number(l.evidence_score).toFixed(2)}</td><td>${l.rationale}</td><td>${(l.committed_at || '').slice(0, 19)}</td>
    </tr>`).join('') : '<tr><td colspan="7" class="sub">Ledger is empty.</td></tr>';
  if (activeView === 'cameras') {
    await loadCameras();
  }
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


def _style_header_row(ws: Any, headers: list[str]) -> None:
    fill = PatternFill(start_color="0969DA", end_color="0969DA", fill_type="solid")
    font = Font(color="FFFFFF", bold=True)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.freeze_panes = "A2"


def _autosize_columns(ws: Any) -> None:
    for col_idx, col_cells in enumerate(ws.columns, start=1):
        max_len = 10
        for cell in col_cells:
            val = "" if cell.value is None else str(cell.value)
            if len(val) > max_len:
                max_len = min(50, len(val))
        ws.column_dimensions[get_column_letter(col_idx)].width = max_len + 3


def _build_analytics_excel_bytes(store: InventoryStore) -> bytes:
    analytics = store.get_analytics()
    flows = analytics["flow_by_period"]
    events = store.list_events(limit=500)
    ledger = store.list_ledger(limit=1000)

    wb = Workbook()

    # Sheet 1: Summary & KPIs
    ws_sum = wb.active
    ws_sum.title = "Summary"
    _style_header_row(ws_sum, ["Metric", "Value"])
    ft = flows["totals"]
    summary_rows = [
        ("Total Confirmed Stock", analytics["total_confirmed_qty"]),
        ("Total Observed Stock", analytics["total_observed_qty"]),
        ("Net Observation Delta", analytics["net_observation_delta"]),
        ("Total Stock Added", ft["added"]),
        ("Total Stock Removed", ft["removed"]),
        ("Net Stock Change", ft["net"]),
        ("Internal Transfers", ft["transfers"]),
        ("Committed Events", analytics["events_committed"]),
        ("Unresolved Events", analytics["events_unresolved"]),
        ("Duplicate Rejected Events", analytics["events_duplicate_rejected"]),
        ("Open Discrepancies", analytics["open_discrepancies"]),
        ("High/Critical Discrepancies", analytics["high_critical_discrepancies"]),
        ("Average Evidence Score", analytics["avg_evidence_score"]),
        ("Average Observed Confidence", analytics["avg_observed_confidence"]),
        ("Generated At (UTC)", utc_now().isoformat()),
    ]
    for row in summary_rows:
        ws_sum.append(list(row))
    _autosize_columns(ws_sum)

    # Sheet 2: Zone Breakdown
    ws_zones = wb.create_sheet("Zone Breakdown")
    _style_header_row(
        ws_zones,
        ["Zone ID", "Zone Name", "Health", "Confirmed Qty", "Observed Qty", "Share %", "Open Discrepancies"],
    )
    for z in analytics["zone_breakdown"]:
        ws_zones.append(
            [
                z["zone_id"],
                z["display_name"],
                z["zone_health"],
                z["confirmed_qty"],
                z["observed_qty"],
                z["share_pct"],
                z["open_discrepancies"],
            ]
        )
    _autosize_columns(ws_zones)

    # Sheets 3-5: Daily / Monthly / Yearly Stock Flow
    for gran, sheet_title in (("day", "Daily Flow"), ("month", "Monthly Flow"), ("year", "Yearly Flow")):
        ws_f = wb.create_sheet(sheet_title)
        _style_header_row(ws_f, ["Period", "Stock Added", "Stock Removed", "Net Change", "Internal Transfers"])
        for r in flows[gran]:
            ws_f.append([r["period"], r["added"], r["removed"], r["net"], r["transfers"]])
        _autosize_columns(ws_f)

    # Sheet 6: Movement Events
    ws_ev = wb.create_sheet("Movement Events")
    _style_header_row(
        ws_ev,
        ["Event ID", "State", "Type", "Source Zone", "Destination Zone", "Quantity", "Evidence Score", "Detected At", "Rationale"],
    )
    for e in events:
        ws_ev.append(
            [
                e["event_id"],
                e["state"],
                e["event_type"],
                e["source_zone_id"] or "EXT",
                e["destination_zone_id"] or "EXT",
                e["quantity"],
                e["evidence_score"],
                e["detected_at"],
                e["rationale"],
            ]
        )
    _autosize_columns(ws_ev)

    # Sheet 7: Inventory Ledger
    ws_led = wb.create_sheet("Inventory Ledger")
    _style_header_row(
        ws_led,
        ["Seq", "Entry ID", "Zone ID", "Event Type", "Delta Qty", "Evidence Score", "Committed At", "Rationale"],
    )
    for l in ledger:
        ws_led.append(
            [
                l["entry_seq"],
                l["entry_id"],
                l["zone_id"],
                l["event_type"],
                l["delta_qty"],
                l["evidence_score"],
                l["committed_at"],
                l["rationale"],
            ]
        )
    _autosize_columns(ws_led)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _serialize_zone(state: Any) -> dict[str, Any]:
    d = asdict(state)
    d["zone_health"] = state.zone_health.value
    return d


def _serialize_discrepancy(d: Any) -> dict[str, Any]:
    return {
        "discrepancy_id": str(d.discrepancy_id),
        "discrepancy_type": d.discrepancy_type.value,
        "status": d.status.value,
        "severity": d.severity,
        "zone_id": d.zone_id,
        "box_entity_id": str(d.box_entity_id) if d.box_entity_id else None,
        "event_id": str(d.event_id) if d.event_id else None,
        "expected_qty": d.expected_qty,
        "observed_qty": d.observed_qty,
        "summary": d.summary,
        "evidence_refs": list(d.evidence_refs),
        "investigation_notes": list(d.investigation_notes),
        "opened_at": d.opened_at,
        "resolved_at": d.resolved_at,
    }


def create_app(pipeline: WarehousePipeline, camera_manager: CameraManager | None = None) -> FastAPI:
    app = FastAPI(
        title="Standalone Autonomous Warehouse Inventory API",
        version="1.0.0",
        description="Local-first API for autonomous CCTV-based warehouse inventory (Architecture v1.0).",
    )
    cam_mgr = camera_manager or CameraManager(pipeline)
    app.state.pipeline = pipeline
    app.state.camera_manager = cam_mgr
    ws_clients: set[WebSocket] = set()

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> str:
        return _DASHBOARD_HTML

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        cams = pipeline.store.list_cameras()
        online = sum(1 for c in cams if c["status"] == CameraStatus.ONLINE.value)
        return {
            "status": "OK",
            "warehouse_id": pipeline.config.warehouse_id,
            "policy": "AUTONOMOUS_WITH_UNCERTAINTY_PROTECTION",
            "offline_capable": True,
            "cameras_total": len(cams),
            "cameras_online": online,
            "ts": utc_now().isoformat(),
        }

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics() -> str:
        registry = CollectorRegistry()
        g_conf = Gauge("wh_zone_confirmed_qty", "Ledger-derived confirmed qty", ["zone_id"], registry=registry)
        g_obs = Gauge("wh_zone_observed_qty", "Latest fused observed qty", ["zone_id"], registry=registry)
        g_disc = Gauge("wh_discrepancies_open", "Open discrepancies per zone", ["zone_id"], registry=registry)
        for z in pipeline.store.list_zone_states():
            g_conf.labels(zone_id=z.zone_id).set(z.confirmed_qty)
            if z.observed_qty is not None:
                g_obs.labels(zone_id=z.zone_id).set(z.observed_qty)
            g_disc.labels(zone_id=z.zone_id).set(z.open_discrepancies)
        return generate_latest(registry).decode("utf-8")

    @app.get("/api/v1/cameras")
    def list_cameras() -> dict[str, Any]:
        items = []
        for cam in pipeline.store.list_cameras():
            enriched = {**cam, **cam_mgr.runtime_stats(cam["camera_id"])}
            items.append(enriched)
        return {"items": items, "total": len(items)}

    @app.post("/api/v1/cameras/{camera_id}/start")
    def start_camera(camera_id: str, req: CameraStartRequest | None = None) -> dict[str, Any]:
        if camera_id not in pipeline.config.camera_map():
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
        src = req.source if req is not None else None
        try:
            st = cam_mgr.start_camera(camera_id, source=src)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "camera_id": st.camera_id,
            "capturing": st.capturing,
            "source_label": st.source_label,
            "detector_active": st.detector_active,
        }

    @app.post("/api/v1/cameras/{camera_id}/stop")
    def stop_camera(camera_id: str) -> dict[str, Any]:
        if camera_id not in pipeline.config.camera_map():
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
        stopped = cam_mgr.stop_camera(camera_id)
        return {"camera_id": camera_id, "stopped": stopped}

    @app.get("/api/v1/cameras/{camera_id}/analytics")
    def camera_analytics(camera_id: str) -> dict[str, Any]:
        if camera_id not in pipeline.config.camera_map():
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
        base = pipeline.store.get_camera_analytics(camera_id)
        base["runtime"] = cam_mgr.runtime_stats(camera_id)
        return base

    @app.get("/api/v1/cameras/{camera_id}/snapshot")
    def camera_snapshot(camera_id: str) -> Response:
        if camera_id not in pipeline.config.camera_map():
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
        jpeg = cam_mgr.get_snapshot_jpeg(camera_id)
        return Response(content=jpeg, media_type="image/jpeg")

    @app.get("/api/v1/cameras/{camera_id}/stream")
    def camera_stream(camera_id: str) -> StreamingResponse:
        if camera_id not in pipeline.config.camera_map():
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
        return StreamingResponse(
            cam_mgr.mjpeg_generator(camera_id),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    @app.patch("/api/v1/cameras/{camera_id}")
    def update_camera_status(camera_id: str, req: CameraStatusUpdateRequest) -> dict[str, Any]:
        if camera_id not in pipeline.config.camera_map():
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
        return pipeline.set_camera_status(camera_id, req.status, utc_now())

    @app.get("/api/v1/analytics")
    def get_analytics() -> dict[str, Any]:
        return pipeline.store.get_analytics()

    @app.get("/api/v1/analytics/flows")
    def get_analytics_flows() -> dict[str, Any]:
        return pipeline.store.get_flow_analytics()

    @app.get("/api/v1/analytics/export.xlsx")
    def export_analytics_excel() -> Response:
        data = _build_analytics_excel_bytes(pipeline.store)
        filename = f"warehouse_inventory_analytics_{utc_now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/v1/zones")
    def list_zones() -> dict[str, Any]:
        items = [_serialize_zone(z) for z in pipeline.store.list_zone_states()]
        return {"items": items, "total": len(items)}

    @app.get("/api/v1/zones/{zone_id}")
    def get_zone(zone_id: str) -> dict[str, Any]:
        try:
            return _serialize_zone(pipeline.store.get_zone_state(zone_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/boxes")
    def list_boxes(zone_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        items = pipeline.store.list_boxes(zone_id=zone_id, status=status)
        return {"items": items, "total": len(items)}

    @app.get("/api/v1/identity-history")
    def list_identity_history(status: str | None = None, limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        items = pipeline.store.list_identity_history(status=status, limit=limit)
        return {"items": items, "total": len(items)}

    @app.get("/api/v1/events")
    def list_events(
        state: str | None = None,
        event_type: str | None = None,
        limit: int = Query(100, ge=1, le=500),
    ) -> dict[str, Any]:
        items = pipeline.store.list_events(state=state, event_type=event_type, limit=limit)
        return {"items": items, "total": len(items)}

    @app.get("/api/v1/events/{event_id}")
    def get_event(event_id: str) -> dict[str, Any]:
        ev = pipeline.store.get_event(event_id)
        if ev is None:
            raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
        return ev

    @app.get("/api/v1/ledger")
    def list_ledger(zone_id: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
        items = pipeline.store.list_ledger(zone_id=zone_id, limit=limit)
        return {"items": items, "total": len(items)}

    @app.post("/api/v1/ledger/corrections", status_code=201)
    def post_correction(req: LedgerCorrectionRequest) -> dict[str, Any]:
        if req.zone_id not in pipeline.config.zone_map():
            raise HTTPException(status_code=404, detail=f"Zone '{req.zone_id}' not found")
        if req.delta_qty == 0:
            raise HTTPException(status_code=400, detail="delta_qty must be non-zero")
        decision = pipeline.inventory.commit_correction(
            zone_id=req.zone_id,
            delta_qty=req.delta_qty,
            reason_code=req.reason_code,
            rationale=req.rationale,
            evidence_refs=req.evidence_refs,
            corrects_entry_id=req.corrects_entry_id,
        )
        return {
            "event_id": str(decision.event_id),
            "state": decision.state.value,
            "rationale": decision.rationale,
            "decided_at": decision.decided_at.isoformat(),
        }

    @app.post("/api/v1/baseline/runs", status_code=201)
    def run_baseline(req: BaselineRunRequest) -> dict[str, Any]:
        ts = utc_now()
        all_obs = pipeline._all_active_observations()
        assignments = pipeline.identity.associate(all_obs)
        snaps = {}
        for z in pipeline.config.zones:
            snap = pipeline.counting.fuse_zone(z.zone_id, assignments, all_obs, pipeline.camera_statuses, ts)
            pipeline.store.record_snapshot(snap)
            snaps[z.zone_id] = snap
        report = pipeline.reconciliation.commit_baseline_from_snapshots(
            snaps, auto_commit_eligible=req.auto_commit_eligible
        )
        return {
            "baseline_run_id": str(report.baseline_run_id),
            "status": report.status,
            "started_at": report.started_at,
            "completed_at": report.completed_at,
            "zone_results": report.zone_results,
            "unobservable_notes": report.unobservable_notes,
        }

    @app.get("/api/v1/discrepancies")
    def list_discrepancies(status: str | None = None, zone_id: str | None = None) -> dict[str, Any]:
        items = [_serialize_discrepancy(d) for d in pipeline.store.list_discrepancies(status=status, zone_id=zone_id)]
        return {"items": items, "total": len(items)}

    @app.post("/api/v1/discrepancies/{discrepancy_id}/resolve")
    def resolve_discrepancy(discrepancy_id: UUID, req: DiscrepancyResolveRequest) -> dict[str, Any]:
        try:
            pipeline.store.update_discrepancy_status(
                discrepancy_id, req.status, note=req.note, actor=req.actor
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"discrepancy_id": str(discrepancy_id), "status": req.status.value}

    @app.get("/api/v1/audit-logs")
    def list_audit_logs(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
        items = pipeline.store.list_audit_logs(limit=limit)
        return {"items": items, "total": len(items)}

    @app.websocket("/api/v1/ws/live")
    async def ws_live(websocket: WebSocket) -> None:
        await websocket.accept()
        ws_clients.add(websocket)
        try:
            await websocket.send_json(
                {
                    "type": "ZONE_SNAPSHOT",
                    "ts": utc_now().isoformat(),
                    "payload": {"zones": [_serialize_zone(z) for z in pipeline.store.list_zone_states()]},
                }
            )
            while True:
                _ = await websocket.receive_text()
        except WebSocketDisconnect:
            ws_clients.discard(websocket)

    return app


def create_default_app() -> FastAPI:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    cfg_path = os.environ.get("WH_INV_CONFIG", str(Path("config/warehouse.example.yaml")))
    db_path = os.environ.get("WH_INV_DB_PATH", str(Path("data/wh_inv.db")))
    cfg = WarehouseConfig.from_yaml(cfg_path)
    store = InventoryStore(db_path)
    pipeline = WarehousePipeline(cfg, store)
    app = create_app(pipeline)

    drum_cfg_path = Path(os.environ.get("DRUM_TILT_CONFIG", "config/drum_tilt.yaml"))
    if drum_cfg_path.exists():
        from wh_inv.skills.drum_tilt.api import create_drum_tilt_router

        drum_db = os.environ.get("DRUM_TILT_DB_PATH", "data/drum_tilt.db")
        drum_router, drum_service = create_drum_tilt_router(drum_cfg_path, drum_db)
        app.include_router(drum_router)
        app.state.drum_service = drum_service

    from wh_inv.skills.main_gate.api import create_main_gate_router

    gate_db = os.environ.get("MAIN_GATE_DB_PATH", "data/main_gate.db")
    gate_weights = os.environ.get("GATE_YOLO_WEIGHTS", "models/vehicle_gate/best.pt")
    gate_cfg = Path(os.environ.get("MAIN_GATE_CONFIG", "config/main_gate.yaml"))
    gate_router, gate_service = create_main_gate_router(
        gate_db, gate_weights, config_path=gate_cfg if gate_cfg.exists() else None
    )
    app.include_router(gate_router)
    app.state.gate_service = gate_service

    pouch_cfg_path = Path(os.environ.get("POUCH_CONFIG", "config/pouch_manufacturing.yaml"))
    if pouch_cfg_path.exists():
        from wh_inv.skills.pouch_manufacturing.api import create_pouch_router

        pouch_db = os.environ.get("POUCH_DB_PATH", "data/pouch_manufacturing.db")
        pouch_router, pouch_service = create_pouch_router(pouch_cfg_path, pouch_db)
        app.include_router(pouch_router)
        app.state.pouch_service = pouch_service
    return app
