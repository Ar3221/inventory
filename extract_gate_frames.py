import argparse
import os
import time
from pathlib import Path

import cv2
import numpy as np

VIDEO_EXTENSIONS = {".mp4", ".avi", ".mkv", ".dav"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
COCO_TO_CUSTOM = {2: 0, 7: 1}
CLASS_NAMES = ["car", "truck"]


def load_env_value(key: str, env_path: Path = Path(".env")) -> str | None:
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


def is_corrupted(frame: np.ndarray | None) -> bool:
    if frame is None or frame.size == 0:
        return True
    if len(frame.shape) < 2 or frame.shape[0] < 16 or frame.shape[1] < 16:
        return True
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    if float(np.std(gray)) < 8.0:
        return True
    if frame.ndim == 3:
        b, g, r = cv2.split(frame)
        green_mask = (g > 90) & (g.astype(np.int16) - r.astype(np.int16) > 40) & (g.astype(np.int16) - b.astype(np.int16) > 40)
        if float(np.mean(green_mask)) > 0.35:
            return True
    return False


def is_blurry(frame: np.ndarray, threshold: float) -> bool:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    return float(cv2.Laplacian(gray, cv2.CV_64F).var()) < threshold


def extract_from_rtsp(
    rtsp_url: str,
    frames_dir: Path,
    stream_name: str,
    interval: float,
    max_frames: int,
    duration_s: float,
    skip_blur: bool,
    blur_threshold: float,
    lighting: str | None,
) -> list[Path]:
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000"
    cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        raise RuntimeError(f"Could not connect to RTSP stream for {stream_name}")

    frames_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(15):
        cap.read()
    saved_paths: list[Path] = []
    saved_count = 0
    blurry_count = 0
    corrupt_count = 0
    next_capture = time.monotonic()
    deadline = time.monotonic() + duration_s if duration_s > 0 else float("inf")
    stem = stream_name.replace(" ", "_")

    while saved_count < max_frames and time.monotonic() < deadline:
        ok, frame = cap.read()
        if not ok:
            time.sleep(0.1)
            continue

        now = time.monotonic()
        if now < next_capture:
            continue
        next_capture = now + interval

        if is_corrupted(frame):
            corrupt_count += 1
        elif skip_blur and is_blurry(frame, blur_threshold):
            blurry_count += 1
        else:
            saved_count += 1
            suffix = f"{lighting}_{saved_count:05d}" if lighting else f"{saved_count:05d}"
            out_path = frames_dir / f"{stem}_{suffix}.jpg"
            if cv2.imwrite(str(out_path), frame):
                saved_paths.append(out_path)
            else:
                saved_count -= 1
                corrupt_count += 1

    cap.release()
    print(
        f"{stream_name}: saved={saved_count} | skipped_blurry={blurry_count} | skipped_corrupt={corrupt_count}"
    )
    print(
        f"TOTAL: streams=1 | saved={saved_count} | skipped_blurry={blurry_count} | skipped_corrupt={corrupt_count}"
    )
    return saved_paths


def extract_frames(
    input_dir: Path,
    frames_dir: Path,
    interval: float,
    skip_blur: bool,
    blur_threshold: float,
    lighting: str | None,
) -> list[Path]:
    if not input_dir.exists():
        raise FileNotFoundError(f"Input folder not found: {input_dir}")

    videos = sorted(
        p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    )
    if not videos:
        print(f"No video files ({', '.join(sorted(VIDEO_EXTENSIONS))}) found in {input_dir}")
        return []

    frames_dir.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []
    total_saved = 0
    total_blurry = 0
    total_corrupt = 0

    for video_path in videos:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            print(f"[SKIP] Could not open {video_path.name}")
            continue

        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if fps <= 0.1 or fps > 240.0 or np.isnan(fps):
            fps = 25.0
        step = max(1, int(round(fps * interval)))

        frame_idx = 0
        saved_count = 0
        blurry_count = 0
        corrupt_count = 0
        stem = video_path.stem.replace(" ", "_")

        while True:
            ok, frame = cap.read()
            if not ok:
                break

            if frame_idx % step == 0:
                if is_corrupted(frame):
                    corrupt_count += 1
                elif skip_blur and is_blurry(frame, blur_threshold):
                    blurry_count += 1
                else:
                    saved_count += 1
                    suffix = f"{lighting}_{saved_count:05d}" if lighting else f"{saved_count:05d}"
                    out_path = frames_dir / f"{stem}_{suffix}.jpg"
                    if cv2.imwrite(str(out_path), frame):
                        saved_paths.append(out_path)
                    else:
                        saved_count -= 1
                        corrupt_count += 1

            frame_idx += 1

        cap.release()
        total_saved += saved_count
        total_blurry += blurry_count
        total_corrupt += corrupt_count
        print(
            f"{video_path.name}: saved={saved_count} | skipped_blurry={blurry_count} | skipped_corrupt={corrupt_count}"
        )

    print(
        f"TOTAL: videos={len(videos)} | saved={total_saved} | skipped_blurry={total_blurry} | skipped_corrupt={total_corrupt}"
    )
    return saved_paths


def autolabel_frames(
    frames_dir: Path,
    labels_dir: Path,
    model_path: str,
    conf: float,
    imgsz: int,
) -> None:
    from ultralytics import YOLO

    images = sorted(
        p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )
    if not images:
        print(f"No images found in {frames_dir} for pre-labeling.")
        return

    labels_dir.mkdir(parents=True, exist_ok=True)
    (labels_dir / "classes.txt").write_text("\n".join(CLASS_NAMES) + "\n", encoding="utf-8")

    model = YOLO(model_path)
    cars = 0
    trucks = 0
    empty_frames = 0

    for img_path in images:
        results = model.predict(
            source=str(img_path),
            classes=list(COCO_TO_CUSTOM.keys()),
            conf=conf,
            imgsz=imgsz,
            verbose=False,
        )
        lines: list[str] = []
        for r in results:
            boxes = r.boxes
            if boxes is None or len(boxes) == 0:
                continue
            for cls_tensor, xywhn_tensor in zip(boxes.cls, boxes.xywhn):
                coco_id = int(cls_tensor.item())
                if coco_id not in COCO_TO_CUSTOM:
                    continue
                custom_id = COCO_TO_CUSTOM[coco_id]
                cx, cy, w, h = (float(v) for v in xywhn_tensor.tolist())
                lines.append(f"{custom_id} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}")
                if custom_id == 0:
                    cars += 1
                else:
                    trucks += 1

        label_path = labels_dir / f"{img_path.stem}.txt"
        label_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        if not lines:
            empty_frames += 1

    print(
        f"PRE-LABELS: frames={len(images)} | cars={cars} | trucks={trucks} | empty_frames={empty_frames} | dir={labels_dir}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract CCTV frames from Prama NVR clips or live RTSP stream and optionally pre-label cars and trucks with YOLO."
    )
    parser.add_argument("--input", type=Path, default=Path("nvr_clips"))
    parser.add_argument("--rtsp-env", type=str, default=None)
    parser.add_argument("--stream-name", type=str, default="cam49_main_gate_2")
    parser.add_argument("--max-frames", type=int, default=20)
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--frames-dir", type=Path, default=Path("frames"))
    parser.add_argument("--labels-dir", type=Path, default=Path("labels"))
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--skip-blur", action="store_true")
    parser.add_argument("--blur-threshold", type=float, default=40.0)
    parser.add_argument("--lighting", type=str, default=None)
    parser.add_argument("--autolabel", action="store_true")
    parser.add_argument("--skip-extract", action="store_true")
    parser.add_argument("--model", type=str, default="yolo26n.pt")
    parser.add_argument("--conf", type=float, default=0.25)
    parser.add_argument("--imgsz", type=int, default=640)
    args = parser.parse_args()

    if not args.skip_extract:
        if args.rtsp_env:
            rtsp_url = load_env_value(args.rtsp_env)
            if not rtsp_url:
                raise ValueError(f"Environment variable '{args.rtsp_env}' not found in .env")
            extract_from_rtsp(
                rtsp_url=rtsp_url,
                frames_dir=args.frames_dir,
                stream_name=args.stream_name,
                interval=args.interval,
                max_frames=args.max_frames,
                duration_s=args.duration,
                skip_blur=args.skip_blur,
                blur_threshold=args.blur_threshold,
                lighting=args.lighting,
            )
        else:
            extract_frames(
                input_dir=args.input,
                frames_dir=args.frames_dir,
                interval=args.interval,
                skip_blur=args.skip_blur,
                blur_threshold=args.blur_threshold,
                lighting=args.lighting,
            )

    if args.autolabel:
        autolabel_frames(
            frames_dir=args.frames_dir,
            labels_dir=args.labels_dir,
            model_path=args.model,
            conf=args.conf,
            imgsz=args.imgsz,
        )


if __name__ == "__main__":
    main()
