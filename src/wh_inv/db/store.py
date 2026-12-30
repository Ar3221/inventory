"""SQLite local-first store enforcing append-only ledger & audit log triggers and idempotency."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from wh_inv.contracts import (
    CameraStatus,
    DiscrepancyRecord,
    DiscrepancyStatus,
    DiscrepancyType,
    EventState,
    EventType,
    EvidenceDecision,
    MovementCandidate,
    WarehouseConfig,
    ZoneHealth,
    ZoneInventoryState,
    ZoneOccupancySnapshot,
    utc_now,
)

_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS cameras (
    camera_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    stream_uri_env_key TEXT NOT NULL,
    resolution_w INTEGER NOT NULL,
    resolution_h INTEGER NOT NULL,
    target_fps REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'OFFLINE',
    last_frame_at TEXT,
    zone_ids_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS zones (
    zone_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    zone_type TEXT NOT NULL,
    floor_polygon_json TEXT NOT NULL,
    adjacent_zone_ids_json TEXT NOT NULL DEFAULT '[]',
    coverage_ratio REAL NOT NULL,
    min_baseline_conf REAL NOT NULL,
    health TEXT NOT NULL DEFAULT 'UNAVAILABLE'
);

CREATE TABLE IF NOT EXISTS box_entities (
    box_entity_id TEXT PRIMARY KEY,
    class_name TEXT NOT NULL,
    status TEXT NOT NULL,
    current_zone_id TEXT,
    last_world_x_m REAL,
    last_world_y_m REAL,
    identity_confidence REAL NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identity_history (
    history_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    assigned_box_id TEXT,
    status TEXT NOT NULL,
    confidence REAL NOT NULL,
    margin_to_runner_up REAL,
    candidates_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS baseline_runs (
    baseline_run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    zone_results_json TEXT NOT NULL,
    unobservable_notes TEXT
);

CREATE TABLE IF NOT EXISTS inventory_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    zone_id TEXT NOT NULL REFERENCES zones(zone_id),
    captured_at TEXT NOT NULL,
    zone_health TEXT NOT NULL,
    observed_qty INTEGER NOT NULL,
    unassociated_count INTEGER NOT NULL,
    occluded_count INTEGER NOT NULL,
    contributing_cams_json TEXT NOT NULL,
    missing_cams_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    coverage_ratio REAL NOT NULL,
    box_ids_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_zone_ts ON inventory_snapshots(zone_id, captured_at DESC);

CREATE TABLE IF NOT EXISTS movement_events (
    event_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    state TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    decided_at TEXT,
    box_entity_id TEXT,
    session_ids_json TEXT NOT NULL,
    source_zone_id TEXT,
    destination_zone_id TEXT,
    boundary_id TEXT,
    quantity INTEGER NOT NULL,
    evidence_score REAL NOT NULL,
    rules_passed_json TEXT NOT NULL,
    rules_failed_json TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL,
    camera_ids_json TEXT NOT NULL,
    rationale TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory_ledger (
    entry_id TEXT PRIMARY KEY,
    entry_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    event_id TEXT NOT NULL REFERENCES movement_events(event_id),
    baseline_run_id TEXT,
    zone_id TEXT NOT NULL REFERENCES zones(zone_id),
    event_type TEXT NOT NULL,
    delta_qty INTEGER NOT NULL,
    box_entity_id TEXT,
    corrects_entry_id TEXT,
    reverses_entry_id TEXT,
    evidence_score REAL NOT NULL,
    rationale TEXT NOT NULL,
    committed_at TEXT NOT NULL
);
"""

# Note: SQLite only allows one PRIMARY KEY per table, so define entry_seq as PRIMARY KEY AUTOINCREMENT
# and entry_id as UNIQUE NOT NULL.
_SCHEMA_SQL = _SCHEMA_SQL.replace(
    "    entry_id TEXT PRIMARY KEY,\n    entry_seq INTEGER PRIMARY KEY AUTOINCREMENT,",
    "    entry_seq INTEGER PRIMARY KEY AUTOINCREMENT,\n    entry_id TEXT NOT NULL UNIQUE,",
)

_TRIGGERS_AND_EXTRA_SQL = """
CREATE TABLE IF NOT EXISTS uncertainty_records (
    discrepancy_id TEXT PRIMARY KEY,
    discrepancy_type TEXT NOT NULL,
    status TEXT NOT NULL,
    severity TEXT NOT NULL,
    zone_id TEXT,
    box_entity_id TEXT,
    event_id TEXT,
    expected_qty INTEGER,
    observed_qty INTEGER,
    summary TEXT NOT NULL,
    investigation_notes_json TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution_event_id TEXT
);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    reconciliation_id TEXT PRIMARY KEY,
    trigger_type TEXT NOT NULL,
    camera_id TEXT,
    zone_id TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    outcome TEXT NOT NULL,
    details_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id TEXT NOT NULL UNIQUE,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    event_id TEXT,
    decision_payload_json TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_ledger_no_update
BEFORE UPDATE ON inventory_ledger
BEGIN
    SELECT RAISE(ABORT, 'Table inventory_ledger is append-only; UPDATE is not allowed');
END;

CREATE TRIGGER IF NOT EXISTS trg_ledger_no_delete
BEFORE DELETE ON inventory_ledger
BEGIN
    SELECT RAISE(ABORT, 'Table inventory_ledger is append-only; DELETE is not allowed');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'Table audit_logs is append-only; UPDATE is not allowed');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'Table audit_logs is append-only; DELETE is not allowed');
END;
"""


