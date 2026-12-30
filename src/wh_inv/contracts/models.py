"""Immutable pipeline data contracts and configuration loader."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml

from .enums import (
    AssociationStatus,
    BoundaryType,
    DiscrepancyStatus,
    DiscrepancyType,
    EventState,
    EventType,
    TrackState,
    ZoneHealth,
    ZoneType,
)


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(tz=UTC)


def _floor_bucket_ts(ts: datetime, bucket_seconds: int = 5) -> int:
    epoch = int(ts.astimezone(UTC).timestamp())
    return epoch - (epoch % bucket_seconds)


def make_movement_idempotency_key(
    event_type: EventType,
    boundary_id: str,
    box_or_track_key: str,
    detected_at: datetime,
    source_zone_id: str | None,
    destination_zone_id: str | None,
    bucket_seconds: int = 5,
) -> str:
    bucket = _floor_bucket_ts(detected_at, bucket_seconds)
    raw = (
        f"{event_type.value}|{boundary_id}|{box_or_track_key}|{bucket}|"
        f"{source_zone_id or ''}|{destination_zone_id or ''}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_baseline_idempotency_key(zone_id: str, baseline_run_id: UUID | str) -> str:
    raw = f"BASELINE|{zone_id}|{baseline_run_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_correction_idempotency_key(
    corrects_entry_id: UUID | str | None,
    zone_id: str,
    reason_code: str,
    revision: str,
) -> str:
    raw = f"CORRECTION|{corrects_entry_id or ''}|{zone_id}|{reason_code}|{revision}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Configuration Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ThresholdsConfig:
    det_conf_high: float = 0.50
    det_conf_low: float = 0.20
    nms_iou: float = 0.55
    max_occlusion_frames: int = 75
    max_occlusion_extend_s: float = 15.0
    stationary_window_s: float = 3.0
    stationary_disp_m: float = 0.12
    sigma_pos_m: float = 0.60
    tau_s: float = 6.0
    max_assoc_gap_s: float = 10.0
    t_confirm: float = 0.78
    t_candidate: float = 0.55
    t_margin: float = 0.12
    dedup_radius_m: float = 0.45
    count_window_s: float = 3.0
    reconcile_interval_s: float = 60.0
    reconcile_persistence_windows: int = 3
    sync_window_ms: int = 66
    max_wait_ms: int = 120


@dataclass(frozen=True)
class CameraConfig:
    camera_id: str
    display_name: str
    stream_uri_env_key: str
    resolution_w: int
    resolution_h: int
    target_fps: float = 15.0
    homography_matrix: tuple[tuple[float, float, float], ...] | None = None
    zone_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ZoneConfig:
    zone_id: str
    display_name: str
    zone_type: ZoneType
    floor_polygon_m: tuple[tuple[float, float], ...]
    adjacent_zone_ids: tuple[str, ...] = ()
    coverage_ratio: float = 1.0
    min_baseline_conf: float = 0.80


@dataclass(frozen=True)
class BoundaryConfig:
    boundary_id: str
    display_name: str
    boundary_type: BoundaryType
    from_zone_id: str | None
    to_zone_id: str | None
    segment_floor_m: tuple[tuple[float, float], tuple[float, float]]
    direction_vector: tuple[float, float]
    hysteresis_m: float = 0.35
    min_dwell_ms: int = 500
    min_evidence_score: float = 0.78
    camera_ids: tuple[str, ...] = ()
    active: bool = True


@dataclass(frozen=True)
class WarehouseConfig:
    warehouse_id: str
    cameras: tuple[CameraConfig, ...]
    zones: tuple[ZoneConfig, ...]
    boundaries: tuple[BoundaryConfig, ...]
    thresholds: ThresholdsConfig = field(default_factory=ThresholdsConfig)

    def zone_map(self) -> dict[str, ZoneConfig]:
        return {z.zone_id: z for z in self.zones}

    def camera_map(self) -> dict[str, CameraConfig]:
        return {c.camera_id: c for c in self.cameras}

    def boundary_map(self) -> dict[str, BoundaryConfig]:
        return {b.boundary_id: b for b in self.boundaries}

    def cameras_for_zone(self, zone_id: str) -> tuple[CameraConfig, ...]:
        return tuple(c for c in self.cameras if zone_id in c.zone_ids)

    @classmethod
    def from_yaml(cls, path: str | Path) -> WarehouseConfig:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        sys_cfg = data.get("system", {})
        thr_cfg = data.get("thresholds", {})
        thresholds = ThresholdsConfig(
            **{k: v for k, v in thr_cfg.items() if k in ThresholdsConfig.__dataclass_fields__},
            sync_window_ms=int(sys_cfg.get("sync_window_ms", thr_cfg.get("sync_window_ms", 66))),
            max_wait_ms=int(sys_cfg.get("max_wait_ms", thr_cfg.get("max_wait_ms", 120))),
        )
        cameras = tuple(
            CameraConfig(
                camera_id=c["camera_id"],
                display_name=c["display_name"],
                stream_uri_env_key=c.get("stream_uri_env_key", f"{c['camera_id'].upper()}_RTSP"),
                resolution_w=int(c["resolution_w"]),
                resolution_h=int(c["resolution_h"]),
                target_fps=float(c.get("target_fps", 15.0)),
                homography_matrix=(
                    tuple(tuple(float(x) for x in row) for row in c["homography_matrix"])
                    if c.get("homography_matrix") is not None
                    else None
                ),
                zone_ids=tuple(c.get("zone_ids", ())),
            )
            for c in data.get("cameras", [])
        )
        zones = tuple(
            ZoneConfig(
                zone_id=z["zone_id"],
                display_name=z["display_name"],
                zone_type=ZoneType(z["zone_type"]),
                floor_polygon_m=tuple((float(p[0]), float(p[1])) for p in z["floor_polygon_m"]),
                adjacent_zone_ids=tuple(z.get("adjacent_zone_ids", ())),
                coverage_ratio=float(z.get("coverage_ratio", 1.0)),
                min_baseline_conf=float(z.get("min_baseline_conf", 0.80)),
            )
            for z in data.get("zones", [])
        )
        boundaries = tuple(
            BoundaryConfig(
                boundary_id=b["boundary_id"],
                display_name=b["display_name"],
                boundary_type=BoundaryType(b["boundary_type"]),
                from_zone_id=b.get("from_zone_id"),
                to_zone_id=b.get("to_zone_id"),
                segment_floor_m=(
                    (float(b["segment_floor_m"][0][0]), float(b["segment_floor_m"][0][1])),
                    (float(b["segment_floor_m"][1][0]), float(b["segment_floor_m"][1][1])),
                ),
                direction_vector=(float(b["direction_vector"][0]), float(b["direction_vector"][1])),
                hysteresis_m=float(b.get("hysteresis_m", 0.35)),
                min_dwell_ms=int(b.get("min_dwell_ms", 500)),
                min_evidence_score=float(b.get("min_evidence_score", 0.78)),
                camera_ids=tuple(b.get("camera_ids", ())),
                active=bool(b.get("active", True)),
            )
            for b in data.get("virtual_boundaries", [])
        )
        return cls(
            warehouse_id=str(sys_cfg.get("warehouse_id", "wh_local_01")),
            cameras=cameras,
            zones=zones,
            boundaries=boundaries,
            thresholds=thresholds,
        )


# ---------------------------------------------------------------------------
# Pipeline Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FramePacket:
    camera_id: str
    frame_seq: int
    captured_at: datetime
    received_at: datetime
    width: int
    height: int
    image_ref: str
    decode_latency_ms: float = 0.0
    is_keyframe: bool = True


@dataclass(frozen=True)
class WorldPoint:
    x_m: float
    y_m: float
    z_m: float = 0.0
    projection_error_m: float = 0.0


@dataclass(frozen=True)
class SyncedFrameBatch:
    batch_id: UUID
    reference_ts: datetime
    max_skew_ms: float
    frames: tuple[FramePacket, ...]
    missing_camera_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Detection:
    detection_id: UUID
    camera_id: str
    frame_seq: int
    captured_at: datetime
    class_id: int
    class_name: str
    confidence: float
    bbox_xyxy: tuple[float, float, float, float]
    mask_polygon_px: tuple[tuple[float, float], ...] | None = None
    ground_point_px: tuple[float, float] = (0.0, 0.0)
    world_point: WorldPoint | None = None
    zone_ids: tuple[str, ...] = ()
    occlusion_ratio: float = 0.0
    appearance_vec: tuple[float, ...] | None = None
    quality_score: float = 1.0


@dataclass(frozen=True)
class LocalTrackObservation:
    session_id: UUID
    camera_id: str
    local_track_id: int
    state: TrackState
    first_seen_at: datetime
    last_seen_at: datetime
    detection: Detection
    velocity_mps: tuple[float, float] | None = None
    age_frames: int = 1
    missed_frames: int = 0
    is_stationary: bool = False


@dataclass(frozen=True)
class IdentityCandidate:
    box_entity_id: UUID
    score: float
    spatial_score: float
    temporal_score: float
    appearance_score: float | None
    geometry_score: float
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class IdentityAssignment:
    assignment_id: UUID
    session_id: UUID
    camera_id: str
    observed_at: datetime
    status: AssociationStatus
    assigned_box_id: UUID | None
    candidates: tuple[IdentityCandidate, ...]
    confidence: float
    margin_to_runner_up: float | None = None


@dataclass(frozen=True)
class ZoneOccupancySnapshot:
    snapshot_id: UUID
    zone_id: str
    captured_at: datetime
    zone_health: ZoneHealth
    observed_qty: int
    deduplicated_box_ids: tuple[str, ...]
    unassociated_count: int
    occluded_track_count: int
    contributing_cameras: tuple[str, ...]
    missing_cameras: tuple[str, ...]
    confidence: float
    coverage_ratio: float


@dataclass(frozen=True)
class MovementCandidate:
    event_id: UUID
    idempotency_key: str
    event_type: EventType
    detected_at: datetime
    box_entity_id: UUID | None
    session_ids: tuple[UUID, ...]
    source_zone_id: str | None
    destination_zone_id: str | None
    boundary_id: str
    crossing_direction: str
    quantity: int = 1
    evidence_score: float = 0.0
    evidence_refs: tuple[str, ...] = ()
    camera_ids: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvidenceDecision:
    event_id: UUID
    idempotency_key: str
    state: EventState
    should_commit: bool
    evidence_score: float
    rules_passed: tuple[str, ...]
    rules_failed: tuple[str, ...]
    discrepancy_type: DiscrepancyType | None
    rationale: str
    decided_at: datetime


@dataclass(frozen=True)
class ZoneInventoryState:
    zone_id: str
    display_name: str
    zone_type: str
    zone_health: ZoneHealth
    confirmed_qty: int
    observed_qty: int | None
    observation_delta: int | None
    observed_confidence: float | None
    coverage_ratio: float
    open_discrepancies: int
    critical_discrepancies: int
    last_ledger_at: str | None
    last_snapshot_at: str | None


@dataclass(frozen=True)
class DiscrepancyRecord:
    discrepancy_id: UUID
    discrepancy_type: DiscrepancyType
    status: DiscrepancyStatus
    severity: str
    zone_id: str | None
    box_entity_id: UUID | None
    event_id: UUID | None
    expected_qty: int | None
    observed_qty: int | None
    summary: str
    evidence_refs: tuple[str, ...] = ()
    investigation_notes: tuple[dict[str, Any], ...] = ()
    opened_at: str = ""
    resolved_at: str | None = None


@dataclass(frozen=True)
class InvestigationResult:
    discrepancy_id: UUID
    status: DiscrepancyStatus
    outcome_summary: str
    linked_event_id: UUID | None = None
    notes: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class BaselineReport:
    baseline_run_id: UUID
    status: str
    started_at: str
    completed_at: str
    zone_results: dict[str, dict[str, Any]]
    unobservable_notes: str | None = None


def new_uuid() -> UUID:
    return uuid4()
