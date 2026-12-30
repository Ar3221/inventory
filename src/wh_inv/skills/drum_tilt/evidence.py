"""Evidence snapshot saver & visual overlay renderer for DRUM_01 / DRUM_02 / DRUM_03."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from .models import DrumConfig, DrumState, DrumTrackingState

# BGR colors for state overlays
_STATE_COLORS: dict[DrumState, tuple[int, int, int]] = {
    DrumState.UPRIGHT: (55, 160, 40),          # Green
    DrumState.UPRIGHT_CONFIRMED: (55, 160, 40),
    DrumState.TILT_CANDIDATE: (0, 175, 230),   # Amber
    DrumState.ROTATING: (0, 140, 255),         # Orange
    DrumState.TILTED_CONFIRMED: (46, 34, 207), # Red
    DrumState.RETURNING: (186, 57, 102),       # Purple
    DrumState.OCCLUDED: (130, 130, 130),       # Gray
    DrumState.UNKNOWN: (110, 110, 110),        # Dark Gray
}


def draw_drum_overlay(
    frame: np.ndarray,
    drums: tuple[DrumConfig, ...],
    states: dict[str, DrumTrackingState],
    daily_total: int,
    polygons: dict[str, list[tuple[float, float]]] | None = None,
    camera_label: str = "dhoop plant",
    model_ready: bool = False,
) -> np.ndarray:
    canvas = frame.copy()
    h, w = canvas.shape[:2]

    # Top banner
    cv2.rectangle(canvas, (0, 0), (w, 40), (24, 30, 38), -1)
    mode_txt = "YOLO26-SEG ACTIVE" if model_ready else "AWAITING CUSTOM WEIGHTS"
    cv2.putText(
        canvas,
        f"{camera_label}  |  DAILY TOTAL: {daily_total}  |  {mode_txt}",
        (14, 26),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (240, 246, 252),
        2,
        cv2.LINE_AA,
    )

    for cfg in drums:
        st = states.get(cfg.drum_id)
        dstate = st.current_state if st else DrumState.UNKNOWN
        color = _STATE_COLORS.get(dstate, (120, 120, 120))

        x1, y1 = int(cfg.roi_norm[0] * w), int(cfg.roi_norm[1] * h)
        x2, y2 = int(cfg.roi_norm[2] * w), int(cfg.roi_norm[3] * h)
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)

        # Draw pivot point marker
        px, py = int(cfg.pivot_norm[0] * w), int(cfg.pivot_norm[1] * h)
        cv2.circle(canvas, (px, py), 6, (255, 255, 255), -1)
        cv2.circle(canvas, (px, py), 4, color, -1)

        # Draw segmentation polygon if provided
        if polygons and cfg.drum_id in polygons and len(polygons[cfg.drum_id]) >= 3:
            pts = np.asarray(polygons[cfg.drum_id], dtype=np.int32)
            cv2.polylines(canvas, [pts], True, color, 2)

        ang_txt = (
            f"{st.angular_displacement:+.1f} deg"
            if (st and st.angular_displacement is not None)
            else "N/A"
        )
        conf_txt = f"{st.confidence:.2f}" if st else "0.00"
        label = f"{cfg.drum_id} [{dstate.value}] {ang_txt} ({conf_txt})"
        cv2.putText(
            canvas,
            label,
            (x1 + 4, max(56, y1 - 8)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            color,
            2,
            cv2.LINE_AA,
        )
    return canvas


def save_evidence_image(
    base_dir: str | Path,
    event_date: str,
    event_id: str,
    frame: np.ndarray,
) -> str:
    target_dir = Path(base_dir) / event_date
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{event_id}.jpg"
    cv2.imwrite(str(out_path), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    return str(out_path)
