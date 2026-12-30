import argparse
import json
import os
import random
import shutil
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import torch
import yaml

from extract_gate_frames import load_env_value

CLASSES = ("blocked", "tipped", "upright")


def _is_corrupt(frame: np.ndarray | None) -> bool:
    if frame is None or frame.size == 0 or len(frame.shape) < 2:
        return True
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    if float(np.std(gray)) < 8.0:
        return True
    if frame.ndim == 3:
        b, g, r = cv2.split(frame)
        green = (g > 90) & (g.astype(np.int16) - r.astype(np.int16) > 40) & (g.astype(np.int16) - b.astype(np.int16) > 40)
        if float(np.mean(green)) > 0.35:
            return True
    return False


def _load_drum_rois(config_path: Path) -> list[tuple[str, tuple[float, float, float, float]]]:
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    rois: list[tuple[str, tuple[float, float, float, float]]] = []
    for d in data.get("drums", []):
        r = d["roi_norm"]
        rois.append((str(d["drum_id"]), (float(r[0]), float(r[1]), float(r[2]), float(r[3]))))
    return rois


def _crop_roi(frame: np.ndarray, roi_norm: tuple[float, float, float, float]) -> np.ndarray:
    h, w = frame.shape[:2]
    x1 = max(0, min(w - 1, int(round(roi_norm[0] * w))))
    y1 = max(0, min(h - 1, int(round(roi_norm[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(roi_norm[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(roi_norm[3] * h))))
    return frame[y1:y2, x1:x2]


def capture_20m_crops(
    rtsp_url: str,
    rois: list[tuple[str, tuple[float, float, float, float]]],
    model_path: Path,
    out_dir: Path,
    duration_s: float,
    interval_s: float,
    high_conf: float,
) -> dict[str, int]:
    from ultralytics import YOLO

    for cls in (*CLASSES, "low_conf", "events_full_frames"):
        (out_dir / cls).mkdir(parents=True, exist_ok=True)

    model = YOLO(str(model_path))
    names = {int(k): str(v).lower() for k, v in model.names.items()}
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;8000000"

    deadline = time.monotonic() + duration_s
    next_capture = time.monotonic()
    next_log = time.monotonic() + 300.0
    cap = None
    counts = {"frames": 0, "corrupt": 0, "reconnects": 0, "upright": 0, "tipped": 0, "blocked": 0, "low_conf": 0}

    print(f"[CAPTURE] Starting {duration_s / 60:.1f}m drum capture (interval={interval_s}s)...", flush=True)
    while time.monotonic() < deadline:
        if cap is None or not cap.isOpened():
            cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
            if not cap.isOpened():
                counts["reconnects"] += 1
                time.sleep(3.0)
                continue
            for _ in range(15):
                cap.read()

        ok, frame = cap.read()
        if not ok:
            cap.release()
            cap = None
            counts["reconnects"] += 1
            time.sleep(2.0)
            continue

        now = time.monotonic()
        if now >= next_log:
            rem = max(0.0, (deadline - now) / 60.0)
            print(f"[CAPTURE] progress: {counts} remaining={rem:.1f}m", flush=True)
            next_log = now + 300.0

        if now < next_capture:
            continue
        next_capture = now + interval_s

        if _is_corrupt(frame):
            counts["corrupt"] += 1
            continue

        counts["frames"] += 1
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        save_full = False

        for drum_id, roi in rois:
            crop = _crop_roi(frame, roi)
            if crop.size == 0:
                continue
            res = model.predict(source=crop, imgsz=224, verbose=False)[0]
            probs = res.probs
            if probs is None:
                continue
            top_idx = int(probs.top1)
            conf = float(probs.top1conf.item())
            label = names.get(top_idx, "upright")

            if conf >= high_conf and label in CLASSES:
                dest = out_dir / label / f"{drum_id}_{stamp}_{conf:.2f}.jpg"
                cv2.imwrite(str(dest), crop)
                counts[label] += 1
                if label in ("tipped", "blocked"):
                    save_full = True
            else:
                dest = out_dir / "low_conf" / f"{drum_id}_{stamp}_{label}_{conf:.2f}.jpg"
                cv2.imwrite(str(dest), crop)
                counts["low_conf"] += 1
                save_full = True

        if save_full:
            cv2.imwrite(str(out_dir / "events_full_frames" / f"frame_{stamp}.jpg"), frame)

    if cap is not None:
        cap.release()

    (out_dir / "capture_summary.json").write_text(json.dumps(counts, indent=2), encoding="utf-8")
    print(f"[CAPTURE] DONE: {counts}", flush=True)
    return counts


def build_cls_dataset(
    dataset_root: Path,
    target_dir: Path,
    max_upright: int = 600,
    val_ratio: float = 0.2,
    seed: int = 42,
) -> dict[str, dict[str, int]]:
    rng = random.Random(seed)
    sources = {
        "upright": [
            dataset_root / "session_20m" / "upright",
            dataset_root / "session_45m" / "upright",
            dataset_root / "session_30m" / "upright",
            dataset_root / "live_crops" / "upright",
        ],
        "tipped": [
            dataset_root / "session_20m" / "tipped",
            dataset_root / "session_30m" / "tipped",
            dataset_root / "session_45m" / "tipped",
        ],
        "blocked": [
            dataset_root / "session_20m" / "blocked",
            dataset_root / "session_30m" / "blocked",
            dataset_root / "session_45m" / "blocked",
        ],
    }

    if target_dir.exists():
        shutil.rmtree(target_dir)

    summary: dict[str, dict[str, int]] = {"train": {}, "val": {}}
    for split in ("train", "val"):
        for cls in CLASSES:
            (target_dir / split / cls).mkdir(parents=True, exist_ok=True)

    for cls in CLASSES:
        files: list[Path] = []
        for src in sources[cls]:
            if src.exists():
                files.extend(sorted(p for p in src.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}))
        rng.shuffle(files)
        if cls == "upright" and len(files) > max_upright:
            files = files[:max_upright]

        if not files:
            summary["train"][cls] = 0
            summary["val"][cls] = 0
            continue

        if len(files) == 1:
            train_files, val_files = files, files
        else:
            n_val = max(1, int(round(len(files) * val_ratio)))
            val_files = files[:n_val]
            train_files = files[n_val:]

        for i, p in enumerate(train_files):
            shutil.copy2(p, target_dir / "train" / cls / f"{p.parent.parent.name}_{i:04d}_{p.name}")
        for i, p in enumerate(val_files):
            shutil.copy2(p, target_dir / "val" / cls / f"{p.parent.parent.name}_{i:04d}_{p.name}")

        summary["train"][cls] = len(train_files)
        summary["val"][cls] = len(val_files)

    print(f"[DATASET] {summary}", flush=True)
    return summary


def evaluate_cls(model_path: Path, val_dir: Path) -> dict[str, object]:
    from ultralytics import YOLO

    model = YOLO(str(model_path))
    names = {int(k): str(v).lower() for k, v in model.names.items()}
    total = 0
    correct = 0
    per_class: dict[str, dict[str, int]] = {c: {"correct": 0, "total": 0} for c in CLASSES}
    confusions: dict[str, int] = {}

    for cls in CLASSES:
        cls_dir = val_dir / cls
        if not cls_dir.exists():
            continue
        for p in sorted(cls_dir.glob("*.jpg")):
            res = model.predict(source=str(p), imgsz=224, verbose=False)[0]
            if res.probs is None:
                continue
            pred = names.get(int(res.probs.top1), "unknown")
            total += 1
            per_class[cls]["total"] += 1
            if pred == cls:
                correct += 1
                per_class[cls]["correct"] += 1
            else:
                k = f"{cls}->{pred}"
                confusions[k] = confusions.get(k, 0) + 1

    acc = round((correct / total) * 100.0, 2) if total else 0.0
    per_class_acc = {
        c: (round((v["correct"] / v["total"]) * 100.0, 2) if v["total"] else None)
        for c, v in per_class.items()
    }
    return {
        "model": str(model_path),
        "val_total": total,
        "val_correct": correct,
        "top1_accuracy_pct": acc,
        "per_class_counts": per_class,
        "per_class_accuracy_pct": per_class_acc,
        "confusions": confusions,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture 20m drum footage and fine-tune YOLO11n-cls.")
    parser.add_argument("--config", type=Path, default=Path("config/drum_tilt.yaml"))
    parser.add_argument("--base-model", type=Path, default=Path("models/drum_tilt/yolo11n_cls_v2/best.pt"))
    parser.add_argument("--dataset-root", type=Path, default=Path("drum_dataset"))
    parser.add_argument("--output-dir", type=Path, default=Path("models/drum_tilt/yolo11n_cls_v3"))
    parser.add_argument("--duration", type=float, default=1200.0)
    parser.add_argument("--interval", type=float, default=4.0)
    parser.add_argument("--high-conf", type=float, default=0.85)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument("--max-upright", type=int, default=600)
    parser.add_argument("--skip-capture", action="store_true")
    args = parser.parse_args()

    session_dir = args.dataset_root / "session_20m"
    if not args.skip_capture:
        rtsp_url = load_env_value("DRUM_CAM_RTSP_URI")
        if not rtsp_url:
            raise ValueError("DRUM_CAM_RTSP_URI not found in .env")
        rois = _load_drum_rois(args.config)
        capture_20m_crops(
            rtsp_url=rtsp_url,
            rois=rois,
            model_path=args.base_model,
            out_dir=session_dir,
            duration_s=args.duration,
            interval_s=args.interval,
            high_conf=args.high_conf,
        )

    cls_dir = args.dataset_root / "cls_20m_merged"
    split_summary = build_cls_dataset(
        dataset_root=args.dataset_root,
        target_dir=cls_dir,
        max_upright=args.max_upright,
    )

    from ultralytics import YOLO

    baseline_eval = evaluate_cls(args.base_model, cls_dir / "val")
    print(f"[BASELINE_EVAL] {json.dumps(baseline_eval)}", flush=True)

    device = 0 if torch.cuda.is_available() else "cpu"
    run_name = f"cls_v3_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    print(f"[TRAIN] starting: base={args.base_model} device={device} epochs={args.epochs} batch={args.batch}", flush=True)

    model = YOLO(str(args.base_model))
    results = model.train(
        data=str(cls_dir.resolve()),
        epochs=args.epochs,
        imgsz=224,
        batch=args.batch,
        device=device,
        project=str(args.output_dir.resolve()),
        name=run_name,
        exist_ok=True,
        verbose=True,
    )

    save_dir = Path(getattr(results, "save_dir", args.output_dir / run_name))
    best_pt = save_dir / "weights" / "best.pt"
    args.output_dir.mkdir(parents=True, exist_ok=True)
    final_pt = args.output_dir / "best.pt"
    if best_pt.exists():
        shutil.copy2(best_pt, final_pt)
        print(f"[TRAIN] saved best weights to {final_pt}", flush=True)
    else:
        raise RuntimeError(f"Expected trained model not found at {best_pt}")

    new_eval = evaluate_cls(final_pt, cls_dir / "val")
    report = {
        "dataset_summary": split_summary,
        "baseline_eval": baseline_eval,
        "trained_eval": new_eval,
        "trained_at": datetime.now().isoformat(),
    }
    (args.output_dir / "evaluation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"[TRAINED_EVAL] {json.dumps(new_eval)}", flush=True)


if __name__ == "__main__":
    main()
