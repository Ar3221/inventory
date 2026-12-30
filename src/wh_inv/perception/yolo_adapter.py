"""Optional YOLO26 / YOLO26-seg runner (with YOLO11 fallback; requires `ultralytics`)."""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from wh_inv.contracts import CameraConfig, Detection, ThresholdsConfig, ZoneConfig

from .geometry import (
    HomographyProjector,
    ZoneMatcher,
    compute_quality_score,
    ground_point_from_detection,
)


class YoloPerceptionAdapter:
    """Adapter around Ultralytics YOLO26 / YOLO26-seg models (also supports YOLO11 fallback).

    YOLO26 runs native end-to-end NMS-free inference by default, so `nms_free=True` omits
    the NMS IoU post-processing threshold unless running a legacy NMS-based model (e.g., YOLO11).
    """

    def __init__(
        self,
        model_path: str = "yolo26s-seg.pt",
        cameras: tuple[CameraConfig, ...] = (),
        zones: tuple[ZoneConfig, ...] = (),
        thresholds: ThresholdsConfig | None = None,
        target_classes: tuple[str, ...] = ("box", "suitcase", "backpack", "package", "crate"),
        nms_free: bool | None = None,
    ) -> None:
        try:
            from ultralytics import YOLO  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "ultralytics is not installed. Install optional extra `pip install -e .[vision]`."
            ) from exc

        self._model_path = model_path
        self._model = YOLO(model_path)
        self._thresholds = thresholds or ThresholdsConfig()
        self._target_classes = set(target_classes)
        self._nms_free = (
            ("yolo26" in model_path.lower()) if nms_free is None else nms_free
        )
        self._projectors = {c.camera_id: HomographyProjector(c.homography_matrix) for c in cameras}
        self._zone_matcher = ZoneMatcher(zones)

    @property
    def model_path(self) -> str:
        return self._model_path

    @property
    def nms_free(self) -> bool:
        return self._nms_free

    def infer_frame(
        self,
        camera_id: str,
        frame_bgr: object,
        frame_seq: int,
        captured_at: datetime,
    ) -> list[Detection]:
        predict_kwargs: dict[str, object] = {
            "source": frame_bgr,
            "conf": self._thresholds.det_conf_low,
            "verbose": False,
        }
        # Only pass NMS IoU for legacy models (e.g., YOLO11); YOLO26 is natively NMS-free.
        if not self._nms_free:
            predict_kwargs["iou"] = self._thresholds.nms_iou

        results = self._model.predict(**predict_kwargs)
        detections: list[Detection] = []
        projector = self._projectors.get(camera_id)

        for res in results:
            names = res.names or {}
            boxes = res.boxes
            masks = getattr(res, "masks", None)
            if boxes is None:
                continue
            for idx in range(len(boxes)):
                cls_id = int(boxes.cls[idx].item())
                cls_name = str(names.get(cls_id, cls_id))
                if self._target_classes and cls_name not in self._target_classes:
                    continue
                conf = float(boxes.conf[idx].item())
                xyxy = tuple(float(v) for v in boxes.xyxy[idx].tolist())
                bbox = (xyxy[0], xyxy[1], xyxy[2], xyxy[3])
                mask_poly = None
                if masks is not None and idx < len(masks.xy):
                    pts = masks.xy[idx]
                    mask_poly = tuple((float(p[0]), float(p[1])) for p in pts)
                gp = ground_point_from_detection(bbox, mask_poly)
                wp = projector.project(gp[0], gp[1]) if projector else None
                zids = self._zone_matcher.zones_for_point(wp)
                detections.append(
                    Detection(
                        detection_id=uuid4(),
                        camera_id=camera_id,
                        frame_seq=frame_seq,
                        captured_at=captured_at,
                        class_id=cls_id,
                        class_name=cls_name,
                        confidence=conf,
                        bbox_xyxy=bbox,
                        mask_polygon_px=mask_poly,
                        ground_point_px=gp,
                        world_point=wp,
                        zone_ids=zids,
                        quality_score=compute_quality_score(conf, 0.0),
                    )
                )
        return detections
