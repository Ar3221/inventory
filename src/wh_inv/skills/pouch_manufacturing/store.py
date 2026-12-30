"""Persistent SQLite store + Excel/CSV export for Pouch Manufacturing counting."""

from __future__ import annotations

import csv
import io
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import IST, PouchDailySummary, PouchEventRecord, local_date_str

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pouch_events (
    event_id    TEXT PRIMARY KEY,
    camera_id   TEXT NOT NULL,
    event_date  TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    quantity    INTEGER NOT NULL DEFAULT 1,
    confidence  REAL NOT NULL DEFAULT 0.0,
    method      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pouch_events_date_cam ON pouch_events(event_date, camera_id);

CREATE TABLE IF NOT EXISTS pouch_daily_summary (
    date           TEXT PRIMARY KEY,
    cone_2_count   INTEGER NOT NULL DEFAULT 0,
    cone_3_count   INTEGER NOT NULL DEFAULT 0,
    combined_count INTEGER NOT NULL DEFAULT 0,
    last_updated   TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(tz=IST).isoformat()


class PouchStore:
    def __init__(self, db_path: str | Path = "data/pouch_manufacturing.db") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def commit_event(self, event: PouchEventRecord) -> bool:
        now = _now_iso()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    """
                    INSERT INTO pouch_events (event_id, camera_id, event_date, detected_at, quantity, confidence, method)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.event_id,
                        event.camera_id,
                        event.event_date,
                        event.detected_at,
                        event.quantity,
                        event.confidence,
                        event.method,
                    ),
                )
                self._recompute_daily_unlocked(event.event_date, now)
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def _recompute_daily_unlocked(self, event_date: str, now_iso: str) -> None:
        rows = self._conn.execute(
            "SELECT camera_id, COALESCE(SUM(quantity), 0) AS qty FROM pouch_events WHERE event_date = ? GROUP BY camera_id",
            (event_date,),
        ).fetchall()
        counts = {"CONE_2": 0, "CONE_3": 0}
        for r in rows:
            if r["camera_id"] in counts:
                counts[r["camera_id"]] = int(r["qty"])
        combined = counts["CONE_2"] + counts["CONE_3"]
        self._conn.execute(
            """
            INSERT INTO pouch_daily_summary (date, cone_2_count, cone_3_count, combined_count, last_updated)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                cone_2_count=excluded.cone_2_count,
                cone_3_count=excluded.cone_3_count,
                combined_count=excluded.combined_count,
                last_updated=excluded.last_updated
            """,
            (event_date, counts["CONE_2"], counts["CONE_3"], combined, now_iso),
        )

    def get_daily_summary(self, date_str: str | None = None) -> PouchDailySummary:
        target = date_str or local_date_str(datetime.now(tz=IST), "Asia/Kolkata")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pouch_daily_summary WHERE date = ?", (target,)
            ).fetchone()
        if row is None:
            return PouchDailySummary(target, 0, 0, 0, _now_iso())
        return PouchDailySummary(
            date=row["date"],
            cone_2_count=int(row["cone_2_count"]),
            cone_3_count=int(row["cone_3_count"]),
            combined_count=int(row["combined_count"]),
            last_updated=row["last_updated"],
        )

    def list_events(
        self,
        *,
        event_date: str | None = None,
        camera_id: str | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_date:
            clauses.append("event_date = ?")
            params.append(event_date)
        if camera_id:
            clauses.append("camera_id = ?")
            params.append(camera_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM pouch_events {where} ORDER BY detected_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_analytics(self, target_date: str | None = None) -> dict[str, Any]:
        today_str = target_date or local_date_str(datetime.now(tz=IST), "Asia/Kolkata")
        summary = self.get_daily_summary(today_str).to_dict()
        events = self.list_events(event_date=today_str, limit=5000)
        hourly = [0] * 24
        for ev in events:
            try:
                hr = datetime.fromisoformat(ev["detected_at"]).astimezone(IST).hour
                hourly[hr] += int(ev["quantity"])
            except ValueError:
                pass
        return {
            "date": today_str,
            "daily": summary,
            "hourly_distribution": [{"hour": h, "count": hourly[h]} for h in range(24)],
            "camera_comparison": [
                {"camera_id": "CONE_2", "count": summary["cone_2_count"]},
                {"camera_id": "CONE_3", "count": summary["cone_3_count"]},
            ],
        }

    def export_csv(self, event_date: str | None = None) -> str:
        events = self.list_events(event_date=event_date, limit=10000)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["event_id", "camera_id", "event_date", "detected_at_ist", "quantity", "confidence", "method"])
        for ev in events:
            w.writerow([ev["event_id"], ev["camera_id"], ev["event_date"], ev["detected_at"], ev["quantity"], ev["confidence"], ev["method"]])
        return buf.getvalue()

    def export_xlsx_bytes(self, event_date: str | None = None) -> bytes:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        events = self.list_events(event_date=event_date, limit=10000)
        with self._lock:
            rows = (
                self._conn.execute("SELECT * FROM pouch_daily_summary WHERE date = ?", (event_date,)).fetchall()
                if event_date
                else self._conn.execute("SELECT * FROM pouch_daily_summary ORDER BY date ASC").fetchall()
            )
        wb = Workbook()
        hf = PatternFill(start_color="0969DA", end_color="0969DA", fill_type="solid")
        hfont = Font(color="FFFFFF", bold=True)
        tfill = PatternFill(start_color="DDF4FF", end_color="DDF4FF", fill_type="solid")
        tfont = Font(bold=True)

        ws = wb.active
        ws.title = "Daily Pouch Summary"
        headers = ["Date", "CONE_2", "CONE_3", "Total Pouches Made"]
        ws.append(headers)
        for i in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=i)
            c.fill, c.font, c.alignment = hf, hfont, Alignment(horizontal="center")

        tc2 = tc3 = tall = 0
        if rows:
            for r in rows:
                c2, c3, ct = int(r["cone_2_count"]), int(r["cone_3_count"]), int(r["combined_count"])
                ws.append([r["date"], c2, c3, ct])
                tc2 += c2
                tc3 += c3
                tall += ct
        elif event_date:
            ws.append([event_date, 0, 0, 0])
        tr = ws.max_row + 1
        ws.append(["TOTAL", tc2, tc3, tall])
        for i in range(1, len(headers) + 1):
            ws.cell(row=tr, column=i).fill = tfill
            ws.cell(row=tr, column=i).font = tfont

        ws2 = wb.create_sheet("Pouch Count Log")
        h2 = ["Date", "Camera", "Time (IST)", "Quantity", "Confidence", "Method"]
        ws2.append(h2)
        for i in range(1, len(h2) + 1):
            c = ws2.cell(row=1, column=i)
            c.fill, c.font, c.alignment = hf, hfont, Alignment(horizontal="center")
        for ev in events:
            try:
                t_ist = datetime.fromisoformat(ev["detected_at"]).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                t_ist = ev["detected_at"]
            ws2.append([ev["event_date"], ev["camera_id"], t_ist, ev["quantity"], ev["confidence"], ev["method"]])
        tr2 = ws2.max_row + 1
        ws2.append(["TOTAL POUCHES", "", "", sum(int(e["quantity"]) for e in events), "", ""])
        for i in range(1, len(h2) + 1):
            ws2.cell(row=tr2, column=i).fill = tfill
            ws2.cell(row=tr2, column=i).font = tfont

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
