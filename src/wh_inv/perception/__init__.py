"""Homography calibration, ROI zoning, and YOLO11 perception adapter."""

from .geometry import (
    HomographyProjector,
    ZoneMatcher,
    compute_bbox_iou,
    compute_quality_score,
    ground_point_from_detection,
)

__all__ = [
    "HomographyProjector",
    "ZoneMatcher",
    "compute_bbox_iou",
    "compute_quality_score",
    "ground_point_from_detection",
]
