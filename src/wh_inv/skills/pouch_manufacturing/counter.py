"""Chute white-pouch detector with virtual exit-line crossing & debounce cooldown."""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import cv2
import numpy as np

from .models import PouchCameraConfig, PouchEventRecord, local_date_str


class ChutePouchCounter:
    """Detects bright white pouches crossing the conveyor chute exit line exactly once."""

    def __init__(self, config: PouchCameraConfig, timezone: str = "Asia/Kolkata") -> None:
        self.config = config
        self._tz = timezone
        self._last_count_ts: datetime | None = None
        self._line_occupied_prev = False

    def process_frame(
        self, frame_bgr: np.ndarray, ts: datetime
    ) -> tuple[list[PouchEventRecord], list[tuple[int, int, int, int]]]:
        """Return (new_pouch_events, detected_pouch_bboxes_in_full_frame)."""
        h, w = frame_bgr.shape[:2]
        x1, y1 = int(self.config.chute_roi_norm[0] * w), int(self.config.chute_roi_norm[1] * h)
        x2, y2 = int(self.config.chute_roi_norm[2] * w), int(self.config.chute_roi_norm[3] * h)
        roi = frame_bgr[y1:y2, x1:x2]
        if roi.size == 0:
            return [], []

        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        # White pouch mask: low saturation, high value/brightness
        mask = cv2.inRange(hsv, (0, 0, self.config.min_brightness), (180, 65, 255))
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        line_y = int(self.config.count_line_y_norm * h)
        bboxes: list[tuple[int, int, int, int]] = []
        line_occupied_now = False

        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < self.config.min_pouch_area_px or area > self.config.max_pouch_area_px:
                continue
            bx, by, bw, bh = cv2.boundingRect(cnt)
            fx1, fy1, fx2, fy2 = x1 + bx, y1 + by, x1 + bx + bw, y1 + by + bh
            bboxes.append((fx1, fy1, fx2, fy2))
            if fy1 <= line_y <= fy2:
                line_occupied_now = True

        events: list[PouchEventRecord] = []
        # Rising-edge crossing with cooldown debounce -> counts each pouch entering the line once
        if line_occupied_now and not self._line_occupied_prev:
            elapsed = (
                (ts - self._last_count_ts).total_seconds()
                if self._last_count_ts is not None
                else 999.0
            )
            if elapsed >= self.config.cooldown_s:
                self._last_count_ts = ts
                events.append(
                    PouchEventRecord(
                        event_id=str(uuid4()),
                        camera_id=self.config.camera_id,
                        event_date=local_date_str(ts, self._tz),
                        detected_at=ts.isoformat(),
                        quantity=1,
                        confidence=0.80,
                        method="chute_white_pouch_line",
                    )
                )

        self._line_occupied_prev = line_occupied_now
        return events, bboxes
