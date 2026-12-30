"""Pivot-based 2D->calibrated rotation estimator for rectangular metal drums."""

from __future__ import annotations

import math
from typing import Sequence

import numpy as np

from .models import DrumConfig, OrientationEstimate


def wrap_angle_deg(angle_deg: float) -> float:
    """Wrap any angle into the canonical range [-180.0, 180.0)."""
    wrapped = (angle_deg + 180.0) % 360.0 - 180.0
    return float(wrapped)


def angular_delta_deg(current_deg: float, reference_deg: float) -> float:
    """Signed shortest angular displacement (current - reference) in [-180, 180)."""
    return wrap_angle_deg(current_deg - reference_deg)


class PivotOrientationEstimator:
    """Estimates drum rotation around its calibrated hinge/pivot using segmentation mask or landmarks.

    Because CCTV provides a 2D projection of a 3D rotation, `image_to_physical_scale` maps
    apparent image-plane angular change to calibrated physical rotation degrees.
    """

    def __init__(self, config: DrumConfig) -> None:
        self._cfg = config
        self._last_delta: float | None = None

    def pivot_px(self, frame_w: int, frame_h: int) -> tuple[float, float]:
        return (self._cfg.pivot_norm[0] * frame_w, self._cfg.pivot_norm[1] * frame_h)

    def estimate_from_polygon(
        self,
        polygon_px: Sequence[tuple[float, float]],
        frame_w: int,
        frame_h: int,
        det_confidence: float,
    ) -> OrientationEstimate:
        pivot = self.pivot_px(frame_w, frame_h)
        if len(polygon_px) < 3 or det_confidence <= 0.0:
            return OrientationEstimate(
                drum_id=self._cfg.drum_id,
                current_orientation_deg=None,
                delta_angle_deg=None,
                direction="UNKNOWN",
                confidence=0.0,
                pivot_px=pivot,
                method="insufficient_geometry",
            )

        pts = np.asarray(polygon_px, dtype=np.float64)
        # Compute centroid vector from calibrated pivot -> drum body centroid
        centroid = pts.mean(axis=0)
        vx = float(centroid[0] - pivot[0])
        vy = float(centroid[1] - pivot[1])
        dist = math.hypot(vx, vy)
        if dist < 5.0:
            # Fallback to principal axis (PCA) of polygon vertices if pivot overlaps centroid
            centered = pts - centroid
            cov = np.cov(centered.T)
            eigvals, eigvecs = np.linalg.eigh(cov)
            major = eigvecs[:, int(np.argmax(eigvals))]
            vx, vy = float(major[0]), float(major[1])
            method = "pca_fallback"
            geom_conf = 0.65
        else:
            method = "pivot_centroid"
            geom_conf = min(1.0, dist / 60.0)

        current_deg = math.degrees(math.atan2(vy, vx))
        raw_delta = angular_delta_deg(current_deg, self._cfg.upright_reference_angle_deg)
        calibrated_delta = wrap_angle_deg(raw_delta * self._cfg.image_to_physical_scale)

        if self._last_delta is None or abs(calibrated_delta - self._last_delta) < 1.0:
            direction = "STATIONARY"
        else:
            direction = "CW" if angular_delta_deg(calibrated_delta, self._last_delta) > 0 else "CCW"
        self._last_delta = calibrated_delta

        conf = float(max(0.0, min(1.0, det_confidence * (0.4 + 0.6 * geom_conf))))
        return OrientationEstimate(
            drum_id=self._cfg.drum_id,
            current_orientation_deg=round(current_deg, 2),
            delta_angle_deg=round(calibrated_delta, 2),
            direction=direction,
            confidence=round(conf, 3),
            pivot_px=pivot,
            body_vector=(round(vx, 2), round(vy, 2)),
            method=method,
        )

    def estimate_from_angle(
        self,
        current_orientation_deg: float,
        confidence: float,
        frame_w: int = 1920,
        frame_h: int = 1080,
    ) -> OrientationEstimate:
        """Direct orientation entry point used by replay tests and keypoint/IMU calibration."""
        pivot = self.pivot_px(frame_w, frame_h)
        raw_delta = angular_delta_deg(current_orientation_deg, self._cfg.upright_reference_angle_deg)
        delta = wrap_angle_deg(raw_delta * self._cfg.image_to_physical_scale)
        if self._last_delta is None or abs(delta - self._last_delta) < 1.0:
            direction = "STATIONARY"
        else:
            direction = "CW" if angular_delta_deg(delta, self._last_delta) > 0 else "CCW"
        self._last_delta = delta
        return OrientationEstimate(
            drum_id=self._cfg.drum_id,
            current_orientation_deg=round(wrap_angle_deg(current_orientation_deg), 2),
            delta_angle_deg=round(delta, 2),
            direction=direction,
            confidence=round(max(0.0, min(1.0, confidence)), 3),
            pivot_px=pivot,
            method="direct_angle",
        )
