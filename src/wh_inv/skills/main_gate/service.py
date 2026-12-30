from __future__ import annotations

import itertools
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import yaml

from .store import MainGateStore

# Default COCO-like class mapping used by the custom vehicle gate model.
CLASS_MAP: dict[int, str] = {0: "car", 1: "truck"}

# Decoder sanity thresholds.  HEVC reference-frame loss produces large blocks
# of exactly-flat concealment gray, green (chroma loss) or pink/magenta (luma
# loss seen on the NVR's decoder), plus large 8x8 uniform areas.  Clean frames
# score flat_gray ~0.10-0.15 and block_flat ~0.15-0.25; corrupted frames ~0.9+.
CORRUPT_FLAT_GRAY_THRESHOLD = 0.45
CORRUPT_GREEN_THRESHOLD = 0.35
CORRUPT_PINK_THRESHOLD = 0.12
CORRUPT_BLOCK_FLAT_THRESHOLD = 0.45

DEFAULT_CONFIG_PATH = Path("config/main_gate.yaml")
_DEFAULT_CAMERAS: list[dict[str, Any]] = [
    {
        "camera_id": "cam_49",
        "display_name": "Main Gate-2 (Ch 49)",
        "rtsp_uri_env_key": "GATE_49_RTSP_URI",
        "line": {"a": [0.68, 0.24], "b": [0.68, 0.75]},
        "neg_to_pos_direction": "IN",
        "deadband_norm": 0.015,
    },
    {
        "camera_id": "cam_51",
        "display_name": "Main Road (Ch 51)",
        "rtsp_uri_env_key": "GATE_51_RTSP_URI",
        "line": {"a": [0.0, 0.44], "b": [0.30, 0.44]},
        "neg_to_pos_direction": "IN",
        "deadband_norm": 0.015,
    },
]


def _load_env_value(key: str, env_path: Path = Path(".env")) -> str | None:
    if os.environ.get(key):
        return os.environ[key].strip()
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    return None


