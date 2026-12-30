"""Data models and YAML loader for Pouch Manufacturing counting (CONE 2 & CONE 3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

IST = ZoneInfo("Asia/Kolkata")


def local_date_str(ts: datetime, tz_name: str = "Asia/Kolkata") -> str:
    return ts.astimezone(ZoneInfo(tz_name)).date().isoformat()


@dataclass(frozen=True)
class PouchCameraConfig:
    camera_id: str
    display_name: str
    rtsp_uri_env_key: str
    nvr_channel: str
    resolution_w: int
    resolution_h: int
    chute_roi_norm: tuple[float, float, float, float]
    count_line_y_norm: float
    min_pouch_area_px: int = 140
    max_pouch_area_px: int = 6500
    min_brightness: int = 165
    cooldown_s: float = 0.8


@dataclass(frozen=True)
class PouchSystemConfig:
    timezone: str
    evidence_dir: str
    target_fps: float
    cameras: tuple[PouchCameraConfig, ...]

    def camera_map(self) -> dict[str, PouchCameraConfig]:
        return {c.camera_id: c for c in self.cameras}

    @classmethod
    def from_yaml(cls, path: str | Path) -> PouchSystemConfig:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        sys_cfg = data.get("system", {})
        cameras = tuple(
            PouchCameraConfig(
                camera_id=str(c["camera_id"]),
                display_name=str(c.get("display_name", c["camera_id"])),
                rtsp_uri_env_key=str(c["rtsp_uri_env_key"]),
                nvr_channel=str(c.get("nvr_channel", "")),
                resolution_w=int(c.get("resolution_w", 2560)),
                resolution_h=int(c.get("resolution_h", 1440)),
                chute_roi_norm=tuple(float(x) for x in c["chute_roi_norm"]),  # type: ignore[arg-type]
                count_line_y_norm=float(c["count_line_y_norm"]),
                min_pouch_area_px=int(c.get("min_pouch_area_px", 140)),
                max_pouch_area_px=int(c.get("max_pouch_area_px", 6500)),
                min_brightness=int(c.get("min_brightness", 165)),
                cooldown_s=float(c.get("cooldown_s", 0.8)),
            )
            for c in data["cameras"]
        )
        return cls(
            timezone=str(sys_cfg.get("timezone", "Asia/Kolkata")),
            evidence_dir=str(sys_cfg.get("evidence_dir", "data/evidence/pouches")),
            target_fps=float(sys_cfg.get("target_fps", 4.0)),
            cameras=cameras,
        )


@dataclass(frozen=True)
class PouchEventRecord:
    event_id: str
    camera_id: str
    event_date: str
    detected_at: str
    quantity: int = 1
    confidence: float = 0.0
    method: str = "chute_line_crossing"


@dataclass(frozen=True)
class PouchDailySummary:
    date: str
    cone_2_count: int
    cone_3_count: int
    combined_count: int
    last_updated: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "cone_2_count": self.cone_2_count,
            "cone_3_count": self.cone_3_count,
            "combined_count": self.combined_count,
            "last_updated": self.last_updated,
        }
