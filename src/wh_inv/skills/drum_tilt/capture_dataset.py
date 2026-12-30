"""Capture frames from the PRAMA RTSP stream or exported video into sequence folders for annotation.

Usage:
    python -m wh_inv.skills.drum_tilt.capture_dataset --sequence seq_mon_am --count 120 --interval-s 2.0
"""

from __future__ import annotations

import argparse
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2

IST = ZoneInfo("Asia/Kolkata")


def capture_sequence(
    source: str,
    sequence_name: str,
    *,
    output_root: str | Path = "data/drum_dataset/raw_sequences",
    count: int = 120,
    interval_s: float = 2.0,
) -> Path:
    out_dir = Path(output_root) / sequence_name
    out_dir.mkdir(parents=True, exist_ok=True)
    src: str | int = int(source) if source.strip().isdigit() else source.strip()
    cap = cv2.VideoCapture(src)
    if not cap.isOpened():
        raise RuntimeError("Could not open camera/video source.")

    saved = 0
    try:
        while saved < count:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            ts = datetime.now(tz=IST).strftime("%Y%m%d_%H%M%S_%f")
            fname = out_dir / f"{sequence_name}_{saved:04d}_{ts}.jpg"
            cv2.imwrite(str(fname), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
            saved += 1
            if saved < count and interval_s > 0:
                time.sleep(interval_s)
    finally:
        cap.release()
    print(f"Captured {saved} frames into {out_dir}")
    return out_dir


def main() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser(description="Capture CCTV frames for drum tilt annotation.")
    parser.add_argument("--source", default=os.environ.get("DRUM_CAM_RTSP_URI", ""))
    parser.add_argument("--sequence", required=True, help="Sequence folder name (for sequence-level split)")
    parser.add_argument("--count", type=int, default=120)
    parser.add_argument("--interval-s", type=float, default=2.0)
    args = parser.parse_args()
    if not args.source:
        raise SystemExit("Provide --source or set DRUM_CAM_RTSP_URI in .env.")
    capture_sequence(args.source, args.sequence, count=args.count, interval_s=args.interval_s)


if __name__ == "__main__":
    main()
