"""Threaded OpenCV camera ingestion with auto-reconnect, optional YOLO26 inference, and MJPEG output."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from wh_inv.contracts import CameraConfig, CameraStatus, Detection, utc_now
from wh_inv.pipeline import WarehousePipeline

logger = logging.getLogger(__name__)


def parse_video_source(source: str | int) -> str | int:
    """Convert numeric strings like '0' into integer webcam indices for cv2.VideoCapture."""
    if isinstance(source, int):
        return source
    stripped = source.strip()
    if stripped.isdigit():
        return int(stripped)
    return stripped


@dataclass
class CameraRuntimeStats:
    camera_id: str
    capturing: bool
    source_label: str | None
    fps: float
    frames_captured: int
    last_error: str | None
    detector_active: bool


def _draw_overlay(
    frame: np.ndarray,
    camera_id: str,
    detections: list[Detection],
    fps: float,
    detector_label: str,
) -> np.ndarray:
    canvas = frame.copy()
    h, w = canvas.shape[:2]

    # Top status bar
    cv2.rectangle(canvas, (0, 0), (w, 34), (13, 17, 23), -1)
    status_txt = f"{camera_id}  |  {fps:.1f} FPS  |  {detector_label}  |  {len(detections)} det"
    cv2.putText(
        canvas,
        status_txt,
        (12, 23),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.58,
        (230, 237, 243),
        1,
        cv2.LINE_AA,
    )

    for det in detections:
        x1, y1, x2, y2 = (int(v) for v in det.bbox_xyxy)
        cv2.rectangle(canvas, (x1, y1), (x2, y2), (63, 185, 80), 2)
        if det.mask_polygon_px and len(det.mask_polygon_px) >= 3:
            pts = np.asarray(det.mask_polygon_px, dtype=np.int32)
            cv2.polylines(canvas, [pts], True, (88, 166, 255), 1)
        label = f"{det.class_name} {det.confidence:.2f}"
        cv2.putText(
            canvas,
            label,
            (x1, max(48, y1 - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            (63, 185, 80),
            2,
            cv2.LINE_AA,
        )
    return canvas


def _placeholder_jpeg(camera_id: str, message: str) -> bytes:
    img = np.full((360, 640, 3), (22, 27, 34), dtype=np.uint8)
    cv2.putText(
        img,
        camera_id,
        (28, 150),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.95,
        (230, 237, 243),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        img,
        message,
        (28, 196),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.60,
        (139, 148, 158),
        1,
        cv2.LINE_AA,
    )
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    return buf.tobytes() if ok else b""


class CameraStreamWorker:
    """Dedicated capture worker for a single webcam, RTSP URL, or local video file."""

    def __init__(
        self,
        config: CameraConfig,
        source: str | int,
        pipeline: WarehousePipeline,
        detector: Any | None = None,
        on_status: Callable[[str, CameraStatus], None] | None = None,
        loop_file: bool = True,
        max_backoff_s: float = 30.0,
    ) -> None:
        self.config = config
        self.camera_id = config.camera_id
        self.source = parse_video_source(source)
        self.source_label = f"webcam:{self.source}" if isinstance(self.source, int) else str(self.source)
        self._pipeline = pipeline
        self._detector = detector
        self._on_status = on_status
        self._loop_file = loop_file
        self._max_backoff_s = max_backoff_s

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        self._latest_jpeg: bytes = _placeholder_jpeg(self.camera_id, f"Connecting to {self.source_label}...")
        self._frames_captured = 0
        self._fps = 0.0
        self._last_error: str | None = None
        self._capturing = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"cam-worker-{self.camera_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
        with self._lock:
            self._capturing = False
            self._fps = 0.0
            self._latest_jpeg = _placeholder_jpeg(self.camera_id, "Stream stopped")

    def latest_jpeg(self) -> bytes:
        with self._lock:
            return self._latest_jpeg

    def stats(self) -> CameraRuntimeStats:
        with self._lock:
            return CameraRuntimeStats(
                camera_id=self.camera_id,
                capturing=self._capturing,
                source_label=self.source_label,
                fps=round(self._fps, 2),
                frames_captured=self._frames_captured,
                last_error=self._last_error,
                detector_active=self._detector is not None,
            )

    def _emit_status(self, status: CameraStatus) -> None:
        if self._on_status is not None:
            self._on_status(self.camera_id, status)
        else:
            self._pipeline.set_camera_status(self.camera_id, status, utc_now())

    def _is_file_source(self) -> bool:
        return isinstance(self.source, str) and not self.source.lower().startswith(
            ("rtsp://", "rtsps://", "http://", "https://")
        )

    def _run(self) -> None:
        backoff_s = 1.0
        frame_interval = 1.0 / max(1.0, self.config.target_fps)
        detector_label = (
            "YOLO26" if self._detector is not None else "PREVIEW ONLY (install ultralytics for YOLO26)"
        )
        frame_seq = 0
        was_online = False

        while not self._stop_event.is_set():
            if isinstance(self.source, str) and self.source.lower().startswith("rtsp://"):
                os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")
                cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG)
            else:
                cap = cv2.VideoCapture(self.source)
            if not cap.isOpened():
                cap.release()
                err = f"Unable to open source: {self.source_label}"
                with self._lock:
                    self._capturing = False
                    self._last_error = err
                    self._latest_jpeg = _placeholder_jpeg(self.camera_id, err)
                if was_online:
                    self._emit_status(CameraStatus.OFFLINE)
                    was_online = False
                logger.warning("[%s] %s (retrying in %.1fs)", self.camera_id, err, backoff_s)
                if self._stop_event.wait(backoff_s):
                    break
                backoff_s = min(self._max_backoff_s, backoff_s * 2.0)
                continue

            backoff_s = 1.0
            with self._lock:
                self._capturing = True
                self._last_error = None
            if not was_online:
                self._emit_status(CameraStatus.ONLINE)
                was_online = True

            last_ts = time.monotonic()
            ema_fps = self.config.target_fps

            try:
                while not self._stop_event.is_set():
                    tick_start = time.monotonic()
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        if self._is_file_source() and self._loop_file:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            continue
                        with self._lock:
                            self._last_error = "Stream read failed; reconnecting..."
                            self._capturing = False
                            self._latest_jpeg = _placeholder_jpeg(
                                self.camera_id, "Stream lost; reconnecting..."
                            )
                        self._emit_status(CameraStatus.OFFLINE)
                        was_online = False
                        break

                    frame_seq += 1
                    now_utc = utc_now()
                    detections: list[Detection] = []
                    if self._detector is not None:
                        try:
                            detections = self._detector.infer_frame(
                                self.camera_id, frame, frame_seq, now_utc
                            )
                        except Exception as exc:  # pragma: no cover - defensive runtime guard
                            logger.exception("[%s] Detector inference error: %s", self.camera_id, exc)
                            with self._lock:
                                self._last_error = f"Detector error: {exc}"

                    # Feed detections (even empty list keeps track lifecycle advancing)
                    if self._detector is not None:
                        self._pipeline.process_frame_detections(
                            {self.camera_id: detections}, now_utc
                        )

                    dt = max(1e-3, tick_start - last_ts)
                    last_ts = tick_start
                    ema_fps = 0.85 * ema_fps + 0.15 * (1.0 / dt)

                    annotated = _draw_overlay(frame, self.camera_id, detections, ema_fps, detector_label)
                    ok_enc, buf = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                    if ok_enc:
                        with self._lock:
                            self._latest_jpeg = buf.tobytes()
                            self._frames_captured += 1
                            self._fps = ema_fps

                    elapsed = time.monotonic() - tick_start
                    sleep_for = frame_interval - elapsed
                    if sleep_for > 0:
                        self._stop_event.wait(sleep_for)
            finally:
                cap.release()


class CameraManager:
    """Manages live OpenCV camera workers and exposes MJPEG preview streams."""

    def __init__(self, pipeline: WarehousePipeline, model_path: str | None = None) -> None:
        self._pipeline = pipeline
        self._model_path = model_path or os.environ.get("WH_INV_YOLO_MODEL", "yolo26n.pt")
        self._workers: dict[str, CameraStreamWorker] = {}
        self._lock = threading.Lock()
        self._detector: Any | None = None
        self._detector_tried = False

    def _get_detector(self) -> Any | None:
        """Lazily initialize YOLO26 adapter if `ultralytics` and weights are available."""
        if self._detector_tried:
            return self._detector
        self._detector_tried = True
        try:
            from wh_inv.perception.yolo_adapter import YoloPerceptionAdapter

            self._detector = YoloPerceptionAdapter(
                model_path=self._model_path,
                cameras=self._pipeline.config.cameras,
                zones=self._pipeline.config.zones,
                thresholds=self._pipeline.config.thresholds,
            )
            logger.info("Initialized YOLO26 detector from %s", self._model_path)
        except Exception as exc:
            logger.info("Running camera module in preview-only mode (YOLO26 unavailable: %s)", exc)
            self._detector = None
        return self._detector

    def resolve_env_source(self, camera_id: str) -> str | None:
        cam_cfg = self._pipeline.config.camera_map().get(camera_id)
        if cam_cfg is None:
            return None
        val = os.environ.get(cam_cfg.stream_uri_env_key)
        return val if val else None

    def start_camera(self, camera_id: str, source: str | int | None = None) -> CameraRuntimeStats:
        cam_cfg = self._pipeline.config.camera_map().get(camera_id)
        if cam_cfg is None:
            raise KeyError(f"Camera '{camera_id}' not found")
        resolved = source if source is not None else self.resolve_env_source(camera_id)
        if resolved is None:
            raise ValueError(
                f"No video source provided for '{camera_id}'. Pass 'source' (e.g., '0', RTSP URL, or file path) "
                f"or set env var '{cam_cfg.stream_uri_env_key}'."
            )

        with self._lock:
            existing = self._workers.get(camera_id)
            if existing is not None:
                existing.stop()
            detector = self._get_detector()
            worker = CameraStreamWorker(
                config=cam_cfg,
                source=resolved,
                pipeline=self._pipeline,
                detector=detector,
            )
            self._workers[camera_id] = worker
            worker.start()
            return worker.stats()

    def stop_camera(self, camera_id: str) -> bool:
        with self._lock:
            worker = self._workers.pop(camera_id, None)
        if worker is None:
            return False
        worker.stop()
        return True

    def stop_all(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            w.stop()

    def runtime_stats(self, camera_id: str) -> dict[str, Any]:
        with self._lock:
            worker = self._workers.get(camera_id)
        env_configured = self.resolve_env_source(camera_id) is not None
        if worker is None:
            return {
                "capturing": False,
                "source_label": None,
                "fps": 0.0,
                "frames_captured": 0,
                "last_error": None,
                "detector_active": self._detector is not None,
                "source_configured": env_configured,
            }
        st = worker.stats()
        return {
            "capturing": st.capturing,
            "source_label": st.source_label,
            "fps": st.fps,
            "frames_captured": st.frames_captured,
            "last_error": st.last_error,
            "detector_active": st.detector_active,
            "source_configured": True,
        }

    def get_snapshot_jpeg(self, camera_id: str) -> bytes:
        with self._lock:
            worker = self._workers.get(camera_id)
        if worker is None:
            return _placeholder_jpeg(camera_id, "Camera idle — click Start to connect")
        return worker.latest_jpeg()

    def mjpeg_generator(self, camera_id: str, interval_s: float = 0.08) -> Generator[bytes, None, None]:
        while True:
            frame = self.get_snapshot_jpeg(camera_id)
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                + frame
                + b"\r\n"
            )
            time.sleep(interval_s)
