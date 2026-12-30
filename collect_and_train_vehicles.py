import argparse
import os
import random
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import torch

from extract_gate_frames import (
    CLASS_NAMES,
    IMAGE_EXTENSIONS,
    autolabel_frames,
    is_blurry,
    is_corrupted,
    load_env_value,
)


def capture_stream_worker(
    stream_name: str,
    rtsp_url: str,
    frames_dir: Path,
    duration_s: float,
    interval_s: float,
    skip_blur: bool,
    blur_threshold: float,
    lighting: str | None,
    stats: dict[str, int],
) -> None:
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;8000000"
    frames_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + duration_s
    next_capture = time.monotonic()
    next_log = time.monotonic() + 300.0
    saved = 0
    blurry = 0
    corrupt = 0
    reconnects = 0
    cap = None

    while time.monotonic() < deadline:
        if cap is None or not cap.isOpened():
            cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
            if not cap.isOpened():
                reconnects += 1
                time.sleep(3.0)
                continue
            for _ in range(15):
                cap.read()

        ok, frame = cap.read()
        if not ok:
            cap.release()
            cap = None
            reconnects += 1
            time.sleep(2.0)
            continue

        now = time.monotonic()
        if now >= next_log:
            remaining_min = max(0.0, (deadline - now) / 60.0)
            print(
                f"[{stream_name}] progress: saved={saved} blurry={blurry} corrupt={corrupt} reconnects={reconnects} remaining={remaining_min:.1f}m",
                flush=True,
            )
            next_log = now + 300.0

        if now < next_capture:
            continue
        next_capture = now + interval_s

        if is_corrupted(frame):
            corrupt += 1
            continue
        if skip_blur and is_blurry(frame, blur_threshold):
            blurry += 1
            continue

        saved += 1
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        tag = f"{lighting}_" if lighting else ""
        out_path = frames_dir / f"{stream_name}_{tag}{stamp}_{saved:05d}.jpg"
        if not cv2.imwrite(str(out_path), frame):
            saved -= 1
            corrupt += 1

    if cap is not None:
        cap.release()

    stats["saved"] = saved
    stats["blurry"] = blurry
    stats["corrupt"] = corrupt
    stats["reconnects"] = reconnects
    print(
        f"[{stream_name}] DONE: saved={saved} | skipped_blurry={blurry} | skipped_corrupt={corrupt} | reconnects={reconnects}",
        flush=True,
    )


def build_yolo_dataset(
    frames_dir: Path,
    labels_dir: Path,
    dataset_dir: Path,
    val_ratio: float = 0.2,
    seed: int = 42,
) -> dict[str, int]:
    images = sorted(
        p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )
    positives: list[tuple[Path, Path]] = []
    negatives: list[tuple[Path, Path]] = []

    for img in images:
        lbl = labels_dir / f"{img.stem}.txt"
        if not lbl.exists():
            continue
        content = lbl.read_text(encoding="utf-8").strip()
        if content:
            positives.append((img, lbl))
        else:
            negatives.append((img, lbl))

    rng = random.Random(seed)
    rng.shuffle(positives)
    rng.shuffle(negatives)

    max_neg = max(5, int(len(positives) * 0.25)) if positives else len(negatives)
    selected = positives + negatives[:max_neg]
    rng.shuffle(selected)

    if len(selected) < 2:
        raise RuntimeError(f"Not enough labeled frames to train: {len(selected)}")

    val_count = max(1, int(round(len(selected) * val_ratio)))
    val_items = selected[:val_count]
    train_items = selected[val_count:]

    if dataset_dir.exists():
        shutil.rmtree(dataset_dir)
    for split in ("train", "val"):
        (dataset_dir / "images" / split).mkdir(parents=True, exist_ok=True)
        (dataset_dir / "labels" / split).mkdir(parents=True, exist_ok=True)

    for split, items in (("train", train_items), ("val", val_items)):
        for img, lbl in items:
            shutil.copy2(img, dataset_dir / "images" / split / img.name)
            shutil.copy2(lbl, dataset_dir / "labels" / split / lbl.name)

    yaml_text = "\n".join(
        [
            f"path: {dataset_dir.resolve().as_posix()}",
            "train: images/train",
            "val: images/val",
            f"nc: {len(CLASS_NAMES)}",
            "names:",
            *[f"  {i}: {name}" for i, name in enumerate(CLASS_NAMES)],
            "",
        ]
    )
    (dataset_dir / "dataset.yaml").write_text(yaml_text, encoding="utf-8")

    return {
        "total_images": len(images),
        "positives": len(positives),
        "negatives_available": len(negatives),
        "negatives_used": min(len(negatives), max_neg),
        "train": len(train_items),
        "val": len(val_items),
    }


