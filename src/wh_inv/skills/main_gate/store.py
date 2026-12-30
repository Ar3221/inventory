from __future__ import annotations

import csv
import io
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

IST = timezone(timedelta(hours=5, minutes=30))

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS vehicle_events (
    event_id TEXT PRIMARY KEY,
    event_date TEXT NOT NULL,
    timestamp_iso TEXT NOT NULL,
    camera_id TEXT NOT NULL,
    vehicle_class TEXT NOT NULL,
    direction TEXT NOT NULL,
    confidence REAL NOT NULL,
    track_id INTEGER NOT NULL,
    verified_event_id TEXT
);

CREATE TABLE IF NOT EXISTS verified_vehicle_events (
    verified_event_id TEXT PRIMARY KEY,
    event_date TEXT NOT NULL,
    first_seen_iso TEXT NOT NULL,
    last_seen_iso TEXT NOT NULL,
    vehicle_class TEXT NOT NULL,
    direction TEXT NOT NULL,
    verification_status TEXT NOT NULL,
    confidence REAL NOT NULL,
    cam_49_event_id TEXT,
    cam_51_event_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_gate_events_date ON vehicle_events(event_date);
CREATE INDEX IF NOT EXISTS idx_gate_events_ts ON vehicle_events(timestamp_iso DESC);
CREATE INDEX IF NOT EXISTS idx_gate_verified_date ON verified_vehicle_events(event_date);
CREATE INDEX IF NOT EXISTS idx_gate_verified_ts ON verified_vehicle_events(first_seen_iso DESC);
"""


def local_date_str(dt: datetime | None = None) -> str:
    ref = dt if dt is not None else datetime.now(tz=IST)
    return ref.astimezone(IST).strftime("%Y-%m-%d")


class MainGateStore:
    def __init__(self, db_path: str | Path = "data/main_gate.db", match_window_s: float = 45.0) -> None:
        self._db_path = str(db_path)
        self.match_window_s = float(match_window_s)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            self._ensure_migrations_unlocked()
            self._conn.commit()

    def _ensure_migrations_unlocked(self) -> None:
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(vehicle_events)").fetchall()
        }
        if "verified_event_id" not in cols:
            self._conn.execute("ALTER TABLE vehicle_events ADD COLUMN verified_event_id TEXT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_event(
        self,
        *,
        camera_id: str,
        vehicle_class: str,
        direction: str,
        confidence: float,
        track_id: int,
        timestamp: datetime | None = None,
    ) -> dict[str, Any]:
        ts = (timestamp or datetime.now(tz=IST)).astimezone(IST)
        event_id = str(uuid4())
        event_date = local_date_str(ts)
        ts_iso = ts.isoformat()
        vclass = vehicle_class.lower()
        conf = round(float(confidence), 3)

        if camera_id == "cam_49":
            own_col, other_col, single_status = "cam_49_event_id", "cam_51_event_id", "SINGLE_CAM_49"
        else:
            own_col, other_col, single_status = "cam_51_event_id", "cam_49_event_id", "SINGLE_CAM_51"

        with self._lock:
            # Attempt cross-camera verification against an unpaired event from the OTHER camera
            candidates = self._conn.execute(
                f"""
                SELECT * FROM verified_vehicle_events
                WHERE vehicle_class = ? AND direction = ?
                  AND {own_col} IS NULL AND {other_col} IS NOT NULL
                ORDER BY first_seen_iso DESC
                LIMIT 20
                """,
                (vclass, direction),
            ).fetchall()

            matched_row: sqlite3.Row | None = None
            best_diff = self.match_window_s + 1.0
            for row in candidates:
                try:
                    other_ts = datetime.fromisoformat(row["first_seen_iso"]).astimezone(IST)
                except ValueError:
                    continue
                diff = abs((ts - other_ts).total_seconds())
                if diff <= self.match_window_s and diff < best_diff:
                    best_diff = diff
                    matched_row = row

            if matched_row is not None:
                verified_id = str(matched_row["verified_event_id"])
                prev_conf = float(matched_row["confidence"])
                fused_conf = round(min(0.99, (prev_conf + conf) / 2.0 + 0.04), 3)
                first_seen = min(str(matched_row["first_seen_iso"]), ts_iso)
                last_seen = max(str(matched_row["last_seen_iso"]), ts_iso)
                self._conn.execute(
                    f"""
                    UPDATE verified_vehicle_events
                    SET {own_col} = ?,
                        verification_status = 'VERIFIED_BOTH',
                        confidence = ?,
                        first_seen_iso = ?,
                        last_seen_iso = ?
                    WHERE verified_event_id = ?
                    """,
                    (event_id, fused_conf, first_seen, last_seen, verified_id),
                )
                verification_status = "VERIFIED_BOTH"
            else:
                verified_id = str(uuid4())
                cam49_id = event_id if camera_id == "cam_49" else None
                cam51_id = event_id if camera_id == "cam_51" else None
                self._conn.execute(
                    """
                    INSERT INTO verified_vehicle_events (
                        verified_event_id, event_date, first_seen_iso, last_seen_iso,
                        vehicle_class, direction, verification_status, confidence,
                        cam_49_event_id, cam_51_event_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        verified_id,
                        event_date,
                        ts_iso,
                        ts_iso,
                        vclass,
                        direction,
                        single_status,
                        conf,
                        cam49_id,
                        cam51_id,
                    ),
                )
                verification_status = single_status
                fused_conf = conf

            self._conn.execute(
                """
                INSERT INTO vehicle_events (
                    event_id, event_date, timestamp_iso, camera_id,
                    vehicle_class, direction, confidence, track_id, verified_event_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, event_date, ts_iso, camera_id, vclass, direction, conf, int(track_id), verified_id),
            )
            self._conn.commit()

        return {
            "event_id": event_id,
            "verified_event_id": verified_id,
            "verification_status": verification_status,
            "event_date": event_date,
            "timestamp_iso": ts_iso,
            "camera_id": camera_id,
            "vehicle_class": vclass,
            "direction": direction,
            "confidence": fused_conf,
            "track_id": int(track_id),
        }

    def get_daily_summary(self, target_date: str | None = None) -> dict[str, Any]:
        d = target_date or local_date_str()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT vehicle_class, direction, verification_status, COUNT(*) AS cnt
                FROM verified_vehicle_events
                WHERE event_date = ?
                GROUP BY vehicle_class, direction, verification_status
                """,
                (d,),
            ).fetchall()
        cars = trucks = out_count = in_count = verified_both = single_cam = 0
        for r in rows:
            cnt = int(r["cnt"])
            if r["vehicle_class"] == "car":
                cars += cnt
            elif r["vehicle_class"] == "truck":
                trucks += cnt
            if r["direction"] == "OUT":
                out_count += cnt
            elif r["direction"] == "IN":
                in_count += cnt
            if r["verification_status"] == "VERIFIED_BOTH":
                verified_both += cnt
            else:
                single_cam += cnt
        return {
            "date": d,
            "cars": cars,
            "trucks": trucks,
            "total": cars + trucks,
            "out_count": out_count,
            "in_count": in_count,
            "verified_both_count": verified_both,
            "single_cam_count": single_cam,
        }

    def list_daily_summaries(self, target_date: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if target_date:
                dates = [target_date]
            else:
                rows = self._conn.execute(
                    "SELECT DISTINCT event_date FROM verified_vehicle_events ORDER BY event_date ASC"
                ).fetchall()
                dates = [str(r["event_date"]) for r in rows]
        return [self.get_daily_summary(d) for d in dates]

    def list_events(
        self,
        *,
        event_date: str | None = None,
        vehicle_class: str | None = None,
        verification_status: str | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_date:
            clauses.append("event_date = ?")
            params.append(event_date)
        if vehicle_class:
            clauses.append("vehicle_class = ?")
            params.append(vehicle_class.lower())
        if verification_status:
            clauses.append("verification_status = ?")
            params.append(verification_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM verified_vehicle_events {where} ORDER BY first_seen_iso DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_analytics(self, target_date: str | None = None) -> dict[str, Any]:
        today_str = target_date or local_date_str()
        today_d = date.fromisoformat(today_str)
        week_start = (today_d - timedelta(days=6)).isoformat()
        month_prefix = today_str[:7]
        daily = self.get_daily_summary(today_str)

        with self._lock:
            week_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM verified_vehicle_events WHERE event_date >= ? AND event_date <= ?",
                (week_start, today_str),
            ).fetchone()
            month_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM verified_vehicle_events WHERE event_date LIKE ?",
                (f"{month_prefix}%",),
            ).fetchone()
            ev_rows = self._conn.execute(
                "SELECT first_seen_iso, vehicle_class FROM verified_vehicle_events WHERE event_date = ?",
                (today_str,),
            ).fetchall()

        hourly = [{"hour": h, "cars": 0, "trucks": 0, "count": 0} for h in range(24)]
        for r in ev_rows:
            try:
                h = datetime.fromisoformat(r["first_seen_iso"]).astimezone(IST).hour
                hourly[h]["count"] += 1
                if r["vehicle_class"] == "car":
                    hourly[h]["cars"] += 1
                elif r["vehicle_class"] == "truck":
                    hourly[h]["trucks"] += 1
            except ValueError:
                continue

        return {
            "daily": daily,
            "weekly_total": int(week_row["cnt"]) if week_row else 0,
            "monthly_total": int(month_row["cnt"]) if month_row else 0,
            "hourly_distribution": hourly,
            "daily_history": self.list_daily_summaries()[-14:],
        }

    def export_events_csv(self, event_date: str | None = None) -> str:
        events = self.list_events(event_date=event_date, limit=5000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "date",
            "first_seen_ist",
            "verified_at_ist",
            "vehicle_class",
            "direction",
            "verification_status",
            "confidence",
            "verified_event_id",
        ])
        for ev in events:
            writer.writerow([
                ev["event_date"],
                _fmt_ist(ev["first_seen_iso"]),
                _fmt_ist(ev["last_seen_iso"]),
                ev["vehicle_class"],
                ev["direction"],
                ev["verification_status"],
                ev["confidence"],
                ev["verified_event_id"],
            ])
        return buf.getvalue()

    def export_events_xlsx_bytes(self, event_date: str | None = None) -> bytes:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        summaries = self.list_daily_summaries(target_date=event_date)
        events = self.list_events(event_date=event_date, limit=5000)

        wb = Workbook()
        header_fill = PatternFill(start_color="0969DA", end_color="0969DA", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)
        total_fill = PatternFill(start_color="DDF4FF", end_color="DDF4FF", fill_type="solid")
        total_font = Font(bold=True)

        def _style_header(ws: Any, cols: int) -> None:
            for col in range(1, cols + 1):
                c = ws.cell(row=1, column=col)
                c.fill = header_fill
                c.font = header_font
                c.alignment = Alignment(horizontal="center")
            ws.freeze_panes = "A2"

        ws_sum = wb.active
        ws_sum.title = "Daily Summary"
        sum_headers = [
            "Date",
            "Cars",
            "Trucks",
            "Total Vehicles",
            "Out",
            "In",
            "Verified (Both Cams)",
            "Single Camera",
        ]
        ws_sum.append(sum_headers)
        _style_header(ws_sum, len(sum_headers))

        tc = tt = ta = to = ti = tv = ts = 0
        for s in summaries:
            ws_sum.append([
                s["date"],
                s["cars"],
                s["trucks"],
                s["total"],
                s["out_count"],
                s["in_count"],
                s["verified_both_count"],
                s["single_cam_count"],
            ])
            tc += s["cars"]
            tt += s["trucks"]
            ta += s["total"]
            to += s["out_count"]
            ti += s["in_count"]
            tv += s["verified_both_count"]
            ts += s["single_cam_count"]

        tot_idx = ws_sum.max_row + 1
        ws_sum.append(["TOTAL", tc, tt, ta, to, ti, tv, ts])
        for col in range(1, len(sum_headers) + 1):
            c = ws_sum.cell(row=tot_idx, column=col)
            c.fill = total_fill
            c.font = total_font
        for col_letter, width in zip("ABCDEFGH", [14, 10, 10, 16, 10, 10, 22, 16], strict=False):
            ws_sum.column_dimensions[col_letter].width = width

        ws_ev = wb.create_sheet("Verified Vehicle Events")
        ev_headers = [
            "Date",
            "First Seen (IST)",
            "Verified At (IST)",
            "Vehicle Type",
            "Direction",
            "Verification Status",
            "Confidence",
            "Verified Event ID",
        ]
        ws_ev.append(ev_headers)
        _style_header(ws_ev, len(ev_headers))
        for ev in events:
            ws_ev.append([
                ev["event_date"],
                _fmt_ist(ev["first_seen_iso"]),
                _fmt_ist(ev["last_seen_iso"]),
                ev["vehicle_class"].upper(),
                ev["direction"],
                ev["verification_status"],
                ev["confidence"],
                ev["verified_event_id"],
            ])
        ev_tot = ws_ev.max_row + 1
        ws_ev.append(["TOTAL VERIFIED VEHICLES", len(events), "", "", "", "", "", ""])
        for col in range(1, len(ev_headers) + 1):
            c = ws_ev.cell(row=ev_tot, column=col)
            c.fill = total_fill
            c.font = total_font
        for col_letter, width in zip("ABCDEFGH", [14, 22, 22, 14, 12, 20, 12, 38], strict=False):
            ws_ev.column_dimensions[col_letter].width = width

        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()


def _fmt_ist(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        return datetime.fromisoformat(iso_str).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(iso_str)