def corrupt_score(frame: np.ndarray) -> tuple[float, float, float, float]:
    """Return (flat_gray, green, pink, block_flat) fractions used to detect decoder smearing."""
    small = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_NEAREST)
    b = small[:, :, 0].astype(np.int16)
    g = small[:, :, 1].astype(np.int16)
    r = small[:, :, 2].astype(np.int16)
    mx = np.maximum(np.maximum(b, g), r)
    mn = np.minimum(np.minimum(b, g), r)
    flat_gray = ((mx - mn) <= 2) & (g >= 90) & (g <= 175)
    green = (g > 95) & ((g - r) > 45) & ((g - b) > 45)
    pink = (r > 170) & (b > 170) & (g < r - 20) & (g < b - 20)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape[:2]
    hh, ww = (h // 8) * 8, (w // 8) * 8
    if hh >= 8 and ww >= 8:
        blocks = gray[:hh, :ww].reshape(hh // 8, 8, ww // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
        block_flat = float((blocks.astype(np.float32).std(axis=1) < 2.5).mean())
    else:
        block_flat = 0.0
    return float(flat_gray.mean()), float(green.mean()), float(pink.mean()), block_flat


def is_corrupt_frame(frame: np.ndarray) -> bool:
    """True when the frame is dominated by (partial or full) HEVC concealment artifacts."""
    if frame is None or frame.size == 0:
        return True
    flat_gray, green, pink, block_flat = corrupt_score(frame)
    return (
        flat_gray > CORRUPT_FLAT_GRAY_THRESHOLD
        or green > CORRUPT_GREEN_THRESHOLD
        or pink > CORRUPT_PINK_THRESHOLD
        or block_flat > CORRUPT_BLOCK_FLAT_THRESHOLD
    )


def _placeholder_jpeg(label: str) -> bytes:
    img = np.full((360, 640, 3), (242, 245, 248), dtype=np.uint8)
    cv2.putText(img, label, (28, 170), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (40, 50, 65), 2, cv2.LINE_AA)
    cv2.putText(img, "Click Start Camera to begin live YOLO vehicle counting", (28, 210), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (100, 110, 125), 1, cv2.LINE_AA)
    ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return enc.tobytes() if ok else b""


@dataclass(frozen=True)
class VirtualLine:
    """Ordered normalised segment a -> b used as a directional counting gate."""

    ax: float
    ay: float
    bx: float
    by: float
    neg_to_pos_direction: str = "IN"
    deadband_norm: float = 0.015

    @property
    def length(self) -> float:
        dx, dy = self.bx - self.ax, self.by - self.ay
        return float(np.hypot(dx, dy))

    def side(self, x: float, y: float) -> float:
        """Signed perpendicular distance (normalised units) from point to the line.

        Positive is the left side of the vector a -> b.  A straight vertical
        line going down (cam_49) has its positive side on the left of the frame
        (x < 0.68); a left-to-right horizontal line (cam_51) has its positive
        side below the line (y > 0.44).
        """
        dx, dy = self.bx - self.ax, self.by - self.ay
        length = self.length or 1.0
        return float((dx * (y - self.ay) - dy * (x - self.ax)) / length)

    def crossing_between(self, x0: float, y0: float, from_side: int, x1: float, y1: float) -> str | None:
        """Return 'IN'/'OUT' when a path from a confident side crosses the segment.

        `from_side` is -1 (negative side) or +1 (positive side) at the anchor
        point (x0, y0); (x1, y1) is the first position confirmed on the opposite
        side.  The crossing point must lie on the a->b segment (within a small
        deadband margin).
        """
        if from_side == 0:
            return None
        s1 = self.side(x1, y1)
        s0 = self.side(x0, y0)
        if from_side < 0:
            s0 = -abs(s0)
            s1 = -abs(s1)
        else:
            s0 = abs(s0)
            s1 = abs(s1)
        t = s0 / (s0 - s1)
        ix = x0 + t * (x1 - x0)
        iy = y0 + t * (y1 - y0)
        dx, dy = self.bx - self.ax, self.by - self.ay
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq <= 0:
            return None
        u = ((ix - self.ax) * dx + (iy - self.ay) * dy) / seg_len_sq
        margin = self.deadband_norm / max(self.length, 1e-6)
        if u < -margin or u > 1.0 + margin:
            return None
        if from_side < 0:
            return self.neg_to_pos_direction
        return "OUT" if self.neg_to_pos_direction == "IN" else "IN"

    def crossing(self, x0: float, y0: float, x1: float, y1: float) -> str | None:
        """Stateless helper: crossing when both endpoints are outside the deadband."""
        s0 = self.side(x0, y0)
        s1 = self.side(x1, y1)
        db = self.deadband_norm
        if s0 < -db and s1 > db:
            return self.crossing_between(x0, y0, -1, x1, y1)
        if s0 > db and s1 < -db:
            return self.crossing_between(x0, y0, 1, x1, y1)
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "a": [round(self.ax, 4), round(self.ay, 4)],
            "b": [round(self.bx, 4), round(self.by, 4)],
            "neg_to_pos_direction": self.neg_to_pos_direction,
            "deadband_norm": self.deadband_norm,
        }


def _line_from_cfg(cfg: dict[str, Any]) -> VirtualLine:
    line = cfg.get("line") or {}
    a = line.get("a", [0.0, 0.55])
    b = line.get("b", [1.0, 0.55])
    direction = str(cfg.get("neg_to_pos_direction") or line.get("neg_to_pos_direction") or "IN").upper()
    if direction not in ("IN", "OUT"):
        direction = "IN"
    return VirtualLine(
        ax=float(a[0]),
        ay=float(a[1]),
        bx=float(b[0]),
        by=float(b[1]),
        neg_to_pos_direction=direction,
        deadband_norm=float(cfg.get("deadband_norm", 0.015)),
    )


@dataclass
class _Track:
    track_id: int
    vehicle_class: str
    cx: float
    cy: float
    box: tuple[float, float, float, float]
    conf: float
    last_seen: float
    vx: float = 0.0
    vy: float = 0.0
    hits: int = 1
    counted: bool = False
    votes: dict[str, float] = field(default_factory=dict)
    # Last position confirmed outside the line deadband and its side sign.
    anchor_x: float = 0.0
    anchor_y: float = 0.0
    side: int = 0


@dataclass
class _CameraRuntime:
    camera_id: str
    display_name: str
    env_key: str
    line: VirtualLine = field(default_factory=lambda: VirtualLine(0.0, 0.55, 1.0, 0.55))
    allowed_directions: tuple[str, ...] = ("IN", "OUT")
    capturing: bool = False
    fps: float = 0.0
    frames_captured: int = 0
    frames_read: int = 0
    corrupt_frames: int = 0
    last_error: str | None = None
    latest_jpeg: bytes | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    tracks: dict[int, _Track] = field(default_factory=dict)
    next_track_id: int = 1
    latest_frame: np.ndarray | None = None
    latest_frame_seq: int = 0
    latest_corrupt: bool = False


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0 else 0.0


class MainGateService:
    def __init__(
        self,
        store: MainGateStore,
        weights_path: str | Path = "models/vehicle_gate/best.pt",
        conf_threshold: float | None = None,
        config_path: str | Path | None = DEFAULT_CONFIG_PATH,
    ) -> None:
        self.store = store
        cfg = self._load_config(config_path)

        model_cfg = cfg.get("model") or {}
        cfg_weights = str(model_cfg.get("weights") or weights_path)
        self.weights_path = str(os.environ.get("GATE_YOLO_WEIGHTS", cfg_weights))
        if conf_threshold is None:
            conf_threshold = float(model_cfg.get("conf_threshold", 0.35))
        self.conf_threshold = float(conf_threshold)
        self.imgsz = int(model_cfg.get("imgsz", 416))
        raw_map = model_cfg.get("class_map") or CLASS_MAP
        self.class_map: dict[int, str] = {int(k): str(v).lower() for k, v in dict(raw_map).items()}

        cameras_cfg = cfg.get("cameras") or _DEFAULT_CAMERAS
        self._cameras: dict[str, _CameraRuntime] = {}
        for cam_cfg in cameras_cfg:
            cam_id = str(cam_cfg["camera_id"])
            env_key = str(cam_cfg.get("rtsp_uri_env_key") or cam_cfg.get("env_key") or "")
            raw_allowed = cam_cfg.get("allowed_directions") or ("IN", "OUT")
            allowed = tuple(str(d).upper() for d in raw_allowed if str(d).upper() in ("IN", "OUT")) or ("IN", "OUT")
            self._cameras[cam_id] = _CameraRuntime(
                camera_id=cam_id,
                display_name=str(cam_cfg.get("display_name", cam_id)),
                env_key=env_key,
                line=_line_from_cfg(cam_cfg),
                allowed_directions=allowed,
            )

        self._model: Any = None
        self._model_lock = threading.Lock()
        self._model_error: str | None = None

    @staticmethod
    def _load_config(config_path: str | Path | None) -> dict[str, Any]:
        if config_path is None:
            return {}
        path = Path(config_path)
        if not path.exists():
            return {}
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:  # noqa: BLE001 - a broken config must not take the service down
            return {}

    def _get_model(self) -> Any:
        with self._model_lock:
            if self._model is not None:
                return self._model
            p = Path(self.weights_path)
            if not p.exists():
                self._model_error = f"Weights not found: {p}"
                return None
            try:
                from ultralytics import YOLO

                self._model = YOLO(str(p))
                self._model_error = None
                return self._model
            except Exception as exc:
                self._model_error = str(exc)
                return None

    def model_info(self) -> dict[str, Any]:
        p = Path(self.weights_path)
        return {
            "weights_path": str(p),
            "weights_exists": p.exists(),
            "loaded": self._model is not None,
            "error": self._model_error,
            "imgsz": self.imgsz,
            "conf_threshold": self.conf_threshold,
        }

    def cameras_status(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cam in self._cameras.values():
            with cam.lock:
                out.append(
                    {
                        "camera_id": cam.camera_id,
                        "display_name": cam.display_name,
                        "env_key": cam.env_key,
                        "source_configured": bool(_load_env_value(cam.env_key)),
                        "capturing": cam.capturing,
                        "fps": round(cam.fps, 1),
                        "frames_captured": cam.frames_captured,
                        "frames_read": cam.frames_read,
                        "corrupt_frames": cam.corrupt_frames,
                        "active_tracks": len(cam.tracks),
                        "line": cam.line.as_dict(),
                        "last_error": cam.last_error,
                    }
                )
        return out

    def status_payload(self, target_date: str | None = None) -> dict[str, Any]:
        daily = self.store.get_daily_summary(target_date)
        return {
            "daily_summary": daily,
            "cameras": self.cameras_status(),
            "model": self.model_info(),
        }

    def start_camera(self, camera_id: str, source: str | None = None) -> dict[str, Any]:
        if camera_id not in self._cameras:
            raise KeyError(f"Camera '{camera_id}' not found")
        cam = self._cameras[camera_id]
        raw_src = source.strip() if source and source.strip() else _load_env_value(cam.env_key)
        if not raw_src:
            raise ValueError(f"No RTSP URI configured for {camera_id} ({cam.env_key})")
        src: str | int = int(raw_src) if raw_src.isdigit() else raw_src

        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|max_delay;500000")
        self.stop_camera(camera_id)
        stop = threading.Event()
        with cam.lock:
            cam.stop_event = stop
            cam.last_error = None
            cam.capturing = True
            cam.fps = 0.0
            cam.tracks.clear()
            cam.latest_frame = None
            cam.latest_frame_seq = 0
            cam.latest_corrupt = False
            cam.latest_jpeg = None
        reader = threading.Thread(target=self._reader_loop, args=(cam, src, stop), name=f"gate-reader-{camera_id}", daemon=True)
        proc = threading.Thread(target=self._process_loop, args=(cam, stop), name=f"gate-count-{camera_id}", daemon=True)
        cam.thread = proc
        reader.start()
        proc.start()
        return {"camera_id": camera_id, "capturing": True}

    def stop_camera(self, camera_id: str) -> bool:
        if camera_id not in self._cameras:
            raise KeyError(f"Camera '{camera_id}' not found")
        cam = self._cameras[camera_id]
        was_running = cam.capturing
        stop = cam.stop_event
        stop.set()
        for t in (cam.thread,):
            if t is not None and t.is_alive():
                t.join(timeout=3.0)
        with cam.lock:
            cam.capturing = False
            cam.fps = 0.0
            cam.latest_frame = None
            cam.latest_jpeg = None
        return was_running

    # ------------------------------------------------------------------ tracking
    def _update_tracks_and_count(
        self,
        cam: _CameraRuntime,
        detections: list[tuple[str, float, float, float, float, float]],
        frame_w: int,
        frame_h: int,
        now: float,
    ) -> list[tuple[int, str, float, float, float, float, float]]:
        """Associate detections to tracks and count segment-line crossings.

        Detections are (vehicle_class, conf, x1, y1, x2, y2) in pixels.  Tracks
        use normalised (0..1) coordinates so all geometry (line, deadband,
        velocities) is resolution independent.
        """
        w = max(1, frame_w)
        h = max(1, frame_h)
        dets: list[tuple[str, float, tuple[float, float, float, float], float, float]] = []
        for vclass, conf, x1, y1, x2, y2 in detections:
            nx1, ny1, nx2, ny2 = x1 / w, y1 / h, x2 / w, y2 / h
            dets.append((vclass, float(conf), (nx1, ny1, nx2, ny2), (nx1 + nx2) / 2.0, (ny1 + ny2) / 2.0))
        if not dets:
            for tid in [tid for tid, tr in cam.tracks.items() if now - tr.last_seen > 3.0]:
                cam.tracks.pop(tid, None)
            return []

        # Greedy global assignment by cost (predicted box IoU + centre distance).
        pairs: list[tuple[float, int, int]] = []
        for tid, tr in cam.tracks.items():
            dt = min(1.0, max(0.0, now - tr.last_seen))
            pred_cx = tr.cx + tr.vx * dt
            pred_cy = tr.cy + tr.vy * dt
            shift_x, shift_y = pred_cx - tr.cx, pred_cy - tr.cy
            pred_box = (tr.box[0] + shift_x, tr.box[1] + shift_y, tr.box[2] + shift_x, tr.box[3] + shift_y)
            # First-sighting tracks have no velocity yet, so allow a wider centre gate.
            dist_gate = 0.35 if tr.hits < 2 else 0.06
            for di, (vclass, conf, box, cx, cy) in enumerate(dets):
                iou = _box_iou(pred_box, box)
                dist = float(np.hypot(cx - pred_cx, cy - pred_cy))
                if iou < 0.05 and dist > dist_gate:
                    continue
                # Class identity is a strong cue: a truck detection must not
                # steal a parked car track just because their boxes overlap.
                cost = (1.0 - iou) + 0.6 * (dist / dist_gate) + (0.0 if vclass == tr.vehicle_class else 0.6)
                pairs.append((cost, tid, di))
        pairs.sort(key=lambda p: p[0])

        matched_tracks: set[int] = set()
        matched_dets: set[int] = set()
        retire_tracks: list[int] = []
        for _cost, tid, di in pairs:
            if tid in matched_tracks or di in matched_dets:
                continue
            matched_tracks.add(tid)
            matched_dets.add(di)
            tr = cam.tracks[tid]
            vclass, conf, box, cx, cy = dets[di]
            dt = max(1e-3, now - tr.last_seen)
            inst_vx = float(np.clip((cx - tr.cx) / dt, -3.0, 3.0))
            inst_vy = float(np.clip((cy - tr.cy) / dt, -3.0, 3.0))
            if tr.hits < 2:
                tr.vx, tr.vy = inst_vx, inst_vy
            else:
                tr.vx = 0.5 * tr.vx + 0.5 * inst_vx
                tr.vy = 0.5 * tr.vy + 0.5 * inst_vy
            prev_cx, prev_cy = tr.cx, tr.cy
            tr.cx, tr.cy = cx, cy
            tr.box = box
            tr.conf = conf
            tr.last_seen = now
            tr.hits += 1
            tr.votes[vclass] = tr.votes.get(vclass, 0.0) + conf
            tr.vehicle_class = max(tr.votes.items(), key=lambda kv: kv[1])[0]
            side_val = cam.line.side(tr.cx, tr.cy)
            db = cam.line.deadband_norm
            new_state = 1 if side_val > db else (-1 if side_val < -db else 0)
            if new_state != 0:
                if tr.side != 0 and new_state != tr.side and not tr.counted:
                    direction = cam.line.crossing_between(tr.anchor_x, tr.anchor_y, tr.side, tr.cx, tr.cy)
                    if direction is not None and direction in cam.allowed_directions:
                        tr.counted = True
                        self.store.record_event(
                            camera_id=cam.camera_id,
                            vehicle_class=tr.vehicle_class,
                            direction=direction,
                            confidence=tr.conf,
                            track_id=tr.track_id,
                        )
                        # Retire the track as soon as it counts so the rest of
                        # this vehicle's journey cannot be absorbed by a stale
                        # counted track (which would suppress a later crossing).
                        retire_tracks.append(tid)
                tr.side = new_state
                tr.anchor_x, tr.anchor_y = tr.cx, tr.cy

        for di, (vclass, conf, box, cx, cy) in enumerate(dets):
            if di in matched_dets:
                continue
            tid = cam.next_track_id
            cam.next_track_id += 1
            side_val = cam.line.side(cx, cy)
            db = cam.line.deadband_norm
            init_state = 1 if side_val > db else (-1 if side_val < -db else 0)
            cam.tracks[tid] = _Track(
                track_id=tid,
                vehicle_class=vclass,
                cx=cx,
                cy=cy,
                box=box,
                conf=conf,
                last_seen=now,
                votes={vclass: conf},
                anchor_x=cx,
                anchor_y=cy,
                side=init_state,
            )

        for tid in retire_tracks:
            cam.tracks.pop(tid, None)

        stale = [tid for tid, tr in cam.tracks.items() if now - tr.last_seen > 3.0]
        for tid in stale:
            cam.tracks.pop(tid, None)

        rendered: list[tuple[int, str, float, float, float, float, float]] = []
        for tr in cam.tracks.values():
            x1, y1, x2, y2 = tr.box
            rendered.append((tr.track_id, tr.vehicle_class, tr.conf, x1 * w, y1 * h, x2 * w, y2 * h))
        return rendered

    # ------------------------------------------------------------------ threads
    def _reader_loop(self, cam: _CameraRuntime, src: str | int, stop: threading.Event) -> None:
        """Continuously drain the RTSP stream so the decoder never falls behind.

        OpenCV's VideoCapture buffers only a few frames; if inference is slower
        than the NVR stream, frames are dropped mid-GOP and HEVC reference loss
        smears the picture.  This thread reads every frame as it arrives, flags
        corrupted frames and publishes only the newest one for inference.
        """
        is_rtsp = isinstance(src, str) and src.lower().startswith("rtsp")
        backoff = 1.0
        while not stop.is_set():
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG) if is_rtsp else cv2.VideoCapture(src)
            if not cap.isOpened():
                cap.release()
                with cam.lock:
                    cam.capturing = False
                    cam.last_error = "Could not open video stream"
                if stop.wait(backoff):
                    break
                backoff = min(30.0, backoff * 2.0)
                continue

            backoff = 1.0
            with cam.lock:
                cam.capturing = True
                cam.last_error = None
            try:
                while not stop.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        with cam.lock:
                            cam.capturing = False
                            cam.last_error = "Stream lost — reconnecting..."
                        break
                    bad = is_corrupt_frame(frame)
                    now = time.monotonic()
                    with cam.lock:
                        cam.frames_read += 1
                        cam.latest_frame = frame
                        cam.latest_frame_seq += 1
                        cam.latest_corrupt = bad
                        if bad:
                            cam.corrupt_frames += 1
                        if not bad and cam.last_error and cam.last_error.startswith("Decoding"):
                            cam.last_error = None
            finally:
                cap.release()
            if not stop.is_set():
                stop.wait(0.3)

    def _process_loop(self, cam: _CameraRuntime, stop: threading.Event) -> None:
        model = self._get_model()
        last_seq = 0
        t_last = time.monotonic()
        ema_fps = 0.0
        try:
            while not stop.is_set():
                with cam.lock:
                    seq = cam.latest_frame_seq
                    frame = cam.latest_frame
                    corrupt = cam.latest_corrupt
                if frame is None or seq == last_seq:
                    stop.wait(0.004)
                    continue
                last_seq = seq
                if corrupt:
                    with cam.lock:
                        cam.last_error = "Decoding errors — skipping corrupted frames"
                    stop.wait(0.004)
                    continue

                now = time.monotonic()
                if frame.shape[1] > 1280:
                    # Main streams are 2560x1440; work at 1280x720 (all geometry is normalised).
                    frame = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA)
                h, w = frame.shape[:2]
                detections: list[tuple[str, float, float, float, float, float]] = []
                if model is not None:
                    results = model.predict(source=frame, conf=self.conf_threshold, imgsz=self.imgsz, verbose=False)
                    for r in results:
                        if r.boxes is None:
                            continue
                        for cls_t, conf_t, xyxy_t in zip(r.boxes.cls, r.boxes.conf, r.boxes.xyxy):
                            cid = int(cls_t.item())
                            if cid not in self.class_map:
                                continue
                            x1, y1, x2, y2 = (float(v) for v in xyxy_t.tolist())
                            detections.append((self.class_map[cid], float(conf_t.item()), x1, y1, x2, y2))

                tracked = self._update_tracks_and_count(cam, detections, w, h, now)

                ax, ay = int(cam.line.ax * w), int(cam.line.ay * h)
                bx, by = int(cam.line.bx * w), int(cam.line.by * h)
                cv2.line(frame, (ax, ay), (bx, by), (0, 215, 255), 2)
                for tid, vclass, conf, x1, y1, x2, y2 in tracked:
                    color = (40, 180, 70) if vclass == "car" else (30, 80, 230)
                    cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), color, 2)
                    cv2.putText(
                        frame,
                        f"#{tid} {vclass} {conf:.2f}",
                        (int(x1), max(18, int(y1) - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.55,
                        color,
                        2,
                        cv2.LINE_AA,
                    )

                ok_enc, enc = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
                dt = max(0.001, now - t_last)
                t_last = now
                ema_fps = ema_fps * 0.8 + (1.0 / dt) * 0.2
                if ok_enc:
                    with cam.lock:
                        cam.latest_jpeg = enc.tobytes()
                        cam.frames_captured += 1
                        cam.fps = float(ema_fps)
                        cam.last_error = None
        finally:
            with cam.lock:
                if cam.stop_event is stop:
                    cam.capturing = False
                    cam.fps = 0.0

    def get_snapshot_jpeg(self, camera_id: str) -> bytes:
        if camera_id not in self._cameras:
            raise KeyError(f"Camera '{camera_id}' not found")
        cam = self._cameras[camera_id]
        with cam.lock:
            if cam.latest_jpeg:
                return cam.latest_jpeg
        return _placeholder_jpeg(cam.display_name)

    def mjpeg_generator(self, camera_id: str) -> Iterator[bytes]:
        if camera_id not in self._cameras:
            raise KeyError(f"Camera '{camera_id}' not found")
        cam = self._cameras[camera_id]
        while not cam.stop_event.is_set():
            jpg = self.get_snapshot_jpeg(camera_id)
            yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode("ascii") + b"\r\n\r\n" + jpg + b"\r\n"
            time.sleep(0.15)

    def shutdown(self) -> None:
        for camera_id in list(self._cameras):
            try:
                self.stop_camera(camera_id)
            except Exception:  # noqa: BLE001
                pass
