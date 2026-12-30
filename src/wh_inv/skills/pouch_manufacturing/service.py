"""Threaded RTSP-over-TCP live capture & counting service for CONE 2 & CONE 3."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Generator
from datetime import datetime
from typing import Any

import cv2
import numpy as np

from .counter import ChutePouchCounter
from .models import IST, PouchCameraConfig, PouchSystemConfig, local_date_str
from .store import PouchStore

logger = logging.getLogger(__name__)


def _placeholder_jpeg(title: str, subtitle: str) -> bytes:
    img = np.full((360, 640, 3), (24, 30, 38), dtype=np.uint8)
    cv2.putText(img, title, (28, 160), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (240, 246, 252), 2, cv2.LINE_AA)
    cv2.putText(img, subtitle, (28, 204), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (158, 170, 184), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    return buf.tobytes() if ok else b""


class _PouchCamWorker:
    def __init__(self, cfg: PouchCameraConfig, system: PouchSystemConfig, store: PouchStore, source: str) -> None:
        self.cfg = cfg
        self._sys = system
        self._store = store
        self._source = source
        self._counter = ChutePouchCounter(cfg, system.timezone)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._capturing = False
        self._fps = 0.0
        self._last_error: str | None = None
        self._latest_jpeg = _placeholder_jpeg(cfg.camera_id, "Connecting...")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"pouch-{self.cfg.camera_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3.0)
        with self._lock:
            self._capturing = False
            self._fps = 0.0
            self._latest_jpeg = _placeholder_jpeg(self.cfg.camera_id, "Stream stopped")

    def snapshot(self) -> bytes:
        with self._lock:
            return self._latest_jpeg

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "capturing": self._capturing,
                "fps": round(self._fps, 2),
                "last_error": self._last_error,
            }

    def _run(self) -> None:
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")
        src: str | int = int(self._source) if self._source.strip().isdigit() else self._source.strip()
        interval = 1.0 / max(1.0, self._sys.target_fps)
        backoff = 1.0

        while not self._stop.is_set():
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG) if isinstance(src, str) and src.lower().startswith("rtsp://") else cv2.VideoCapture(src)
            if not cap.isOpened():
                cap.release()
                with self._lock:
                    self._capturing = False
                    self._last_error = "Unable to open camera stream"
                    self._latest_jpeg = _placeholder_jpeg(self.cfg.camera_id, self._last_error)
                if self._stop.wait(backoff):
                    break
                backoff = min(30.0, backoff * 2.0)
                continue

            backoff = 1.0
            with self._lock:
                self._capturing = True
                self._last_error = None
            last_t = time.monotonic()
            next_process_t = 0.0
            ema_fps = self._sys.target_fps

            try:
                while not self._stop.is_set():
                    # Continuously read without sleeping so FFmpeg's RTSP/HEVC buffer never overflows
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        with self._lock:
                            self._capturing = False
                            self._last_error = "Stream lost; reconnecting..."
                        break

                    t0 = time.monotonic()
                    if t0 < next_process_t:
                        continue
                    next_process_t = t0 + interval

                    now = datetime.now(tz=IST)
                    events, bboxes = self._counter.process_frame(frame, now)
                    for ev in events:
                        self._store.commit_event(ev)

                    h, w = frame.shape[:2]
                    x1, y1 = int(self.cfg.chute_roi_norm[0] * w), int(self.cfg.chute_roi_norm[1] * h)
                    x2, y2 = int(self.cfg.chute_roi_norm[2] * w), int(self.cfg.chute_roi_norm[3] * h)
                    line_y = int(self.cfg.count_line_y_norm * h)

                    overlay = frame.copy()
                    cv2.rectangle(overlay, (x1, y1), (x2, y2), (255, 165, 0), 2)
                    cv2.line(overlay, (x1, line_y), (x2, line_y), (46, 34, 207), 2)
                    for bx1, by1, bx2, by2 in bboxes:
                        cv2.rectangle(overlay, (bx1, by1), (bx2, by2), (55, 180, 60), 2)

                    summary = self._store.get_daily_summary(local_date_str(now, self._sys.timezone))
                    cam_cnt = summary.cone_2_count if self.cfg.camera_id == "CONE_2" else summary.cone_3_count
                    cv2.rectangle(overlay, (0, 0), (w, 34), (24, 30, 38), -1)
                    cv2.putText(
                        overlay,
                        f"{self.cfg.camera_id} | POUCHES: {cam_cnt} | TOTAL: {summary.combined_count} | {ema_fps:.1f} FPS",
                        (12, 23),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.55,
                        (240, 246, 252),
                        1,
                        cv2.LINE_AA,
                    )

                    preview = cv2.resize(overlay, (1280, 720)) if w > 1280 else overlay
                    ok_enc, buf = cv2.imencode(".jpg", preview, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                    if ok_enc:
                        with self._lock:
                            self._latest_jpeg = buf.tobytes()

                    dt = max(1e-3, t0 - last_t)
                    last_t = t0
                    ema_fps = 0.85 * ema_fps + 0.15 * (1.0 / dt)
                    with self._lock:
                        self._fps = ema_fps
            finally:
                cap.release()


class PouchManufacturingService:
    def __init__(self, config: PouchSystemConfig, store: PouchStore) -> None:
        self.config = config
        self.store = store
        self._workers: dict[str, _PouchCamWorker] = {}
        self._lock = threading.Lock()

    def start_camera(self, camera_id: str, source: str | None = None) -> dict[str, Any]:
        cfg = self.config.camera_map().get(camera_id)
        if cfg is None:
            raise KeyError(f"Camera '{camera_id}' not found")
        resolved = source or os.environ.get(cfg.rtsp_uri_env_key)
        if not resolved:
            raise ValueError(
                f"No RTSP source configured for '{camera_id}'. Set {cfg.rtsp_uri_env_key} in .env or pass source."
            )
        with self._lock:
            old = self._workers.pop(camera_id, None)
            if old:
                old.stop()
            w = _PouchCamWorker(cfg, self.config, self.store, resolved)
            self._workers[camera_id] = w
            w.start()
        return {"started": True, "camera_id": camera_id}

    def stop_camera(self, camera_id: str) -> bool:
        with self._lock:
            w = self._workers.pop(camera_id, None)
        if not w:
            return False
        w.stop()
        return True

    def get_snapshot(self, camera_id: str) -> bytes:
        with self._lock:
            w = self._workers.get(camera_id)
        return w.snapshot() if w else _placeholder_jpeg(camera_id, "Idle — click Start")

    def mjpeg_generator(self, camera_id: str, interval_s: float = 0.15) -> Generator[bytes, None, None]:
        while True:
            frame = self.get_snapshot(camera_id)
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                + frame
                + b"\r\n"
            )
            time.sleep(interval_s)

    def status_payload(self, target_date: str | None = None) -> dict[str, Any]:
        today = target_date or local_date_str(datetime.now(tz=IST), self.config.timezone)
        summary = self.store.get_daily_summary(today).to_dict()
        cams = []
        for cfg in self.config.cameras:
            with self._lock:
                w = self._workers.get(cfg.camera_id)
            st = w.stats() if w else {"capturing": False, "fps": 0.0, "last_error": None}
            cams.append(
                {
                    "camera_id": cfg.camera_id,
                    "display_name": cfg.display_name,
                    "nvr_channel": cfg.nvr_channel,
                    "daily_count": summary[f"{cfg.camera_id.lower()}_count"],
                    "source_configured": bool(os.environ.get(cfg.rtsp_uri_env_key)),
                    **st,
                }
            )
        return {
            "timezone": self.config.timezone,
            "total_daily_pouches": summary["combined_count"],
            "daily_summary": summary,
            "cameras": cams,
        }
