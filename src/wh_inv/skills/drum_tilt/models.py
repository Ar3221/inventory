"""Data models, enums, and YAML config loader for the Drum Tilt Detection skill."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

IST = ZoneInfo("Asia/Kolkata")


class DrumState(StrEnum):
    UPRIGHT = "UPRIGHT"
    TILT_CANDIDATE = "TILT_CANDIDATE"
    ROTATING = "ROTATING"
    TILTED_CONFIRMED = "TILTED_CONFIRMED"
    RETURNING = "RETURNING"
    UPRIGHT_CONFIRMED = "UPRIGHT_CONFIRMED"
    OCCLUDED = "OCCLUDED"
    UNKNOWN = "UNKNOWN"


def make_tilt_event_idempotency_key(
    drum_id: str,
    event_start_ts: datetime,
    calibration_version: str,
) -> str:
    """Deterministic key ensuring one physical rotation cycle commits at most once."""
    bucket_s = int(event_start_ts.timestamp())
    raw = f"DRUM_TILT|{drum_id}|{bucket_s}|{calibration_version}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def local_date_str(ts: datetime, tz_name: str = "Asia/Kolkata") -> str:
    """Convert any aware timestamp into YYYY-MM-DD in the warehouse timezone."""
    return ts.astimezone(ZoneInfo(tz_name)).date().isoformat()


@dataclass(frozen=True)
class DrumConfig:
    drum_id: str
    display_name: str
    camera_id: str
    roi_norm: tuple[float, float, float, float]  # [x1, y1, x2, y2] in [0, 1]
    pivot_norm: tuple[float, float]              # [px, py] in [0, 1]
    upright_reference_angle_deg: float = 0.0
    tilt_direction: str = "ANY"                  # "CW" | "CCW" | "ANY"
    tilt_threshold_deg: float = 28.0
    reset_threshold_deg: float = 12.0
    image_to_physical_scale: float = 1.0
    smoothing_alpha: float = 0.35
    candidate_persist_s: float = 0.4
    confirm_persist_s: float = 0.8
    upright_persist_s: float = 1.0
    min_confidence: float = 0.50
    occlusion_grace_s: float = 10.0
    enabled: bool = True
    calibration_version: str = "cal-v0-screenshot"


@dataclass(frozen=True)
class DrumSystemConfig:
    camera_id: str
    display_name: str
    rtsp_uri_env_key: str
    timezone: str
    resolution_w: int
    resolution_h: int
    target_fps: float
    evidence_dir: str
    frame_buffer_size: int
    model_family: str
    base_weights: str
    custom_weights_env_key: str
    model_version: str
    min_detection_conf: float
    drums: tuple[DrumConfig, ...]

    def drum_map(self) -> dict[str, DrumConfig]:
        return {d.drum_id: d for d in self.drums}

    @classmethod
    def from_yaml(cls, path: str | Path) -> DrumSystemConfig:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        cam = data["camera"]
        mdl = data.get("model", {})
        camera_id = str(cam["camera_id"])
        drums = tuple(
            DrumConfig(
                drum_id=str(d["drum_id"]),
                display_name=str(d.get("display_name", d["drum_id"])),
                camera_id=camera_id,
                roi_norm=tuple(float(x) for x in d["roi_norm"]),  # type: ignore[arg-type]
                pivot_norm=tuple(float(x) for x in d["pivot_norm"]),  # type: ignore[arg-type]
                upright_reference_angle_deg=float(d.get("upright_reference_angle_deg", 0.0)),
                tilt_direction=str(d.get("tilt_direction", "ANY")),
                tilt_threshold_deg=float(d.get("tilt_threshold_deg", 28.0)),
                reset_threshold_deg=float(d.get("reset_threshold_deg", 12.0)),
                image_to_physical_scale=float(d.get("image_to_physical_scale", 1.0)),
                smoothing_alpha=float(d.get("smoothing_alpha", 0.35)),
                candidate_persist_s=float(d.get("candidate_persist_s", 0.4)),
                confirm_persist_s=float(d.get("confirm_persist_s", 0.8)),
                upright_persist_s=float(d.get("upright_persist_s", 1.0)),
                min_confidence=float(d.get("min_confidence", 0.50)),
                occlusion_grace_s=float(d.get("occlusion_grace_s", 10.0)),
                enabled=bool(d.get("enabled", True)),
                calibration_version=str(d.get("calibration_version", "cal-v0-screenshot")),
            )
            for d in data["drums"]
        )
        return cls(
            camera_id=camera_id,
            display_name=str(cam.get("display_name", camera_id)),
            rtsp_uri_env_key=str(cam.get("rtsp_uri_env_key", "DRUM_CAM_RTSP_URI")),
            timezone=str(cam.get("timezone", "Asia/Kolkata")),
            resolution_w=int(cam.get("resolution_w", 1920)),
            resolution_h=int(cam.get("resolution_h", 1080)),
            target_fps=float(cam.get("target_fps", 4.0)),
            evidence_dir=str(cam.get("evidence_dir", "data/evidence/drum_tilt")),
            frame_buffer_size=int(cam.get("frame_buffer_size", 16)),
            model_family=str(mdl.get("family", "yolo26")),
            base_weights=str(mdl.get("base_weights", "yolo26n-seg.pt")),
            custom_weights_env_key=str(mdl.get("custom_weights_env_key", "DRUM_YOLO_WEIGHTS")),
            model_version=str(mdl.get("model_version", "untrained-v0")),
            min_detection_conf=float(mdl.get("min_detection_conf", 0.45)),
            drums=drums,
        )


@dataclass(frozen=True)
class OrientationEstimate:
    drum_id: str
    current_orientation_deg: float | None
    delta_angle_deg: float | None
    direction: str  # "CW" | "CCW" | "STATIONARY" | "UNKNOWN"
    confidence: float
    pivot_px: tuple[float, float]
    body_vector: tuple[float, float] | None = None
    method: str = "pivot_pca"


@dataclass(frozen=True)
class DrumTrackingState:
    drum_id: str
    current_state: DrumState
    current_orientation: float | None
    angular_displacement: float | None
    last_observed_timestamp: str | None
    confidence: float
    active_track_id: str | None = None
    last_confirmed_event_id: str | None = None


@dataclass(frozen=True)
class TiltEventRecord:
    event_id: str
    idempotency_key: str
    drum_id: str
    event_date: str                 # YYYY-MM-DD in Asia/Kolkata
    event_start_timestamp: str
    event_confirmation_timestamp: str
    event_end_timestamp: str | None
    maximum_angular_displacement: float
    confidence: float
    evidence_image_path: str | None
    evidence_video_path: str | None
    calibration_version: str
    model_version: str
    event_status: str = "CONFIRMED"


@dataclass(frozen=True)
class DailySummary:
    date: str
    drum_01_count: int
    drum_02_count: int
    drum_03_count: int
    combined_count: int
    last_updated: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "drum_01_count": self.drum_01_count,
            "drum_02_count": self.drum_02_count,
            "drum_03_count": self.drum_03_count,
            "combined_count": self.combined_count,
            "last_updated": self.last_updated,
        }


@dataclass(frozen=True)
class CameraHealthRecord:
    camera_id: str
    connection_status: str  # ONLINE | DEGRADED | OFFLINE | RECONNECTING
    last_frame_timestamp: str | None
    frame_rate: float
    dropped_frames: int
    health_status: str      # HEALTHY | STALE | UNAVAILABLE
