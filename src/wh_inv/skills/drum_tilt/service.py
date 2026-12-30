"""Orchestrator service for the Autonomous Drum Tilt Detection & Daily Counting System."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Generator
from datetime import datetime
from typing import Any

import cv2
import numpy as np

from .detector import DrumSegmentationDetector
from .evidence import draw_drum_overlay, save_evidence_image
from .models import (
    IST,
    CameraHealthRecord,
    DrumSystemConfig,
    OrientationEstimate,
    TiltEventRecord,
    local_date_str,
)
from .orientation import PivotOrientationEstimator
from .state_machine import DrumTiltStateMachine
from .store import DrumTiltStore

logger = logging.getLogger(__name__)


def _placeholder_jpeg(title: str, subtitle: str) -> bytes:
    img = np.full((540, 960, 3), (24, 30, 38), dtype=np.uint8)
    cv2.putText(img, title, (36, 240), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (240, 246, 252), 2, cv2.LINE_AA)
    cv2.putText(img, subtitle, (36, 290), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (158, 170, 184), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    return buf.tobytes() if ok else b""


class DrumTiltService:
    """Runs 3 independent drum state machines, pivot orientation, daily counter & live stream."""

    def __init__(
        self,
        config: DrumSystemConfig,
        store: DrumTiltStore,
        on_event_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.store.sync_config(config)
        self.detector = DrumSegmentationDetector(config)
        self._on_event_callback = on_event_callback

        self._estimators: dict[str, PivotOrientationEstimator] = {
            d.drum_id: PivotOrientationEstimator(d) for d in config.drums
        }
        self._machines: dict[str, DrumTiltStateMachine] = {
            d.drum_id: DrumTiltStateMachine(
                d,
                timezone=config.timezone,
                model_version=config.model_version,
            )
            for d in config.drums
        }

        # Hydrate persisted states so process restarts NEVER double-count a tilted drum
        persisted = self.store.load_tracking_states()
        for drum_id, sm in self._machines.items():
            if drum_id in persisted:
                sm.hydrate(persisted[drum_id])

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._capturing = False
        self._fps = 0.0
        self._dropped_frames = 0
        self._last_error: str | None = None
        self._latest_jpeg = _placeholder_jpeg(
            config.display_name,
            "Camera idle — click Start to connect PRAMA RTSP stream",
        )

    def start_stream(self, source: str | None = None) -> dict[str, Any]:
        resolved = source or os.environ.get(self.config.rtsp_uri_env_key)
        if not resolved:
            raise ValueError(
                f"No RTSP/video source provided. Set {self.config.rtsp_uri_env_key} in .env or pass source."
            )
        self.stop_stream()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._capture_loop,
            args=(resolved,),
            name="drum-tilt-cam",
            daemon=True,
        )
        self._thread.start()
        return {"started": True, "camera_id": self.config.camera_id}

    def stop_stream(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        with self._lock:
            self._capturing = False
            self._fps = 0.0
            self._latest_jpeg = _placeholder_jpeg(self.config.display_name, "Stream stopped")

    def mark_camera_unavailable(self, ts: datetime | None = None) -> None:
        now = ts or datetime.now(tz=IST)
        with self._lock:
            for sm in self._machines.values():
                sm.mark_camera_unavailable(now)
                self.store.save_tracking_state(sm.snapshot())
        self.store.update_camera_health(
            CameraHealthRecord(
                camera_id=self.config.camera_id,
                connection_status="OFFLINE",
                last_frame_timestamp=None,
                frame_rate=0.0,
                dropped_frames=self._dropped_frames,
                health_status="UNAVAILABLE",
            )
        )

    def process_orientations(
        self,
        estimates: dict[str, OrientationEstimate | None],
        ts: datetime,
        evidence_frame: np.ndarray | None = None,
    ) -> list[TiltEventRecord]:
        """Core temporal update path — used by both live RTSP loop and replay/unit tests."""
        confirmed_events: list[TiltEventRecord] = []
        with self._lock:
            for drum_id, sm in self._machines.items():
                est = estimates.get(drum_id)
                out = sm.update(est, ts)
                self.store.save_tracking_state(sm.snapshot())

                if out.confirmed_event is not None:
                    ev = out.confirmed_event
                    img_path: str | None = None
                    if evidence_frame is not None:
                        img_path = save_evidence_image(
                            self.config.evidence_dir, ev.event_date, ev.event_id, evidence_frame
                        )
                    if img_path is not None:
                        ev = TiltEventRecord(**{**ev.__dict__, "evidence_image_path": img_path})
                    committed = self.store.commit_tilt_event(ev)
                    if committed:
                        confirmed_events.append(ev)
                        if self._on_event_callback is not None:
                            self._on_event_callback(
                                {
                                    "type": "TILT_EVENT_CONFIRMED",
                                    "event": ev.__dict__,
                                    "daily_summary": self.store.get_daily_summary(ev.event_date).to_dict(),
                                }
                            )

                if out.completed_event_id and out.completed_event_end_ts:
                    self.store.complete_tilt_event(out.completed_event_id, out.completed_event_end_ts)

        return confirmed_events

    def status_payload(self, target_date: str | None = None) -> dict[str, Any]:
        today_str = target_date or local_date_str(datetime.now(tz=IST), self.config.timezone)
        summary = self.store.get_daily_summary(today_str).to_dict()
        health = self.store.get_camera_health(self.config.camera_id)
        with self._lock:
            drums = []
            for cfg in self.config.drums:
                st = self._machines[cfg.drum_id].snapshot()
                drums.append(
                    {
                        "drum_id": cfg.drum_id,
                        "display_name": cfg.display_name,
                        "state": st.current_state.value,
                        "current_orientation_deg": st.current_orientation,
                        "angular_displacement_deg": st.angular_displacement,
                        "confidence": st.confidence,
                        "last_observed_timestamp": st.last_observed_timestamp,
                        "last_confirmed_event_id": st.last_confirmed_event_id,
                        "daily_count": summary[f"{cfg.drum_id.lower()}_count"],
                        "tilt_threshold_deg": cfg.tilt_threshold_deg,
                        "reset_threshold_deg": cfg.reset_threshold_deg,
                        "calibration_version": cfg.calibration_version,
                    }
                )
            return {
                "camera_id": self.config.camera_id,
                "display_name": self.config.display_name,
                "timezone": self.config.timezone,
                "total_daily_tilt_events": summary["combined_count"],
                "daily_summary": summary,
                "drums": drums,
                "camera_health": health
                or {
                    "camera_id": self.config.camera_id,
                    "connection_status": "OFFLINE",
                    "last_frame_timestamp": None,
                    "frame_rate": 0.0,
                    "dropped_frames": 0,
                    "health_status": "UNAVAILABLE",
                },
                "runtime": {
                    "capturing": self._capturing,
                    "fps": round(self._fps, 2),
                    "last_error": self._last_error,
                    "source_configured": bool(os.environ.get(self.config.rtsp_uri_env_key)),
                },
                "model": {
                    "family": self.config.model_family,
                    "base_weights": self.config.base_weights,
                    "model_version": self.config.model_version,
                    "model_ready": self.detector.model_ready,
                    "status_message": self.detector.status_message,
                },
            }

    def get_snapshot_jpeg(self) -> bytes:
        with self._lock:
            return self._latest_jpeg

    def mjpeg_generator(self, interval_s: float = 0.12) -> Generator[bytes, None, None]:
        while True:
            frame = self.get_snapshot_jpeg()
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                + frame
                + b"\r\n"
            )
            time.sleep(interval_s)

    def _capture_loop(self, source: str) -> None:
        # Force RTSP over TCP to prevent H.264 UDP packet-loss smearing / false tilt detections
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")
        src: str | int = int(source) if source.strip().isdigit() else source.strip()
        backoff_s = 1.0
        interval = 1.0 / max(1.0, self.config.target_fps)

        while not self._stop_event.is_set():
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG) if isinstance(src, str) and src.lower().startswith("rtsp://") else cv2.VideoCapture(src)
            if not cap.isOpened():
                cap.release()
                self._last_error = f"Unable to open camera source"
                self._capturing = False
                self._latest_jpeg = _placeholder_jpeg(self.config.display_name, self._last_error)
                self.mark_camera_unavailable()
                if self._stop_event.wait(backoff_s):
                    break
                backoff_s = min(30.0, backoff_s * 2.0)
                continue

            backoff_s = 1.0
            self._capturing = True
            self._last_error = None
            last_t = time.monotonic()
            ema_fps = self.config.target_fps

            try:
                while not self._stop_event.is_set():
                    t0 = time.monotonic()
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        self._dropped_frames += 1
                        self._last_error = "Stream lost; reconnecting..."
                        self._capturing = False
                        self.mark_camera_unavailable()
                        break

                    now = datetime.now(tz=IST)
                    h, w = frame.shape[:2]
                    dets = self.detector.detect(frame)
                    polygons: dict[str, list[tuple[float, float]]] = {}
                    estimates: dict[str, OrientationEstimate | None] = {}

                    for cfg in self.config.drums:
                        det = dets.get(cfg.drum_id)
                        if det is None:
                            estimates[cfg.drum_id] = None
                            continue
                        if det.task_mode == "classify":
                            if det.cls_state == "blocked":
                                estimates[cfg.drum_id] = None
                            elif det.cls_state == "tipped":
                                estimates[cfg.drum_id] = self._estimators[cfg.drum_id].estimate_from_angle(
                                    cfg.upright_reference_angle_deg + 45.0,
                                    det.confidence,
                                    w,
                                    h,
                                )
                            else:  # "upright"
                                estimates[cfg.drum_id] = self._estimators[cfg.drum_id].estimate_from_angle(
                                    cfg.upright_reference_angle_deg,
                                    det.confidence,
                                    w,
                                    h,
                                )
                        else:
                            polygons[cfg.drum_id] = list(det.mask_polygon_px)
                            estimates[cfg.drum_id] = self._estimators[cfg.drum_id].estimate_from_polygon(
                                det.mask_polygon_px, w, h, det.confidence
                            )

                    # Only run state-machine updates when custom model is actually ready
                    if self.detector.model_ready:
                        self.process_orientations(estimates, now, evidence_frame=frame)

                    states_map = {d: sm.snapshot() for d, sm in self._machines.items()}
                    daily_total = self.store.get_daily_summary(
                        local_date_str(now, self.config.timezone)
                    ).combined_count

                    overlay = draw_drum_overlay(
                        frame,
                        self.config.drums,
                        states_map,
                        daily_total,
                        polygons=polygons,
                        camera_label=self.config.display_name,
                        model_ready=self.detector.model_ready,
                    )
                    ok_enc, buf = cv2.imencode(".jpg", overlay, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                    if ok_enc:
                        with self._lock:
                            self._latest_jpeg = buf.tobytes()

                    dt = max(1e-3, t0 - last_t)
                    last_t = t0
                    ema_fps = 0.85 * ema_fps + 0.15 * (1.0 / dt)
                    self._fps = ema_fps
                    self.store.update_camera_health(
                        CameraHealthRecord(
                            camera_id=self.config.camera_id,
                            connection_status="ONLINE",
                            last_frame_timestamp=now.isoformat(),
                            frame_rate=round(ema_fps, 2),
                            dropped_frames=self._dropped_frames,
                            health_status="HEALTHY",
                        )
                    )

                    sleep_for = interval - (time.monotonic() - t0)
                    if sleep_for > 0:
                        self._stop_event.wait(sleep_for)
            finally:
                cap.release()
