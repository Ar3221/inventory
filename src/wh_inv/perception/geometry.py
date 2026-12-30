"""Floor-plane homography projection, Shapely zone lookup, and quality scoring."""

from __future__ import annotations

import numpy as np
from shapely.geometry import Point, Polygon

from wh_inv.contracts import WorldPoint, ZoneConfig


class HomographyProjector:
    """Projects 2D image ground-contact points into warehouse floor coordinates (meters)."""

    def __init__(self, matrix_3x3: tuple[tuple[float, float, float], ...] | None) -> None:
        if matrix_3x3 is None:
            self._h = None
        else:
            self._h = np.asarray(matrix_3x3, dtype=np.float64)
            if self._h.shape != (3, 3):
                raise ValueError(f"Homography matrix must be 3x3, got {self._h.shape}")

    def project(self, u_px: float, v_px: float, projection_error_m: float = 0.0) -> WorldPoint | None:
        if self._h is None:
            return None
        vec = np.array([u_px, v_px, 1.0], dtype=np.float64)
        out = self._h @ vec
        if abs(out[2]) < 1e-9:
            return None
        return WorldPoint(
            x_m=float(out[0] / out[2]),
            y_m=float(out[1] / out[2]),
            z_m=0.0,
            projection_error_m=projection_error_m,
        )


class ZoneMatcher:
    """Maps warehouse floor coordinates to configured zone polygons."""

    def __init__(self, zones: tuple[ZoneConfig, ...]) -> None:
        self._polys: dict[str, Polygon] = {
            z.zone_id: Polygon(z.floor_polygon_m) for z in zones if len(z.floor_polygon_m) >= 3
        }

    def zones_for_point(self, wp: WorldPoint | None) -> tuple[str, ...]:
        if wp is None:
            return ()
        pt = Point(wp.x_m, wp.y_m)
        matched = [zid for zid, poly in self._polys.items() if poly.covers(pt)]
        return tuple(sorted(matched))

    def contains(self, zone_id: str, wp: WorldPoint | None) -> bool:
        if wp is None or zone_id not in self._polys:
            return False
        return bool(self._polys[zone_id].covers(Point(wp.x_m, wp.y_m)))


def ground_point_from_detection(
    bbox_xyxy: tuple[float, float, float, float],
    mask_polygon_px: tuple[tuple[float, float], ...] | None = None,
) -> tuple[float, float]:
    """Prefer lowest mask vertices centroid when YOLO11-seg mask is present; fallback to bbox bottom-center."""
    if mask_polygon_px:
        max_y = max(pt[1] for pt in mask_polygon_px)
        bottom_pts = [pt for pt in mask_polygon_px if pt[1] >= max_y - 4.0]
        if bottom_pts:
            avg_x = sum(pt[0] for pt in bottom_pts) / len(bottom_pts)
            avg_y = sum(pt[1] for pt in bottom_pts) / len(bottom_pts)
            return (float(avg_x), float(avg_y))
    x1, _, x2, y2 = bbox_xyxy
    return (float((x1 + x2) * 0.5), float(y2))


def compute_bbox_iou(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    denom = area_a + area_b - inter
    return float(inter / denom) if denom > 0.0 else 0.0


def compute_quality_score(
    det_conf: float,
    occlusion_ratio: float,
    size_factor: float = 1.0,
    sharpness_factor: float = 1.0,
) -> float:
    score = det_conf * (1.0 - 0.5 * max(0.0, min(1.0, occlusion_ratio))) * size_factor * sharpness_factor
    return float(max(0.0, min(1.0, score)))