class InventoryStore:
    """Thread-safe local SQLite store with the exact same invariants as the PostgreSQL schema."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL + _TRIGGERS_AND_EXTRA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def execute_raw(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        """Exposed primarily for testing DB-level triggers and constraints."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def sync_topology(self, config: WarehouseConfig) -> None:
        with self._lock:
            for cam in config.cameras:
                self._conn.execute(
                    """
                    INSERT INTO cameras (camera_id, display_name, stream_uri_env_key, resolution_w, resolution_h, target_fps, zone_ids_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(camera_id) DO UPDATE SET
                        display_name=excluded.display_name,
                        resolution_w=excluded.resolution_w,
                        resolution_h=excluded.resolution_h,
                        target_fps=excluded.target_fps,
                        zone_ids_json=excluded.zone_ids_json
                    """,
                    (
                        cam.camera_id,
                        cam.display_name,
                        cam.stream_uri_env_key,
                        cam.resolution_w,
                        cam.resolution_h,
                        cam.target_fps,
                        json.dumps(list(cam.zone_ids)),
                    ),
                )
            for z in config.zones:
                self._conn.execute(
                    """
                    INSERT INTO zones (zone_id, display_name, zone_type, floor_polygon_json, adjacent_zone_ids_json, coverage_ratio, min_baseline_conf)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        display_name=excluded.display_name,
                        zone_type=excluded.zone_type,
                        floor_polygon_json=excluded.floor_polygon_json,
                        adjacent_zone_ids_json=excluded.adjacent_zone_ids_json,
                        coverage_ratio=excluded.coverage_ratio,
                        min_baseline_conf=excluded.min_baseline_conf
                    """,
                    (
                        z.zone_id,
                        z.display_name,
                        z.zone_type.value,
                        json.dumps([list(p) for p in z.floor_polygon_m]),
                        json.dumps(list(z.adjacent_zone_ids)),
                        z.coverage_ratio,
                        z.min_baseline_conf,
                    ),
                )
            self._conn.commit()

    def update_camera_status(
        self, camera_id: str, status: CameraStatus, last_frame_at: datetime | None = None
    ) -> None:
        with self._lock:
            if last_frame_at is not None:
                self._conn.execute(
                    "UPDATE cameras SET status = ?, last_frame_at = ? WHERE camera_id = ?",
                    (status.value, last_frame_at.isoformat(), camera_id),
                )
            else:
                self._conn.execute(
                    "UPDATE cameras SET status = ? WHERE camera_id = ?",
                    (status.value, camera_id),
                )
            self._conn.commit()

    def update_zone_health(self, zone_id: str, health: ZoneHealth) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE zones SET health = ? WHERE zone_id = ?", (health.value, zone_id)
            )
            self._conn.commit()

    def upsert_box_entity(
        self,
        box_entity_id: UUID,
        class_name: str,
        status: str,
        current_zone_id: str | None,
        world_x_m: float | None,
        world_y_m: float | None,
        identity_confidence: float,
        first_seen_at: datetime,
        last_seen_at: datetime,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO box_entities (
                    box_entity_id, class_name, status, current_zone_id,
                    last_world_x_m, last_world_y_m, identity_confidence, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(box_entity_id) DO UPDATE SET
                    status=excluded.status,
                    current_zone_id=excluded.current_zone_id,
                    last_world_x_m=excluded.last_world_x_m,
                    last_world_y_m=excluded.last_world_y_m,
                    identity_confidence=excluded.identity_confidence,
                    last_seen_at=excluded.last_seen_at
                """,
                (
                    str(box_entity_id),
                    class_name,
                    status,
                    current_zone_id,
                    world_x_m,
                    world_y_m,
                    identity_confidence,
                    first_seen_at.isoformat(),
                    last_seen_at.isoformat(),
                ),
            )
            self._conn.commit()

    def record_identity_history(
        self,
        session_id: UUID,
        assigned_box_id: UUID | None,
        status: str,
        confidence: float,
        margin_to_runner_up: float | None,
        candidates: list[dict[str, Any]],
        reason: str,
        recorded_at: datetime,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO identity_history (
                    history_id, session_id, assigned_box_id, status, confidence,
                    margin_to_runner_up, candidates_json, reason, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    str(session_id),
                    str(assigned_box_id) if assigned_box_id else None,
                    status,
                    confidence,
                    margin_to_runner_up,
                    json.dumps(candidates),
                    reason,
                    recorded_at.isoformat(),
                ),
            )
            self._conn.commit()

    def record_snapshot(self, snap: ZoneOccupancySnapshot) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO inventory_snapshots (
                    snapshot_id, zone_id, captured_at, zone_health, observed_qty,
                    unassociated_count, occluded_count, contributing_cams_json,
                    missing_cams_json, confidence, coverage_ratio, box_ids_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(snap.snapshot_id),
                    snap.zone_id,
                    snap.captured_at.isoformat(),
                    snap.zone_health.value,
                    snap.observed_qty,
                    snap.unassociated_count,
                    snap.occluded_track_count,
                    json.dumps(list(snap.contributing_cameras)),
                    json.dumps(list(snap.missing_cameras)),
                    snap.confidence,
                    snap.coverage_ratio,
                    json.dumps(list(snap.deduplicated_box_ids)),
                ),
            )
            self._conn.execute(
                "UPDATE zones SET health = ? WHERE zone_id = ?",
                (snap.zone_health.value, snap.zone_id),
            )
            self._conn.commit()

    def is_idempotency_key_committed(self, idempotency_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM inventory_ledger WHERE idempotency_key = ? LIMIT 1",
                (idempotency_key,),
            ).fetchone()
            return row is not None

    def commit_movement_event(self, candidate: MovementCandidate, decision: EvidenceDecision) -> bool:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    """
                    INSERT INTO movement_events (
                        event_id, idempotency_key, event_type, state, detected_at, decided_at,
                        box_entity_id, session_ids_json, source_zone_id, destination_zone_id,
                        boundary_id, quantity, evidence_score, rules_passed_json, rules_failed_json,
                        evidence_refs_json, camera_ids_json, rationale
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(candidate.event_id),
                        candidate.idempotency_key,
                        candidate.event_type.value,
                        EventState.COMMITTED.value,
                        candidate.detected_at.isoformat(),
                        decision.decided_at.isoformat(),
                        str(candidate.box_entity_id) if candidate.box_entity_id else None,
                        json.dumps([str(s) for s in candidate.session_ids]),
                        candidate.source_zone_id,
                        candidate.destination_zone_id,
                        candidate.boundary_id,
                        candidate.quantity,
                        candidate.evidence_score,
                        json.dumps(list(decision.rules_passed)),
                        json.dumps(list(decision.rules_failed)),
                        json.dumps(list(candidate.evidence_refs)),
                        json.dumps(list(candidate.camera_ids)),
                        decision.rationale,
                    ),
                )

                now_iso = decision.decided_at.isoformat()
                box_str = str(candidate.box_entity_id) if candidate.box_entity_id else None
                if candidate.event_type == EventType.INBOUND:
                    self._conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            entry_id, idempotency_key, event_id, zone_id, event_type,
                            delta_qty, box_entity_id, evidence_score, rationale, committed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid4()),
                            candidate.idempotency_key,
                            str(candidate.event_id),
                            candidate.destination_zone_id,
                            EventType.INBOUND.value,
                            candidate.quantity,
                            box_str,
                            candidate.evidence_score,
                            decision.rationale,
                            now_iso,
                        ),
                    )
                elif candidate.event_type == EventType.OUTBOUND:
                    self._conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            entry_id, idempotency_key, event_id, zone_id, event_type,
                            delta_qty, box_entity_id, evidence_score, rationale, committed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid4()),
                            candidate.idempotency_key,
                            str(candidate.event_id),
                            candidate.source_zone_id,
                            EventType.OUTBOUND.value,
                            -candidate.quantity,
                            box_str,
                            candidate.evidence_score,
                            decision.rationale,
                            now_iso,
                        ),
                    )
                elif candidate.event_type == EventType.TRANSFER:
                    # Two atomic ledger legs sharing one event_id
                    self._conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            entry_id, idempotency_key, event_id, zone_id, event_type,
                            delta_qty, box_entity_id, evidence_score, rationale, committed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid4()),
                            f"{candidate.idempotency_key}:OUT",
                            str(candidate.event_id),
                            candidate.source_zone_id,
                            EventType.TRANSFER.value,
                            -candidate.quantity,
                            box_str,
                            candidate.evidence_score,
                            decision.rationale,
                            now_iso,
                        ),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            entry_id, idempotency_key, event_id, zone_id, event_type,
                            delta_qty, box_entity_id, evidence_score, rationale, committed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid4()),
                            f"{candidate.idempotency_key}:IN",
                            str(candidate.event_id),
                            candidate.destination_zone_id,
                            EventType.TRANSFER.value,
                            candidate.quantity,
                            box_str,
                            candidate.evidence_score,
                            decision.rationale,
                            now_iso,
                        ),
                    )

                self._insert_audit_log_unlocked(
                    actor="SYSTEM",
                    action="COMMIT_EVENT",
                    entity_type="movement_event",
                    entity_id=str(candidate.event_id),
                    event_id=candidate.event_id,
                    decision_payload={
                        "event_type": candidate.event_type.value,
                        "source_zone_id": candidate.source_zone_id,
                        "destination_zone_id": candidate.destination_zone_id,
                        "evidence_score": candidate.evidence_score,
                        "rules_passed": list(decision.rules_passed),
                    },
                    evidence_refs=list(candidate.evidence_refs),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def record_unresolved_event(self, candidate: MovementCandidate, decision: EvidenceDecision) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO movement_events (
                    event_id, idempotency_key, event_type, state, detected_at, decided_at,
                    box_entity_id, session_ids_json, source_zone_id, destination_zone_id,
                    boundary_id, quantity, evidence_score, rules_passed_json, rules_failed_json,
                    evidence_refs_json, camera_ids_json, rationale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(candidate.event_id),
                    f"{candidate.idempotency_key}:{decision.state.value}:{candidate.event_id}",
                    candidate.event_type.value,
                    decision.state.value,
                    candidate.detected_at.isoformat(),
                    decision.decided_at.isoformat(),
                    str(candidate.box_entity_id) if candidate.box_entity_id else None,
                    json.dumps([str(s) for s in candidate.session_ids]),
                    candidate.source_zone_id,
                    candidate.destination_zone_id,
                    candidate.boundary_id,
                    candidate.quantity,
                    candidate.evidence_score,
                    json.dumps(list(decision.rules_passed)),
                    json.dumps(list(decision.rules_failed)),
                    json.dumps(list(candidate.evidence_refs)),
                    json.dumps(list(candidate.camera_ids)),
                    decision.rationale,
                ),
            )
            self._insert_audit_log_unlocked(
                actor="SYSTEM",
                action=f"EVENT_{decision.state.value}",
                entity_type="movement_event",
                entity_id=str(candidate.event_id),
                event_id=candidate.event_id,
                decision_payload={
                    "rules_passed": list(decision.rules_passed),
                    "rules_failed": list(decision.rules_failed),
                    "evidence_score": candidate.evidence_score,
                },
                evidence_refs=list(candidate.evidence_refs),
            )
            self._conn.commit()

    def commit_baseline_event(
        self,
        *,
        event_id: UUID,
        baseline_run_id: UUID,
        idempotency_key: str,
        zone_id: str,
        qty: int,
        confidence: float,
        rationale: str,
        evidence_refs: list[str],
        decided_at: datetime,
    ) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                """
                INSERT INTO movement_events (
                    event_id, idempotency_key, event_type, state, detected_at, decided_at,
                    box_entity_id, session_ids_json, source_zone_id, destination_zone_id,
                    boundary_id, quantity, evidence_score, rules_passed_json, rules_failed_json,
                    evidence_refs_json, camera_ids_json, rationale
                ) VALUES (?, ?, 'BASELINE', 'COMMITTED', ?, ?, NULL, '[]', NULL, ?, NULL, ?, ?, ?, '[]', ?, '[]', ?)
                """,
                (
                    str(event_id),
                    idempotency_key,
                    decided_at.isoformat(),
                    decided_at.isoformat(),
                    zone_id,
                    qty,
                    confidence,
                    json.dumps(["IDEMPOTENCY_UNIQUE", "BASELINE_COVERAGE_OK"]),
                    json.dumps(evidence_refs),
                    rationale,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO inventory_ledger (
                    entry_id, idempotency_key, event_id, baseline_run_id, zone_id,
                    event_type, delta_qty, evidence_score, rationale, committed_at
                ) VALUES (?, ?, ?, ?, ?, 'BASELINE', ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    idempotency_key,
                    str(event_id),
                    str(baseline_run_id),
                    zone_id,
                    qty,
                    confidence,
                    rationale,
                    decided_at.isoformat(),
                ),
            )
            self._insert_audit_log_unlocked(
                actor="SYSTEM",
                action="COMMIT_BASELINE",
                entity_type="movement_event",
                entity_id=str(event_id),
                event_id=event_id,
                decision_payload={"zone_id": zone_id, "qty": qty, "confidence": confidence},
                evidence_refs=evidence_refs,
            )
            self._conn.commit()

    def commit_correction_event(
        self,
        *,
        event_id: UUID,
        idempotency_key: str,
        zone_id: str,
        delta_qty: int,
        corrects_entry_id: UUID | None,
        rationale: str,
        evidence_refs: list[str],
        decided_at: datetime,
        actor: str,
        reason_code: str,
    ) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                """
                INSERT INTO movement_events (
                    event_id, idempotency_key, event_type, state, detected_at, decided_at,
                    box_entity_id, session_ids_json, source_zone_id, destination_zone_id,
                    boundary_id, quantity, evidence_score, rules_passed_json, rules_failed_json,
                    evidence_refs_json, camera_ids_json, rationale
                ) VALUES (?, ?, 'CORRECTION', 'COMMITTED', ?, ?, NULL, '[]', NULL, ?, NULL, ?, 1.0, ?, '[]', ?, '[]', ?)
                """,
                (
                    str(event_id),
                    idempotency_key,
                    decided_at.isoformat(),
                    decided_at.isoformat(),
                    zone_id,
                    abs(delta_qty),
                    json.dumps(["APPEND_ONLY_CORRECTION", "AUDIT_RATIONALE_PRESENT"]),
                    json.dumps(evidence_refs),
                    rationale,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO inventory_ledger (
                    entry_id, idempotency_key, event_id, zone_id, event_type,
                    delta_qty, corrects_entry_id, evidence_score, rationale, committed_at
                ) VALUES (?, ?, ?, ?, 'CORRECTION', ?, ?, 1.0, ?, ?)
                """,
                (
                    str(uuid4()),
                    idempotency_key,
                    str(event_id),
                    zone_id,
                    delta_qty,
                    str(corrects_entry_id) if corrects_entry_id else None,
                    rationale,
                    decided_at.isoformat(),
                ),
            )
            self._insert_audit_log_unlocked(
                actor=actor,
                action="COMMIT_CORRECTION",
                entity_type="movement_event",
                entity_id=str(event_id),
                event_id=event_id,
                decision_payload={
                    "zone_id": zone_id,
                    "delta_qty": delta_qty,
                    "reason_code": reason_code,
                    "corrects_entry_id": str(corrects_entry_id) if corrects_entry_id else None,
                },
                evidence_refs=evidence_refs,
            )
            self._conn.commit()

    def open_discrepancy(
        self,
        *,
        discrepancy_type: DiscrepancyType,
        severity: str,
        zone_id: str | None,
        box_entity_id: UUID | None,
        event_id: UUID | None,
        expected_qty: int | None,
        observed_qty: int | None,
        summary: str,
        evidence_refs: list[str],
    ) -> UUID:
        did = uuid4()
        now_iso = utc_now().isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO uncertainty_records (
                    discrepancy_id, discrepancy_type, status, severity, zone_id,
                    box_entity_id, event_id, expected_qty, observed_qty, summary,
                    investigation_notes_json, evidence_refs_json, opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?)
                """,
                (
                    str(did),
                    discrepancy_type.value,
                    DiscrepancyStatus.OPEN.value,
                    severity,
                    zone_id,
                    str(box_entity_id) if box_entity_id else None,
                    str(event_id) if event_id else None,
                    expected_qty,
                    observed_qty,
                    summary,
                    json.dumps(evidence_refs),
                    now_iso,
                ),
            )
            self._insert_audit_log_unlocked(
                actor="SYSTEM",
                action="OPEN_DISCREPANCY",
                entity_type="discrepancy",
                entity_id=str(did),
                event_id=event_id,
                decision_payload={
                    "discrepancy_type": discrepancy_type.value,
                    "severity": severity,
                    "zone_id": zone_id,
                    "summary": summary,
                },
                evidence_refs=evidence_refs,
            )
            self._conn.commit()
        return did

    def update_discrepancy_status(
        self,
        discrepancy_id: UUID,
        status: DiscrepancyStatus,
        note: str | None = None,
        actor: str = "SYSTEM",
    ) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT investigation_notes_json FROM uncertainty_records WHERE discrepancy_id = ?",
                (str(discrepancy_id),),
            ).fetchone()
            if row is None:
                raise KeyError(f"Discrepancy {discrepancy_id} not found")
            notes = json.loads(row["investigation_notes_json"])
            if note:
                notes.append({"ts": utc_now().isoformat(), "actor": actor, "note": note})
            resolved_at = (
                utc_now().isoformat()
                if status in (DiscrepancyStatus.RESOLVED_COMMITTED, DiscrepancyStatus.RESOLVED_NO_CHANGE, DiscrepancyStatus.DISMISSED)
                else None
            )
            self._conn.execute(
                """
                UPDATE uncertainty_records
                SET status = ?, investigation_notes_json = ?, resolved_at = COALESCE(?, resolved_at)
                WHERE discrepancy_id = ?
                """,
                (status.value, json.dumps(notes), resolved_at, str(discrepancy_id)),
            )
            self._insert_audit_log_unlocked(
                actor=actor,
                action="UPDATE_DISCREPANCY",
                entity_type="discrepancy",
                entity_id=str(discrepancy_id),
                event_id=None,
                decision_payload={"status": status.value, "note": note},
                evidence_refs=[],
            )
            self._conn.commit()

    def save_baseline_run(
        self,
        baseline_run_id: UUID,
        started_at: str,
        completed_at: str,
        status: str,
        zone_results: dict[str, Any],
        unobservable_notes: str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO baseline_runs (
                    baseline_run_id, started_at, completed_at, status, zone_results_json, unobservable_notes
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(baseline_run_id),
                    started_at,
                    completed_at,
                    status,
                    json.dumps(zone_results),
                    unobservable_notes,
                ),
            )
            self._conn.commit()

    def save_reconciliation_run(
        self,
        trigger_type: str,
        camera_id: str | None,
        zone_id: str | None,
        outcome: str,
        details: dict[str, Any],
    ) -> UUID:
        rid = uuid4()
        now_iso = utc_now().isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO reconciliation_runs (
                    reconciliation_id, trigger_type, camera_id, zone_id,
                    started_at, completed_at, outcome, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (str(rid), trigger_type, camera_id, zone_id, now_iso, now_iso, outcome, json.dumps(details)),
            )
            self._conn.commit()
        return rid

    def record_audit_log(
        self,
        *,
        action: str,
        entity_type: str,
        entity_id: str,
        event_id: UUID | None,
        decision_payload: dict[str, Any],
        evidence_refs: list[str],
        actor: str = "SYSTEM",
    ) -> None:
        with self._lock:
            self._insert_audit_log_unlocked(
                actor=actor,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                event_id=event_id,
                decision_payload=decision_payload,
                evidence_refs=evidence_refs,
            )
            self._conn.commit()

    def _insert_audit_log_unlocked(
        self,
        *,
        actor: str,
        action: str,
        entity_type: str,
        entity_id: str,
        event_id: UUID | None,
        decision_payload: dict[str, Any],
        evidence_refs: list[str],
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_logs (
                audit_id, actor, action, entity_type, entity_id,
                event_id, decision_payload_json, evidence_refs_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                actor,
                action,
                entity_type,
                entity_id,
                str(event_id) if event_id else None,
                json.dumps(decision_payload),
                json.dumps(evidence_refs),
                utc_now().isoformat(),
            ),
        )

    # ------------------------------------------------------------------
    # Read Queries (Confirmed vs. Observed Separation)
    # ------------------------------------------------------------------

    def get_confirmed_qty(self, zone_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(delta_qty), 0) AS qty FROM inventory_ledger WHERE zone_id = ?",
                (zone_id,),
            ).fetchone()
            return int(row["qty"]) if row else 0

    def get_zone_state(self, zone_id: str) -> ZoneInventoryState:
        with self._lock:
            zrow = self._conn.execute("SELECT * FROM zones WHERE zone_id = ?", (zone_id,)).fetchone()
            if zrow is None:
                raise KeyError(f"Zone '{zone_id}' not found")
            lrow = self._conn.execute(
                "SELECT COALESCE(SUM(delta_qty), 0) AS qty, MAX(committed_at) AS last_at "
                "FROM inventory_ledger WHERE zone_id = ?",
                (zone_id,),
            ).fetchone()
            srow = self._conn.execute(
                "SELECT * FROM inventory_snapshots WHERE zone_id = ? ORDER BY captured_at DESC LIMIT 1",
                (zone_id,),
            ).fetchone()
            drow = self._conn.execute(
                """
                SELECT COUNT(*) AS open_cnt,
                       SUM(CASE WHEN severity IN ('HIGH', 'CRITICAL') THEN 1 ELSE 0 END) AS crit_cnt
                FROM uncertainty_records
                WHERE zone_id = ? AND status IN ('OPEN', 'INVESTIGATING', 'STILL_UNCLEAR')
                """,
                (zone_id,),
            ).fetchone()

            confirmed = int(lrow["qty"]) if lrow else 0
            observed = int(srow["observed_qty"]) if srow else None
            delta = (observed - confirmed) if observed is not None else None
            health_str = srow["zone_health"] if srow else zrow["health"]
            return ZoneInventoryState(
                zone_id=zrow["zone_id"],
                display_name=zrow["display_name"],
                zone_type=zrow["zone_type"],
                zone_health=ZoneHealth(health_str),
                confirmed_qty=confirmed,
                observed_qty=observed,
                observation_delta=delta,
                observed_confidence=float(srow["confidence"]) if srow else None,
                coverage_ratio=float(srow["coverage_ratio"]) if srow else float(zrow["coverage_ratio"]),
                open_discrepancies=int(drow["open_cnt"] or 0),
                critical_discrepancies=int(drow["crit_cnt"] or 0),
                last_ledger_at=lrow["last_at"] if lrow else None,
                last_snapshot_at=srow["captured_at"] if srow else None,
            )

    def list_zone_states(self) -> list[ZoneInventoryState]:
        with self._lock:
            rows = self._conn.execute("SELECT zone_id FROM zones ORDER BY zone_id").fetchall()
        return [self.get_zone_state(r["zone_id"]) for r in rows]

    def list_cameras(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM cameras ORDER BY camera_id").fetchall()
        return [
            {
                "camera_id": r["camera_id"],
                "display_name": r["display_name"],
                "resolution_w": r["resolution_w"],
                "resolution_h": r["resolution_h"],
                "target_fps": r["target_fps"],
                "status": r["status"],
                "last_frame_at": r["last_frame_at"],
                "zone_ids": json.loads(r["zone_ids_json"]),
            }
            for r in rows
        ]

    def list_boxes(self, zone_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if zone_id:
            clauses.append("current_zone_id = ?")
            params.append(zone_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM box_entities {where} ORDER BY last_seen_at DESC", tuple(params)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_events(self, state: str | None = None, event_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if state:
            clauses.append("state = ?")
            params.append(state)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM movement_events {where} ORDER BY detected_at DESC LIMIT ?", tuple(params)
            ).fetchall()
        return [self._row_to_event_dict(r) for r in rows]

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM movement_events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return self._row_to_event_dict(row) if row else None

    def has_recent_exit_event(self, box_entity_id: UUID | None, session_id: UUID | None = None) -> bool:
        with self._lock:
            if box_entity_id is not None:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM movement_events
                    WHERE event_type = 'OUTBOUND' AND state = 'COMMITTED' AND box_entity_id = ?
                    LIMIT 1
                    """,
                    (str(box_entity_id),),
                ).fetchone()
                if row:
                    return True
            if session_id is not None:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM movement_events
                    WHERE event_type = 'OUTBOUND' AND state = 'COMMITTED' AND session_ids_json LIKE ?
                    LIMIT 1
                    """,
                    (f"%{session_id}%",),
                ).fetchone()
                if row:
                    return True
        return False

    def list_ledger(self, zone_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if zone_id:
            sql = "SELECT * FROM inventory_ledger WHERE zone_id = ? ORDER BY entry_seq DESC LIMIT ?"
            params: tuple[Any, ...] = (zone_id, limit)
        else:
            sql = "SELECT * FROM inventory_ledger ORDER BY entry_seq DESC LIMIT ?"
            params = (limit,)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_discrepancies(self, status: str | None = None, zone_id: str | None = None) -> list[DiscrepancyRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if zone_id:
            clauses.append("zone_id = ?")
            params.append(zone_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM uncertainty_records {where} ORDER BY opened_at DESC", tuple(params)
            ).fetchall()
        return [
            DiscrepancyRecord(
                discrepancy_id=UUID(r["discrepancy_id"]),
                discrepancy_type=DiscrepancyType(r["discrepancy_type"]),
                status=DiscrepancyStatus(r["status"]),
                severity=r["severity"],
                zone_id=r["zone_id"],
                box_entity_id=UUID(r["box_entity_id"]) if r["box_entity_id"] else None,
                event_id=UUID(r["event_id"]) if r["event_id"] else None,
                expected_qty=r["expected_qty"],
                observed_qty=r["observed_qty"],
                summary=r["summary"],
                evidence_refs=tuple(json.loads(r["evidence_refs_json"])),
                investigation_notes=tuple(json.loads(r["investigation_notes_json"])),
                opened_at=r["opened_at"],
                resolved_at=r["resolved_at"],
            )
            for r in rows
        ]

    def has_open_count_mismatch(self, zone_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM uncertainty_records
                WHERE zone_id = ? AND discrepancy_type = 'COUNT_MISMATCH'
                  AND status IN ('OPEN', 'INVESTIGATING', 'STILL_UNCLEAR')
                LIMIT 1
                """,
                (zone_id,),
            ).fetchone()
            return row is not None

    def get_flow_analytics(self) -> dict[str, Any]:
        """Aggregate stock added/removed/net/transfers by day, month, and year from the append-only ledger."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT committed_at, event_type, delta_qty FROM inventory_ledger ORDER BY committed_at ASC, entry_seq ASC"
            ).fetchall()

        buckets: dict[str, dict[str, dict[str, int]]] = {
            "day": {},
            "month": {},
            "year": {},
        }
        totals = {"added": 0, "removed": 0, "net": 0, "transfers": 0}

        for r in rows:
            ts = str(r["committed_at"] or "")
            if len(ts) < 10:
                continue
            event_type = str(r["event_type"])
            delta = int(r["delta_qty"])
            keys = {
                "day": ts[:10],
                "month": ts[:7],
                "year": ts[:4],
            }

            if event_type == "TRANSFER":
                # TRANSFER creates two opposing ledger legs (-qty source, +qty dest).
                # Count only the positive leg once so warehouse totals are not double-counted.
                if delta > 0:
                    totals["transfers"] += delta
                    for gran, key in keys.items():
                        b = buckets[gran].setdefault(
                            key, {"added": 0, "removed": 0, "net": 0, "transfers": 0}
                        )
                        b["transfers"] += delta
                continue

            if delta > 0:
                totals["added"] += delta
                totals["net"] += delta
                for gran, key in keys.items():
                    b = buckets[gran].setdefault(
                        key, {"added": 0, "removed": 0, "net": 0, "transfers": 0}
                    )
                    b["added"] += delta
                    b["net"] += delta
            elif delta < 0:
                rem = abs(delta)
                totals["removed"] += rem
                totals["net"] -= rem
                for gran, key in keys.items():
                    b = buckets[gran].setdefault(
                        key, {"added": 0, "removed": 0, "net": 0, "transfers": 0}
                    )
                    b["removed"] += rem
                    b["net"] -= rem

        return {
            "day": [{"period": k, **v} for k, v in sorted(buckets["day"].items())],
            "month": [{"period": k, **v} for k, v in sorted(buckets["month"].items())],
            "year": [{"period": k, **v} for k, v in sorted(buckets["year"].items())],
            "totals": totals,
        }

    def get_analytics(self) -> dict[str, Any]:
        """Compute stock analytics from the append-only ledger, events, snapshots, and discrepancies."""
        zones = self.list_zone_states()
        total_confirmed = sum(z.confirmed_qty for z in zones)
        observed_vals = [z.observed_qty for z in zones if z.observed_qty is not None]
        total_observed = sum(observed_vals) if observed_vals else 0
        conf_vals = [z.observed_confidence for z in zones if z.observed_confidence is not None]
        avg_conf = round(sum(conf_vals) / len(conf_vals), 3) if conf_vals else 0.0

        with self._lock:
            ev_rows = self._conn.execute(
                "SELECT event_type, state, COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty, "
                "AVG(evidence_score) AS avg_score FROM movement_events GROUP BY event_type, state"
            ).fetchall()
            disc_rows = self._conn.execute(
                "SELECT discrepancy_type, severity, COUNT(*) AS cnt FROM uncertainty_records "
                "WHERE status IN ('OPEN', 'INVESTIGATING', 'STILL_UNCLEAR') "
                "GROUP BY discrepancy_type, severity"
            ).fetchall()
            ledger_rows = self._conn.execute(
                "SELECT entry_seq, committed_at, zone_id, event_type, delta_qty "
                "FROM inventory_ledger ORDER BY entry_seq ASC LIMIT 200"
            ).fetchall()

        totals_by_type = {
            "INBOUND": 0,
            "OUTBOUND": 0,
            "TRANSFER": 0,
            "BASELINE": 0,
            "CORRECTION": 0,
        }
        events_committed = 0
        events_unresolved = 0
        events_dup = 0
        scores: list[float] = []
        for r in ev_rows:
            cnt = int(r["cnt"])
            qty = int(r["qty"])
            st = r["state"]
            et = r["event_type"]
            if st == "COMMITTED":
                events_committed += cnt
                if et in totals_by_type:
                    totals_by_type[et] += qty
            elif st in ("UNRESOLVED", "INVESTIGATING", "STILL_UNCLEAR"):
                events_unresolved += cnt
            elif st == "REJECTED_DUPLICATE":
                events_dup += cnt
            if r["avg_score"] is not None:
                scores.append(float(r["avg_score"]))

        disc_by_type: dict[str, int] = {}
        open_disc = 0
        high_crit = 0
        for r in disc_rows:
            cnt = int(r["cnt"])
            open_disc += cnt
            dtype = r["discrepancy_type"]
            disc_by_type[dtype] = disc_by_type.get(dtype, 0) + cnt
            if r["severity"] in ("HIGH", "CRITICAL"):
                high_crit += cnt

        running = 0
        timeline: list[dict[str, Any]] = []
        for r in ledger_rows:
            running += int(r["delta_qty"])
            timeline.append(
                {
                    "seq": int(r["entry_seq"]),
                    "ts": r["committed_at"],
                    "zone_id": r["zone_id"],
                    "event_type": r["event_type"],
                    "delta_qty": int(r["delta_qty"]),
                    "total_confirmed_qty": running,
                }
            )

        denom = max(1, total_confirmed)
        zone_breakdown = [
            {
                "zone_id": z.zone_id,
                "display_name": z.display_name,
                "zone_health": z.zone_health.value,
                "confirmed_qty": z.confirmed_qty,
                "observed_qty": z.observed_qty,
                "share_pct": round((max(0, z.confirmed_qty) / denom) * 100.0, 1) if total_confirmed > 0 else 0.0,
                "open_discrepancies": z.open_discrepancies,
            }
            for z in zones
        ]

        return {
            "total_confirmed_qty": total_confirmed,
            "total_observed_qty": total_observed,
            "net_observation_delta": total_observed - total_confirmed,
            "movement_totals": totals_by_type,
            "events_committed": events_committed,
            "events_unresolved": events_unresolved,
            "events_duplicate_rejected": events_dup,
            "open_discrepancies": open_disc,
            "high_critical_discrepancies": high_crit,
            "discrepancies_by_type": disc_by_type,
            "avg_evidence_score": round(sum(scores) / len(scores), 3) if scores else 0.0,
            "avg_observed_confidence": avg_conf,
            "zone_breakdown": zone_breakdown,
            "ledger_timeline": timeline,
            "flow_by_period": self.get_flow_analytics(),
        }

    def get_camera_analytics(self, camera_id: str) -> dict[str, Any]:
        """Compute analytics strictly scoped to one camera and its assigned zones."""
        with self._lock:
            cam_row = self._conn.execute(
                "SELECT * FROM cameras WHERE camera_id = ?", (camera_id,)
            ).fetchone()
            if cam_row is None:
                raise KeyError(f"Camera '{camera_id}' not found")
            zone_ids: list[str] = json.loads(cam_row["zone_ids_json"])
            ev_rows = self._conn.execute(
                "SELECT * FROM movement_events WHERE camera_ids_json LIKE ? ORDER BY detected_at DESC LIMIT 200",
                (f'%"{camera_id}"%',),
            ).fetchall()
            disc_rows = []
            if zone_ids:
                placeholders = ",".join("?" for _ in zone_ids)
                disc_rows = self._conn.execute(
                    f"SELECT discrepancy_type, severity, status, zone_id, summary, opened_at "
                    f"FROM uncertainty_records WHERE zone_id IN ({placeholders}) "
                    f"AND status IN ('OPEN', 'INVESTIGATING', 'STILL_UNCLEAR') ORDER BY opened_at DESC",
                    tuple(zone_ids),
                ).fetchall()

        zone_states = [self.get_zone_state(zid) for zid in zone_ids]
        totals_by_type = {
            "INBOUND": 0,
            "OUTBOUND": 0,
            "TRANSFER": 0,
            "BASELINE": 0,
            "CORRECTION": 0,
        }
        committed = 0
        unresolved = 0
        dup_rejected = 0
        scores: list[float] = []
        recent_events: list[dict[str, Any]] = []
        for r in ev_rows:
            ev = self._row_to_event_dict(r)
            recent_events.append(ev)
            st = ev["state"]
            et = ev["event_type"]
            if st == "COMMITTED":
                committed += 1
                if et in totals_by_type:
                    totals_by_type[et] += int(ev["quantity"])
            elif st in ("UNRESOLVED", "INVESTIGATING", "STILL_UNCLEAR"):
                unresolved += 1
            elif st == "REJECTED_DUPLICATE":
                dup_rejected += 1
            scores.append(float(ev["evidence_score"]))

        disc_by_type: dict[str, int] = {}
        open_discrepancies: list[dict[str, Any]] = []
        for d in disc_rows:
            dt = d["discrepancy_type"]
            disc_by_type[dt] = disc_by_type.get(dt, 0) + 1
            open_discrepancies.append(dict(d))

        return {
            "camera_id": cam_row["camera_id"],
            "display_name": cam_row["display_name"],
            "status": cam_row["status"],
            "zone_ids": zone_ids,
            "events_total": len(recent_events),
            "events_committed": committed,
            "events_unresolved": unresolved,
            "events_duplicate_rejected": dup_rejected,
            "movement_totals": totals_by_type,
            "avg_evidence_score": round(sum(scores) / len(scores), 3) if scores else 0.0,
            "open_discrepancies_count": len(open_discrepancies),
            "discrepancies_by_type": disc_by_type,
            "open_discrepancies": open_discrepancies[:15],
            "zones": [
                {
                    "zone_id": z.zone_id,
                    "display_name": z.display_name,
                    "zone_health": z.zone_health.value,
                    "confirmed_qty": z.confirmed_qty,
                    "observed_qty": z.observed_qty,
                    "observed_confidence": z.observed_confidence,
                    "coverage_ratio": z.coverage_ratio,
                    "open_discrepancies": z.open_discrepancies,
                }
                for z in zone_states
            ],
            "recent_events": recent_events[:20],
        }

    def list_audit_logs(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_logs ORDER BY audit_seq DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "audit_id": r["audit_id"],
                "actor": r["actor"],
                "action": r["action"],
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "event_id": r["event_id"],
                "decision_payload": json.loads(r["decision_payload_json"]),
                "evidence_refs": json.loads(r["evidence_refs_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def list_identity_history(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if status:
            sql = "SELECT * FROM identity_history WHERE status = ? ORDER BY recorded_at DESC LIMIT ?"
            params: tuple[Any, ...] = (status, limit)
        else:
            sql = "SELECT * FROM identity_history ORDER BY recorded_at DESC LIMIT ?"
            params = (limit,)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [
            {
                "history_id": r["history_id"],
                "session_id": r["session_id"],
                "assigned_box_id": r["assigned_box_id"],
                "status": r["status"],
                "confidence": r["confidence"],
                "margin_to_runner_up": r["margin_to_runner_up"],
                "candidates": json.loads(r["candidates_json"]),
                "reason": r["reason"],
                "recorded_at": r["recorded_at"],
            }
            for r in rows
        ]

    def _row_to_event_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": r["event_id"],
            "idempotency_key": r["idempotency_key"],
            "event_type": r["event_type"],
            "state": r["state"],
            "detected_at": r["detected_at"],
            "decided_at": r["decided_at"],
            "box_entity_id": r["box_entity_id"],
            "session_ids": json.loads(r["session_ids_json"]),
            "source_zone_id": r["source_zone_id"],
            "destination_zone_id": r["destination_zone_id"],
            "boundary_id": r["boundary_id"],
            "quantity": r["quantity"],
            "evidence_score": r["evidence_score"],
            "rules_passed": json.loads(r["rules_passed_json"]),
            "rules_failed": json.loads(r["rules_failed_json"]),
            "evidence_refs": json.loads(r["evidence_refs_json"]),
            "camera_ids": json.loads(r["camera_ids_json"]),
            "rationale": r["rationale"],
        }
