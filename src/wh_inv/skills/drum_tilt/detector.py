"""YOLO Drum Detector / Classifier adapter.

Supports BOTH:
- Custom instance segmentation models (`task == 'segment'`, classes: DRUM_01, DRUM_02, DRUM_03)
- Custom ROI crop classifier models (`task == 'classify'`, classes: blocked, tipped, upright)

Never fabricates detections when custom drum-trained weights are missing.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .models import DrumSystemConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DrumDetection:
    drum_id: str
    confidence: float
    bbox_xyxy: tuple[float, float, float, float]
    mask_polygon_px: tuple[tuple[float, float], ...]
    class_name: str
    task_mode: str = "segment"  # "segment" | "classify"
    cls_state: str | None = None  # "upright" | "tipped" | "blocked"


class DrumSegmentationDetector:
    """Runs official Ultralytics YOLO weights (segment or classify) for DRUM_01/02/03."""

    def __init__(self, config: DrumSystemConfig) -> None:
        self._cfg = config
        self._model = None
        self._task_mode: str = "segment"
        self._model_ready = False
        self._weights_path: str | None = None
        self._status_message = (
            f"Custom drum weights not set ({config.custom_weights_env_key}). "
            f"Base official model '{config.base_weights}' is ready for training."
        )
        self._try_load_custom_weights()

    @property
    def task_mode(self) -> str:
        return self._task_mode

    @property
    def model_ready(self) -> bool:
        return self._model_ready

    @property
    def status_message(self) -> str:
        return self._status_message

    @property
    def weights_path(self) -> str | None:
        return self._weights_path

    def reload(self) -> tuple[bool, str]:
        """Atomically validate and hot-reload custom YOLO weights (segment or classify).

        Preserves the previous working model if any validation step fails:
        1. Path exists check
        2. Checkpoint load
        3. Verify expected classes (DRUM_01/02/03 for segment, or blocked/tipped/upright for classify)
        4. Sample inference smoke check
        """
        env_path = os.environ.get(self._cfg.custom_weights_env_key)
        if not env_path or not Path(env_path).exists():
            msg = (
                f"Model reload failed: weights path not found "
                f"({self._cfg.custom_weights_env_key}={env_path!r}). Previous model preserved."
            )
            logger.warning(msg)
            return False, msg

        try:
            from ultralytics import YOLO  # type: ignore[import-not-found]

            candidate = YOLO(env_path)
            task = str(getattr(candidate, "task", "segment")).lower()
            raw_names = getattr(candidate, "names", {}) or {}

            if task == "classify":
                names_lower = {str(v).lower() for v in raw_names.values()}
                req_cls = {"blocked", "tipped", "upright"}
                if not req_cls.issubset(names_lower):
                    msg = (
                        f"Model reload failed: classify model missing classes "
                        f"{sorted(req_cls - names_lower)} (found {sorted(names_lower)}). "
                        "Previous model preserved."
                    )
                    logger.warning(msg)
                    return False, msg
                dummy = np.zeros((224, 224, 3), dtype=np.uint8)
                candidate.predict(source=dummy, imgsz=224, verbose=False)
                self._task_mode = "classify"
            else:
                names_upper = {str(v).upper() for v in raw_names.values()}
                req_seg = {"DRUM_01", "DRUM_02", "DRUM_03"}
                if not req_seg.issubset(names_upper):
                    msg = (
                        f"Model reload failed: missing required classes {sorted(req_seg - names_upper)} "
                        f"(found {sorted(names_upper)}). Previous model preserved."
                    )
                    logger.warning(msg)
                    return False, msg
                dummy = np.zeros((320, 320, 3), dtype=np.uint8)
                candidate.predict(source=dummy, conf=self._cfg.min_detection_conf, verbose=False)
                self._task_mode = "segment"

            self._model = candidate
            self._weights_path = env_path
            self._model_ready = True
            self._status_message = f"Loaded & verified YOLO {self._task_mode} weights: {env_path}"
            logger.info(self._status_message)
            return True, self._status_message
        except Exception as exc:
            msg = f"Model reload failed for '{env_path}': {exc}. Previous model preserved."
            logger.warning(msg)
            return False, msg

    def _try_load_custom_weights(self) -> None:
        env_path = os.environ.get(self._cfg.custom_weights_env_key)
        if not env_path or not Path(env_path).exists():
            return
        self.reload()

    def detect(self, frame_bgr: np.ndarray) -> dict[str, DrumDetection]:
        """Return best detection/classification per DRUM_01/02/03, or empty dict if not ready."""
        if not self._model_ready or self._model is None:
            return {}

        h, w = frame_bgr.shape[:2]

        # ROI crop classifier mode (e.g., drum_yolo11n_cls_v2.pt)
        if self._task_mode == "classify":
            out: dict[str, DrumDetection] = {}
            for drum in self._cfg.drums:
                x1 = max(0, int(drum.roi_norm[0] * w))
                y1 = max(0, int(drum.roi_norm[1] * h))
                x2 = min(w, int(drum.roi_norm[2] * w))
                y2 = min(h, int(drum.roi_norm[3] * h))
                crop = frame_bgr[y1:y2, x1:x2]
                if crop.size == 0:
                    continue
                res = self._model.predict(source=crop, imgsz=224, verbose=False)[0]
                top_idx = int(res.probs.top1)
                top_conf = float(res.probs.top1conf)
                cls_label = str(self._model.names[top_idx]).lower()
                out[drum.drum_id] = DrumDetection(
                    drum_id=drum.drum_id,
                    confidence=top_conf,
                    bbox_xyxy=(float(x1), float(y1), float(x2), float(y2)),
                    mask_polygon_px=(
                        (float(x1), float(y1)),
                        (float(x2), float(y1)),
                        (float(x2), float(y2)),
                        (float(x1), float(y2)),
                    ),
                    class_name=cls_label,
                    task_mode="classify",
                    cls_state=cls_label,
                )
            return out

        # Instance segmentation mode (e.g., custom YOLO26-seg)
        results = self._model.predict(
            source=frame_bgr,
            conf=self._cfg.min_detection_conf,
            verbose=False,
        )
        best: dict[str, DrumDetection] = {}

        for res in results:
            names = res.names or {}
            boxes = res.boxes
            masks = getattr(res, "masks", None)
            if boxes is None:
                continue
            for i in range(len(boxes)):
                cls_id = int(boxes.cls[i].item())
                cls_name = str(names.get(cls_id, cls_id))
                conf = float(boxes.conf[i].item())
                xyxy = tuple(float(v) for v in boxes.xyxy[i].tolist())
                cx, cy = (xyxy[0] + xyxy[2]) * 0.5 / w, (xyxy[1] + xyxy[3]) * 0.5 / h

                target_drum = self._match_drum_id(cls_name, cx, cy)
                if target_drum is None:
                    continue

                poly: tuple[tuple[float, float], ...] = ()
                if masks is not None and i < len(masks.xy):
                    poly = tuple((float(p[0]), float(p[1])) for p in masks.xy[i])
                if not poly:
                    x1, y1, x2, y2 = xyxy
                    poly = ((x1, y1), (x2, y1), (x2, y2), (x1, y2))

                prev = best.get(target_drum)
                if prev is None or conf > prev.confidence:
                    best[target_drum] = DrumDetection(
                        drum_id=target_drum,
                        confidence=conf,
                        bbox_xyxy=(xyxy[0], xyxy[1], xyxy[2], xyxy[3]),
                        mask_polygon_px=poly,
                        class_name=cls_name,
                        task_mode="segment",
                    )
        return best

    def _match_drum_id(self, cls_name: str, cx_norm: float, cy_norm: float) -> str | None:
        upper = cls_name.upper()
        for drum in self._cfg.drums:
            if upper == drum.drum_id:
                return drum.drum_id
        for drum in self._cfg.drums:
            x1, y1, x2, y2 = drum.roi_norm
            if x1 <= cx_norm <= x2 and y1 <= cy_norm <= y2:
                return drum.drum_id
        return None
