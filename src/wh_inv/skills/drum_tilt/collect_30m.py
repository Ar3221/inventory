"""30-minute live RTSP drum crop collector for real-world fine-tuning.

Samples the PRAMA 1280x720 stream every `interval_s` seconds, runs the current
classifier (`DRUM_YOLO_WEIGHTS`), saves crops into:
    drum_dataset/session_30m/{upright,tipped,blocked,low_conf}/
and saves a full 720p reference frame whenever any drum is tipped, blocked, or low_conf.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import yaml
from dotenv import load_dotenv
from ultralytics import YOLO

IST = ZoneInfo("Asia/Kolkata")


def run_collection(
    duration_min: float = 30.0,
    interval_s: float = 2.0,
    output_dir: str = "drum_dataset/session_30m",
    max_upright_per_drum: int = 300,
) -> None:
    load_dotenv(Path.cwd() / ".env")
    url = os.environ["DRUM_CAM_RTSP_URI"]
    weights = os.environ.get("DRUM_YOLO_WEIGHTS", "models/drum_tilt/yolo11n_cls_v2/best.pt")
    cfg = yaml.safe_load(Path("config/drum_tilt.yaml").read_text(encoding="utf-8"))
    model = YOLO(weights)

    out_root = Path(output_dir)
    for sub in ("upright", "tipped", "blocked", "low_conf", "events_full_frames"):
        (out_root / sub).mkdir(parents=True, exist_ok=True)

    counts = {
        d["drum_id"]: {"upright": 0, "tipped": 0, "blocked": 0, "low_conf": 0, "saved_upright": 0}
        for d in cfg["drums"]
    }
    start_dt = datetime.now(tz=IST)
    end_dt = start_dt + timedelta(minutes=duration_min)
    next_log = time.monotonic() + 300.0
    frames_ok = 0
    frames_failed = 0

    print(
        f"[{start_dt.strftime('%H:%M:%S')}] Starting {duration_min:.0f}-min capture "
        f"(interval={interval_s}s) until {end_dt.strftime('%H:%M:%S')} IST",
        flush=True,
    )

    # Force RTSP over TCP to prevent H.264 UDP packet-loss smearing
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    try:
        while datetime.now(tz=IST) < end_dt:
            t0 = time.monotonic()
            if not cap.isOpened():
                cap.release()
                time.sleep(2.0)
                cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                continue

            ok, frame = cap.read()
            if not ok or frame is None:
                frames_failed += 1
                cap.release()
                time.sleep(1.5)
                cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                continue

            frames_ok += 1
            h, w = frame.shape[:2]
            now = datetime.now(tz=IST)
            ts = now.strftime("%Y%m%d_%H%M%S_%f")
            interesting = False

            for d in cfg["drums"]:
                did = d["drum_id"]
                x1, y1, x2, y2 = d["roi_norm"]
                crop = frame[int(y1 * h) : int(y2 * h), int(x1 * w) : int(x2 * w)]
                if crop.size == 0:
                    continue
                res = model.predict(source=crop, imgsz=224, verbose=False)[0]
                lbl = str(model.names[int(res.probs.top1)]).lower()
                conf = float(res.probs.top1conf)
                bucket = lbl if conf >= 0.80 else "low_conf"
                counts[did][bucket] += 1

                if bucket == "upright":
                    if counts[did]["saved_upright"] < max_upright_per_drum:
                        cv2.imwrite(
                            str(out_root / "upright" / f"{did}_{ts}_{conf:.2f}.jpg"),
                            crop,
                        )
                        counts[did]["saved_upright"] += 1
                else:
                    interesting = True
                    cv2.imwrite(
                        str(out_root / bucket / f"{did}_{ts}_{lbl}_{conf:.2f}.jpg"),
                        crop,
                    )

            if interesting:
                cv2.imwrite(
                    str(out_root / "events_full_frames" / f"frame_{ts}.jpg"),
                    frame,
                    [int(cv2.IMWRITE_JPEG_QUALITY), 85],
                )

            if time.monotonic() >= next_log:
                print(
                    f"[{now.strftime('%H:%M:%S')}] progress frames={frames_ok} fail={frames_failed} | {counts}",
                    flush=True,
                )
                next_log = time.monotonic() + 300.0

            sleep_for = interval_s - (time.monotonic() - t0)
            if sleep_for > 0:
                time.sleep(sleep_for)
    finally:
        cap.release()

    summary = {
        "started_at": start_dt.isoformat(),
        "ended_at": datetime.now(tz=IST).isoformat(),
        "frames_ok": frames_ok,
        "frames_failed": frames_failed,
        "counts": counts,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("=== 30-MIN CAPTURE COMPLETE ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    run_collection()
