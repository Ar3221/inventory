"""45-minute live TCP dataset collector for CONE 2 (201) & CONE 3 (701) pouch counting."""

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

IST = ZoneInfo("Asia/Kolkata")


def run_pouch_collection(
    duration_min: float = 45.0,
    interval_s: float = 2.0,
    output_dir: str = "pouch_dataset/session_45m",
) -> None:
    load_dotenv(Path.cwd() / ".env")
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")
    cfg = yaml.safe_load(Path("config/pouch_manufacturing.yaml").read_text(encoding="utf-8"))

    out_root = Path(output_dir)
    caps: dict[str, cv2.VideoCapture] = {}
    counts: dict[str, dict[str, int]] = {}
    for c in cfg["cameras"]:
        cid = c["camera_id"]
        (out_root / cid / "chute_crops").mkdir(parents=True, exist_ok=True)
        (out_root / cid / "full_frames").mkdir(parents=True, exist_ok=True)
        url = os.environ[c["rtsp_uri_env_key"]]
        caps[cid] = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        counts[cid] = {"crops_saved": 0, "full_frames_saved": 0, "read_errors": 0}

    start_dt = datetime.now(tz=IST)
    end_dt = start_dt + timedelta(minutes=duration_min)
    next_log = time.monotonic() + 300.0
    tick = 0

    print(
        f"[{start_dt.strftime('%H:%M:%S')}] Starting {duration_min:.0f}-min CONE 2 + CONE 3 capture "
        f"until {end_dt.strftime('%H:%M:%S')} IST",
        flush=True,
    )

    try:
        while datetime.now(tz=IST) < end_dt:
            t0 = time.monotonic()
            tick += 1
            now = datetime.now(tz=IST)
            ts = now.strftime("%Y%m%d_%H%M%S_%f")

            for c in cfg["cameras"]:
                cid = c["camera_id"]
                cap = caps[cid]
                if not cap.isOpened():
                    cap.release()
                    caps[cid] = cv2.VideoCapture(os.environ[c["rtsp_uri_env_key"]], cv2.CAP_FFMPEG)
                    counts[cid]["read_errors"] += 1
                    continue
                ok, frame = cap.read()
                if not ok or frame is None:
                    counts[cid]["read_errors"] += 1
                    cap.release()
                    caps[cid] = cv2.VideoCapture(os.environ[c["rtsp_uri_env_key"]], cv2.CAP_FFMPEG)
                    continue
                h, w = frame.shape[:2]
                x1, y1 = int(c["chute_roi_norm"][0] * w), int(c["chute_roi_norm"][1] * h)
                x2, y2 = int(c["chute_roi_norm"][2] * w), int(c["chute_roi_norm"][3] * h)
                crop = frame[y1:y2, x1:x2]
                if crop.size > 0:
                    cv2.imwrite(str(out_root / cid / "chute_crops" / f"{cid}_{ts}.jpg"), crop)
                    counts[cid]["crops_saved"] += 1
                # Save full frame every 10th tick (~every 20s) to keep disk usage light
                if tick % 10 == 1:
                    small = cv2.resize(frame, (1280, 720)) if w > 1280 else frame
                    cv2.imwrite(
                        str(out_root / cid / "full_frames" / f"{cid}_{ts}.jpg"),
                        small,
                        [int(cv2.IMWRITE_JPEG_QUALITY), 80],
                    )
                    counts[cid]["full_frames_saved"] += 1

            if time.monotonic() >= next_log:
                print(f"[{now.strftime('%H:%M:%S')}] progress tick={tick} | {counts}", flush=True)
                next_log = time.monotonic() + 300.0

            sleep_for = interval_s - (time.monotonic() - t0)
            if sleep_for > 0:
                time.sleep(sleep_for)
    finally:
        for cap in caps.values():
            cap.release()

    summary = {
        "started_at": start_dt.isoformat(),
        "ended_at": datetime.now(tz=IST).isoformat(),
        "ticks": tick,
        "counts": counts,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("=== 45-MIN POUCH CAPTURE COMPLETE ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    run_pouch_collection()