def train_vehicle_model(
    dataset_yaml: Path,
    base_model: str,
    epochs: int,
    imgsz: int,
    batch: int,
    out_dir: Path,
) -> Path | None:
    from ultralytics import YOLO

    device = 0 if torch.cuda.is_available() else "cpu"
    run_name = f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    print(
        f"[TRAIN] starting: model={base_model} device={device} epochs={epochs} imgsz={imgsz} batch={batch}",
        flush=True,
    )
    model = YOLO(base_model)
    model.train(
        data=str(dataset_yaml),
        epochs=epochs,
        imgsz=imgsz,
        batch=batch,
        device=device,
        project=str(out_dir.resolve()),
        name=run_name,
        exist_ok=True,
        verbose=True,
    )
    best_pt = out_dir / run_name / "weights" / "best.pt"
    if best_pt.exists():
        target = out_dir / "best.pt"
        shutil.copy2(best_pt, target)
        print(f"[TRAIN] saved best weights to {target}", flush=True)
        return target
    print("[TRAIN] finished, but best.pt was not found.", flush=True)
    return None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Capture 45 min footage from camera 49 & 51, auto-label vehicles, and train YOLO."
    )
    parser.add_argument("--duration", type=float, default=2700.0)
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--skip-blur", action="store_true", default=True)
    parser.add_argument("--blur-threshold", type=float, default=40.0)
    parser.add_argument("--lighting", type=str, default=None)
    parser.add_argument("--frames-dir", type=Path, default=Path("frames"))
    parser.add_argument("--labels-dir", type=Path, default=Path("labels"))
    parser.add_argument("--dataset-dir", type=Path, default=Path("vehicle_dataset"))
    parser.add_argument("--models-dir", type=Path, default=Path("models/vehicle_gate"))
    parser.add_argument("--model", type=str, default="yolo26n.pt")
    parser.add_argument("--conf", type=float, default=0.25)
    parser.add_argument("--epochs", type=int, default=15)
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--skip-capture", action="store_true")
    args = parser.parse_args()

    if not args.skip_capture:
        uri_49 = load_env_value("GATE_49_RTSP_URI")
        uri_51 = load_env_value("GATE_51_RTSP_URI")
        if not uri_49 or not uri_51:
            raise ValueError("Both GATE_49_RTSP_URI and GATE_51_RTSP_URI must be set in .env")

        stats_49: dict[str, int] = {}
        stats_51: dict[str, int] = {}
        print(
            f"[CAPTURE] starting dual-camera capture for {args.duration / 60:.1f} min (interval={args.interval}s)",
            flush=True,
        )
        t49 = threading.Thread(
            target=capture_stream_worker,
            args=(
                "cam49_main_gate_2",
                uri_49,
                args.frames_dir,
                args.duration,
                args.interval,
                args.skip_blur,
                args.blur_threshold,
                args.lighting,
                stats_49,
            ),
        )
        t51 = threading.Thread(
            target=capture_stream_worker,
            args=(
                "cam51_main_road",
                uri_51,
                args.frames_dir,
                args.duration,
                args.interval,
                args.skip_blur,
                args.blur_threshold,
                args.lighting,
                stats_51,
            ),
        )
        t49.start()
        t51.start()
        t49.join()
        t51.join()

    autolabel_frames(
        frames_dir=args.frames_dir,
        labels_dir=args.labels_dir,
        model_path=args.model,
        conf=args.conf,
        imgsz=args.imgsz,
    )

    split_stats = build_yolo_dataset(
        frames_dir=args.frames_dir,
        labels_dir=args.labels_dir,
        dataset_dir=args.dataset_dir,
    )
    print(f"[DATASET] {split_stats}", flush=True)

    train_vehicle_model(
        dataset_yaml=args.dataset_dir / "dataset.yaml",
        base_model=args.model,
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        out_dir=args.models_dir,
    )


if __name__ == "__main__":
    main()
