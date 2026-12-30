"""Transactional local database store mirroring PostgreSQL migration 002_drum_tilt_schema.sql."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import (
    IST,
    CameraHealthRecord,
    DailySummary,
    DrumConfig,
    DrumState,
    DrumSystemConfig,
    DrumTrackingState,
    TiltEventRecord,
    local_date_str,
)

_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS drum_configuration (
    drum_id                 TEXT PRIMARY KEY,
    camera_id               TEXT NOT NULL,
    display_name            TEXT NOT NULL,
    roi_coordinates         TEXT NOT NULL,
    pivot_coordinates       TEXT NOT NULL,
    upright_reference_angle REAL NOT NULL DEFAULT 0.0,
    tilt_threshold          REAL NOT NULL,
    reset_threshold         REAL NOT NULL,
    enabled                 INTEGER NOT NULL DEFAULT 1,
    calibration_version     TEXT NOT NULL,
    metadata                TEXT NOT NULL DEFAULT '{}',
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drum_tracking_state (
    drum_id                 TEXT PRIMARY KEY REFERENCES drum_configuration(drum_id),
    current_state           TEXT NOT NULL,
    current_orientation     REAL,
    angular_displacement    REAL,
    last_observed_timestamp TEXT,
    confidence              REAL NOT NULL DEFAULT 0.0,
    active_track_id         TEXT,
    last_confirmed_event_id TEXT,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drum_tilt_events (
    event_id                      TEXT PRIMARY KEY,
    idempotency_key               TEXT NOT NULL UNIQUE,
    drum_id                       TEXT NOT NULL REFERENCES drum_configuration(drum_id),
    event_date                    TEXT NOT NULL,
    event_start_timestamp         TEXT NOT NULL,
    event_confirmation_timestamp  TEXT NOT NULL,
    event_end_timestamp           TEXT,
    maximum_angular_displacement  REAL NOT NULL,
    confidence                    REAL NOT NULL,
    evidence_image_path           TEXT,
    evidence_video_path           TEXT,
    calibration_version           TEXT NOT NULL,
    model_version                 TEXT NOT NULL,
    event_status                  TEXT NOT NULL,
    created_at                    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drum_events_date_drum ON drum_tilt_events(event_date, drum_id);
CREATE INDEX IF NOT EXISTS idx_drum_events_confirm_ts ON drum_tilt_events(event_confirmation_timestamp DESC);

CREATE TABLE IF NOT EXISTS drum_daily_summary (
    date            TEXT PRIMARY KEY,
    drum_01_count   INTEGER NOT NULL DEFAULT 0,
    drum_02_count   INTEGER NOT NULL DEFAULT 0,
    drum_03_count   INTEGER NOT NULL DEFAULT 0,
    combined_count  INTEGER NOT NULL DEFAULT 0,
    last_updated    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS camera_health (
    camera_id            TEXT PRIMARY KEY,
    connection_status    TEXT NOT NULL,
    last_frame_timestamp TEXT,
    frame_rate           REAL NOT NULL DEFAULT 0.0,
    dropped_frames       INTEGER NOT NULL DEFAULT 0,
    health_status        TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    action          TEXT NOT NULL,
    timestamp       TEXT NOT NULL,
    event_id        TEXT,
    previous_value  TEXT,
    new_value       TEXT,
    reason          TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(tz=IST).isoformat()


class DrumTiltStore:
    """Thread-safe persistent store with transactional daily aggregation & idempotency."""

    def __init__(self, db_path: str | Path = "data/drum_tilt.db") -> None:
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

    def sync_config(self, config: DrumSystemConfig) -> None:
        now = _now_iso()
        with self._lock:
            for d in config.drums:
                meta = {
                    "tilt_direction": d.tilt_direction,
                    "image_to_physical_scale": d.image_to_physical_scale,
                    "smoothing_alpha": d.smoothing_alpha,
                    "candidate_persist_s": d.candidate_persist_s,
                    "confirm_persist_s": d.confirm_persist_s,
                    "upright_persist_s": d.upright_persist_s,
                    "min_confidence": d.min_confidence,
                    "occlusion_grace_s": d.occlusion_grace_s,
                }
                self._conn.execute(
                    """
                    INSERT INTO drum_configuration (
                        drum_id, camera_id, display_name, roi_coordinates, pivot_coordinates,
                        upright_reference_angle, tilt_threshold, reset_threshold, enabled,
                        calibration_version, metadata, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(drum_id) DO UPDATE SET
                        camera_id=excluded.camera_id,
                        display_name=excluded.display_name,
                        roi_coordinates=excluded.roi_coordinates,
                        pivot_coordinates=excluded.pivot_coordinates,
                        upright_reference_angle=excluded.upright_reference_angle,
                        tilt_threshold=excluded.tilt_threshold,
                        reset_threshold=excluded.reset_threshold,
                        enabled=excluded.enabled,
                        calibration_version=excluded.calibration_version,
                        metadata=excluded.metadata,
                        updated_at=excluded.updated_at
                    """,
                    (
                        d.drum_id,
                        d.camera_id,
                        d.display_name,
                        json.dumps(list(d.roi_norm)),
                        json.dumps(list(d.pivot_norm)),
                        d.upright_reference_angle_deg,
                        d.tilt_threshold_deg,
                        d.reset_threshold_deg,
                        1 if d.enabled else 0,
                        d.calibration_version,
                        json.dumps(meta),
                        now,
                    ),
                )
            self._conn.commit()

    def update_calibration(
        self,
        drum_id: str,
        *,
        roi_norm: list[float] | None = None,
        pivot_norm: list[float] | None = None,
        upright_reference_angle_deg: float | None = None,
        tilt_threshold_deg: float | None = None,
        reset_threshold_deg: float | None = None,
        calibration_version: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM drum_configuration WHERE drum_id = ?", (drum_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Drum '{drum_id}' not found")
            prev = dict(row)
            new_roi = json.dumps(roi_norm) if roi_norm is not None else row["roi_coordinates"]
            new_pivot = json.dumps(pivot_norm) if pivot_norm is not None else row["pivot_coordinates"]
            new_ref = upright_reference_angle_deg if upright_reference_angle_deg is not None else row["upright_reference_angle"]
            new_tilt = tilt_threshold_deg if tilt_threshold_deg is not None else row["tilt_threshold"]
            new_reset = reset_threshold_deg if reset_threshold_deg is not None else row["reset_threshold"]
            if new_reset >= new_tilt:
                raise ValueError("reset_threshold must be strictly less than tilt_threshold.")
            new_ver = calibration_version or f"cal-{datetime.now(tz=IST).strftime('%Y%m%d%H%M%S')}"
            now = _now_iso()
            self._conn.execute(
                """
                UPDATE drum_configuration
                SET roi_coordinates=?, pivot_coordinates=?, upright_reference_angle=?,
                    tilt_threshold=?, reset_threshold=?, calibration_version=?, updated_at=?
                WHERE drum_id=?
                """,
                (new_roi, new_pivot, new_ref, new_tilt, new_reset, new_ver, now, drum_id),
            )
            self._insert_audit_unlocked(
                action="UPDATE_CALIBRATION",
                event_id=None,
                previous_value=prev,
                new_value={"drum_id": drum_id, "calibration_version": new_ver, "tilt_threshold": new_tilt, "reset_threshold": new_reset},
                reason=f"Updated calibration for {drum_id} to {new_ver}",
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM drum_configuration WHERE drum_id = ?", (drum_id,)
            ).fetchone()
            return self._row_to_config(updated)

    def list_configurations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM drum_configuration ORDER BY drum_id"
            ).fetchall()
        return [self._row_to_config(r) for r in rows]

    def save_tracking_state(self, state: DrumTrackingState) -> None:
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO drum_tracking_state (
                    drum_id, current_state, current_orientation, angular_displacement,
                    last_observed_timestamp, confidence, active_track_id, last_confirmed_event_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(drum_id) DO UPDATE SET
                    current_state=excluded.current_state,
                    current_orientation=excluded.current_orientation,
                    angular_displacement=excluded.angular_displacement,
                    last_observed_timestamp=excluded.last_observed_timestamp,
                    confidence=excluded.confidence,
                    active_track_id=excluded.active_track_id,
                    last_confirmed_event_id=excluded.last_confirmed_event_id,
                    updated_at=excluded.updated_at
                """,
                (
                    state.drum_id,
                    state.current_state.value,
                    state.current_orientation,
                    state.angular_displacement,
                    state.last_observed_timestamp,
                    state.confidence,
                    state.active_track_id,
                    state.last_confirmed_event_id,
                    now,
                ),
            )
            self._conn.commit()

    def load_tracking_states(self) -> dict[str, DrumTrackingState]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM drum_tracking_state").fetchall()
        return {
            r["drum_id"]: DrumTrackingState(
                drum_id=r["drum_id"],
                current_state=DrumState(r["current_state"]),
                current_orientation=r["current_orientation"],
                angular_displacement=r["angular_displacement"],
                last_observed_timestamp=r["last_observed_timestamp"],
                confidence=float(r["confidence"]),
                active_track_id=r["active_track_id"],
                last_confirmed_event_id=r["last_confirmed_event_id"],
            )
            for r in rows
        }

    def commit_tilt_event(self, event: TiltEventRecord) -> bool:
        """Atomically insert event and recompute daily summary. Returns False on duplicate idempotency_key."""
        now = _now_iso()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    """
                    INSERT INTO drum_tilt_events (
                        event_id, idempotency_key, drum_id, event_date,
                        event_start_timestamp, event_confirmation_timestamp, event_end_timestamp,
                        maximum_angular_displacement, confidence,
                        evidence_image_path, evidence_video_path,
                        calibration_version, model_version, event_status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.event_id,
                        event.idempotency_key,
                        event.drum_id,
                        event.event_date,
                        event.event_start_timestamp,
                        event.event_confirmation_timestamp,
                        event.event_end_timestamp,
                        event.maximum_angular_displacement,
                        event.confidence,
                        event.evidence_image_path,
                        event.evidence_video_path,
                        event.calibration_version,
                        event.model_version,
                        event.event_status,
                        now,
                    ),
                )
                self._recompute_daily_summary_unlocked(event.event_date, now)
                self._insert_audit_unlocked(
                    action="COMMIT_TILT_EVENT",
                    event_id=event.event_id,
                    previous_value=None,
                    new_value={
                        "drum_id": event.drum_id,
                        "event_date": event.event_date,
                        "max_angle": event.maximum_angular_displacement,
                        "confidence": event.confidence,
                    },
                    reason=f"Confirmed tilt event for {event.drum_id} on {event.event_date}",
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                self._insert_audit_safe(
                    action="REJECT_DUPLICATE_EVENT",
                    event_id=event.event_id,
                    previous_value=None,
                    new_value={"drum_id": event.drum_id, "idempotency_key": event.idempotency_key},
                    reason="Duplicate tilt event rejected by idempotency constraint.",
                )
                return False

    def complete_tilt_event(self, event_id: str, end_timestamp: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE drum_tilt_events
                SET event_end_timestamp = ?, event_status = 'COMPLETED'
                WHERE event_id = ?
                """,
                (end_timestamp, event_id),
            )
            self._insert_audit_unlocked(
                action="COMPLETE_TILT_EVENT",
                event_id=event_id,
                previous_value=None,
                new_value={"event_end_timestamp": end_timestamp, "status": "COMPLETED"},
                reason="Drum returned to confirmed upright position and rearmed.",
            )
            self._conn.commit()

    def _recompute_daily_summary_unlocked(self, event_date: str, now_iso: str) -> DailySummary:
        rows = self._conn.execute(
            """
            SELECT drum_id, COUNT(*) AS cnt
            FROM drum_tilt_events
            WHERE event_date = ? AND event_status IN ('CONFIRMED', 'COMPLETED')
            GROUP BY drum_id
            """,
            (event_date,),
        ).fetchall()
        counts = {"DRUM_01": 0, "DRUM_02": 0, "DRUM_03": 0}
        for r in rows:
            if r["drum_id"] in counts:
                counts[r["drum_id"]] = int(r["cnt"])
        combined = counts["DRUM_01"] + counts["DRUM_02"] + counts["DRUM_03"]
        self._conn.execute(
            """
            INSERT INTO drum_daily_summary (date, drum_01_count, drum_02_count, drum_03_count, combined_count, last_updated)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                drum_01_count=excluded.drum_01_count,
                drum_02_count=excluded.drum_02_count,
                drum_03_count=excluded.drum_03_count,
                combined_count=excluded.combined_count,
                last_updated=excluded.last_updated
            """,
            (event_date, counts["DRUM_01"], counts["DRUM_02"], counts["DRUM_03"], combined, now_iso),
        )
        return DailySummary(
            date=event_date,
            drum_01_count=counts["DRUM_01"],
            drum_02_count=counts["DRUM_02"],
            drum_03_count=counts["DRUM_03"],
            combined_count=combined,
            last_updated=now_iso,
        )

    def get_daily_summary(self, date_str: str | None = None) -> DailySummary:
        target = date_str or local_date_str(datetime.now(tz=IST), "Asia/Kolkata")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM drum_daily_summary WHERE date = ?", (target,)
            ).fetchone()
        if row is None:
            return DailySummary(
                date=target,
                drum_01_count=0,
                drum_02_count=0,
                drum_03_count=0,
                combined_count=0,
                last_updated=_now_iso(),
            )
        return DailySummary(
            date=row["date"],
            drum_01_count=int(row["drum_01_count"]),
            drum_02_count=int(row["drum_02_count"]),
            drum_03_count=int(row["drum_03_count"]),
            combined_count=int(row["combined_count"]),
            last_updated=row["last_updated"],
        )

    def list_events(
        self,
        *,
        event_date: str | None = None,
        drum_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_date:
            clauses.append("event_date = ?")
            params.append(event_date)
        if drum_id:
            clauses.append("drum_id = ?")
            params.append(drum_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM drum_tilt_events {where} ORDER BY event_confirmation_timestamp DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if d["event_end_timestamp"]:
                try:
                    dt = (
                        datetime.fromisoformat(d["event_end_timestamp"])
                        - datetime.fromisoformat(d["event_start_timestamp"])
                    ).total_seconds()
                    d["duration_s"] = round(max(0.0, dt), 2)
                except ValueError:
                    d["duration_s"] = None
            else:
                d["duration_s"] = None
            out.append(d)
        return out

    def get_analytics(self, target_date: str | None = None) -> dict[str, Any]:
        today_str = target_date or local_date_str(datetime.now(tz=IST), "Asia/Kolkata")
        today_d = date.fromisoformat(today_str)
        week_start = (today_d - timedelta(days=6)).isoformat()
        month_prefix = today_str[:7]

        with self._lock:
            daily_rows = self._conn.execute(
                "SELECT * FROM drum_daily_summary ORDER BY date ASC"
            ).fetchall()
            day_events = self._conn.execute(
                "SELECT drum_id, event_confirmation_timestamp FROM drum_tilt_events "
                "WHERE event_date = ? AND event_status IN ('CONFIRMED', 'COMPLETED')",
                (today_str,),
            ).fetchall()

        today_summary = self.get_daily_summary(today_str).to_dict()
        weekly_total = sum(
            int(r["combined_count"])
            for r in daily_rows
            if week_start <= r["date"] <= today_str
        )
        monthly_total = sum(
            int(r["combined_count"])
            for r in daily_rows
            if r["date"].startswith(month_prefix)
        )
        hourly = [0] * 24
        for r in day_events:
            try:
                hr = datetime.fromisoformat(r["event_confirmation_timestamp"]).astimezone(IST).hour
                hourly[hr] += 1
            except ValueError:
                pass

        return {
            "date": today_str,
            "daily": today_summary,
            "weekly_total": weekly_total,
            "monthly_total": monthly_total,
            "hourly_distribution": [{"hour": h, "count": hourly[h]} for h in range(24)],
            "drum_comparison": [
                {"drum_id": "DRUM_01", "count": today_summary["drum_01_count"]},
                {"drum_id": "DRUM_02", "count": today_summary["drum_02_count"]},
                {"drum_id": "DRUM_03", "count": today_summary["drum_03_count"]},
            ],
            "history": [dict(r) for r in daily_rows[-30:]],
        }

    def export_events_csv(self, event_date: str | None = None) -> str:
        events = self.list_events(event_date=event_date, limit=5000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "event_id",
                "drum_id",
                "event_date",
                "event_start_timestamp",
                "event_confirmation_timestamp",
                "event_end_timestamp",
                "duration_s",
                "maximum_angular_displacement",
                "confidence",
                "event_status",
                "calibration_version",
                "model_version",
                "evidence_image_path",
                "evidence_video_path",
            ]
        )
        for ev in events:
            writer.writerow(
                [
                    ev["event_id"],
                    ev["drum_id"],
                    ev["event_date"],
                    ev["event_start_timestamp"],
                    ev["event_confirmation_timestamp"],
                    ev["event_end_timestamp"] or "",
                    ev["duration_s"] if ev["duration_s"] is not None else "",
                    ev["maximum_angular_displacement"],
                    ev["confidence"],
                    ev["event_status"],
                    ev["calibration_version"],
                    ev["model_version"],
                    ev["evidence_image_path"] or "",
                    ev["evidence_video_path"] or "",
                ]
            )
        return buf.getvalue()

    def export_events_xlsx_bytes(self, event_date: str | None = None) -> bytes:
        """Build an Excel (.xlsx) workbook with daily totals and exact drum-emptied timestamps (IST)."""
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        events = self.list_events(event_date=event_date, limit=5000)
        with self._lock:
            if event_date:
                summary_rows = self._conn.execute(
                    "SELECT * FROM drum_daily_summary WHERE date = ? ORDER BY date ASC",
                    (event_date,),
                ).fetchall()
            else:
                summary_rows = self._conn.execute(
                    "SELECT * FROM drum_daily_summary ORDER BY date ASC"
                ).fetchall()

        wb = Workbook()
        header_fill = PatternFill(start_color="0969DA", end_color="0969DA", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)
        total_fill = PatternFill(start_color="DDF4FF", end_color="DDF4FF", fill_type="solid")
        total_font = Font(bold=True)

        def _style_header(ws, cols: int) -> None:
            for col in range(1, cols + 1):
                cell = ws.cell(row=1, column=col)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center")

        def _fmt_ist(iso_str: str | None) -> str:
            if not iso_str:
                return ""
            try:
                return datetime.fromisoformat(iso_str).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                return iso_str

        # Sheet 1: Daily Summary
        ws_sum = wb.active
        ws_sum.title = "Daily Summary"
        sum_headers = ["Date", "DRUM_01", "DRUM_02", "DRUM_03", "Total Drums Emptied"]
        ws_sum.append(sum_headers)
        _style_header(ws_sum, len(sum_headers))

        t1 = t2 = t3 = t_all = 0
        if summary_rows:
            for r in summary_rows:
                c1, c2, c3, ct = (
                    int(r["drum_01_count"]),
                    int(r["drum_02_count"]),
                    int(r["drum_03_count"]),
                    int(r["combined_count"]),
                )
                ws_sum.append([r["date"], c1, c2, c3, ct])
                t1 += c1
                t2 += c2
                t3 += c3
                t_all += ct
        elif event_date:
            ws_sum.append([event_date, 0, 0, 0, 0])

        total_row_idx = ws_sum.max_row + 1
        ws_sum.append(["TOTAL", t1, t2, t3, t_all])
        for col in range(1, len(sum_headers) + 1):
            c = ws_sum.cell(row=total_row_idx, column=col)
            c.fill = total_fill
            c.font = total_font

        for col_letter, width in zip("ABCDE", [16, 12, 12, 12, 22], strict=False):
            ws_sum.column_dimensions[col_letter].width = width

        # Sheet 2: Drum Emptied Times
        ws_ev = wb.create_sheet("Drum Emptied Times")
        ev_headers = [
            "Date",
            "Drum ID",
            "Start Time (IST)",
            "Emptied Time (IST)",
            "Returned Upright (IST)",
            "Duration (s)",
            "Max Angle (deg)",
            "Confidence",
            "Status",
            "Event ID",
        ]
        ws_ev.append(ev_headers)
        _style_header(ws_ev, len(ev_headers))

        for ev in events:
            ws_ev.append(
                [
                    ev["event_date"],
                    ev["drum_id"],
                    _fmt_ist(ev["event_start_timestamp"]),
                    _fmt_ist(ev["event_confirmation_timestamp"]),
                    _fmt_ist(ev["event_end_timestamp"]),
                    ev["duration_s"] if ev["duration_s"] is not None else "",
                    ev["maximum_angular_displacement"],
                    ev["confidence"],
                    ev["event_status"],
                    ev["event_id"],
                ]
            )

        ev_total_idx = ws_ev.max_row + 1
        ws_ev.append(["TOTAL EMPTIED", len(events), "", "", "", "", "", "", "", ""])
        for col in range(1, len(ev_headers) + 1):
            c = ws_ev.cell(row=ev_total_idx, column=col)
            c.fill = total_fill
            c.font = total_font

        for col_letter, width in zip("ABCDEFGHIJ", [14, 12, 22, 22, 22, 14, 16, 12, 14, 38], strict=False):
            ws_ev.column_dimensions[col_letter].width = width

        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    def update_camera_health(self, health: CameraHealthRecord) -> None:
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO camera_health (
                    camera_id, connection_status, last_frame_timestamp, frame_rate,
                    dropped_frames, health_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(camera_id) DO UPDATE SET
                    connection_status=excluded.connection_status,
                    last_frame_timestamp=excluded.last_frame_timestamp,
                    frame_rate=excluded.frame_rate,
                    dropped_frames=excluded.dropped_frames,
                    health_status=excluded.health_status,
                    updated_at=excluded.updated_at
                """,
                (
                    health.camera_id,
                    health.connection_status,
                    health.last_frame_timestamp,
                    health.frame_rate,
                    health.dropped_frames,
                    health.health_status,
                    now,
                ),
            )
            self._conn.commit()

    def get_camera_health(self, camera_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM camera_health WHERE camera_id = ?", (camera_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_audit_logs(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_logs ORDER BY audit_id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "audit_id": r["audit_id"],
                "action": r["action"],
                "timestamp": r["timestamp"],
                "event_id": r["event_id"],
                "previous_value": json.loads(r["previous_value"]) if r["previous_value"] else None,
                "new_value": json.loads(r["new_value"]) if r["new_value"] else None,
                "reason": r["reason"],
            }
            for r in rows
        ]

    def _insert_audit_unlocked(
        self,
        *,
        action: str,
        event_id: str | None,
        previous_value: dict[str, Any] | None,
        new_value: dict[str, Any] | None,
        reason: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_logs (action, timestamp, event_id, previous_value, new_value, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                action,
                _now_iso(),
                event_id,
                json.dumps(previous_value) if previous_value is not None else None,
                json.dumps(new_value) if new_value is not None else None,
                reason,
            ),
        )

    def _insert_audit_safe(
        self,
        *,
        action: str,
        event_id: str | None,
        previous_value: dict[str, Any] | None,
        new_value: dict[str, Any] | None,
        reason: str,
    ) -> None:
        with self._lock:
            self._insert_audit_unlocked(
                action=action,
                event_id=event_id,
                previous_value=previous_value,
                new_value=new_value,
                reason=reason,
            )
            self._conn.commit()

    def _row_to_config(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "drum_id": r["drum_id"],
            "camera_id": r["camera_id"],
            "display_name": r["display_name"],
            "roi_coordinates": json.loads(r["roi_coordinates"]),
            "pivot_coordinates": json.loads(r["pivot_coordinates"]),
            "upright_reference_angle": r["upright_reference_angle"],
            "tilt_threshold": r["tilt_threshold"],
            "reset_threshold": r["reset_threshold"],
            "enabled": bool(r["enabled"]),
            "calibration_version": r["calibration_version"],
            "metadata": json.loads(r["metadata"]),
            "updated_at": r["updated_at"],
        }
