"""Capture 10 minutes of live Main Gate footage, auto-label, and fine-tune the gate YOLO.

Stages:
  1. capture  - dual RTSP capture (cam 49 + cam 51) with decoder-corruption and blur filtering
  2. autolabel- COCO yolo26n.pt labels cars (2) / trucks (7) -> custom classes 0=car, 1=truck
  3. dataset  - merge old vehicle_dataset + new live frames into vehicle_dataset_live (85/15 split)
  4. train    - fine-tune from current gate best.pt (results under models/vehicle_gate/live_run_*)
  5. evaluate - compare old vs new weights on the same validation split; promote only if better

Usage: python collect_and_train_gate_live.py --duration 600 --interval 1.5 --epochs 8
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from extract_gate_frames import IMAGE_EXTENSIONS, is_blurry, load_env_value  # noqa: E402
from wh_inv.skills.main_gate.service import is_corrupt_frame  # noqa: E402

CLASS_NAMES = ["car", "truck"]
COCO_TO_CUSTOM = {2: 0, 7: 1}


# --------------------------------------------------------------------------- capture
def capture_worker(
    camera_id: str,
    url: str,
    frames_dir: Path,
    duration_s: float,
    interval_s: float,
    blur_threshold: float,
    stats: dict[str, int],
) -> None:
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|max_delay;500000")
    deadline = time.monotonic() + duration_s
    cap: Any = None
    next_save = time.monotonic() + 1.0
    seq = 0
    while time.monotonic() < deadline:
        if cap is None or not cap.isOpened():
            if cap is not None:
                cap.release()
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
            if not cap.isOpened():
                stats["reconnects"] += 1
                time.sleep(2.0)
                continue
            for _ in range(5):
                cap.read()
        ok, frame = cap.read()
        if not ok or frame is None:
            stats["reconnects"] += 1
            cap.release()
            cap = None
            time.sleep(0.5)
            continue
        stats["read"] += 1
        if is_corrupt_frame(frame):
            stats["corrupt"] += 1
            continue
        now = time.monotonic()
        if now < next_save:
            continue
        next_save = now + interval_s
        if is_blurry(frame, blur_threshold):
            stats["blurry"] += 1
            continue
        seq += 1
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"live_{camera_id}_{stamp}_{seq:05d}.jpg"
        if cv2.imwrite(str(frames_dir / name), frame, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            stats["saved"] += 1
        else:
            stats["write_fail"] += 1
    if cap is not None:
        cap.release()
    print(f"[CAPTURE] {camera_id} done: {stats}", flush=True)


def run_capture(args: argparse.Namespace, frames_dir: Path) -> None:
    uri_49 = load_env_value("GATE_49_RTSP_URI")
    uri_51 = load_env_value("GATE_51_RTSP_URI")
    if not uri_49 or not uri_51:
        raise ValueError("GATE_49_RTSP_URI and GATE_51_RTSP_URI must be set in .env")
    stats = {
        "cam_49": {"read": 0, "corrupt": 0, "blurry": 0, "saved": 0, "reconnects": 0, "write_fail": 0},
        "cam_51": {"read": 0, "corrupt": 0, "blurry": 0, "saved": 0, "reconnects": 0, "write_fail": 0},
    }
    print(f"[CAPTURE] starting {args.duration / 60:.1f} min, interval={args.interval}s -> {frames_dir}", flush=True)
    threads = [
        threading.Thread(
            target=capture_worker,
            args=("cam_49", uri_49, frames_dir, args.duration, args.interval, args.blur_threshold, stats["cam_49"]),
            daemon=True,
        ),
        threading.Thread(
            target=capture_worker,
            args=("cam_51", uri_51, frames_dir, args.duration, args.interval, args.blur_threshold, stats["cam_51"]),
            daemon=True,
        ),
    ]
    for t in threads:
        t.start()
    t0 = time.monotonic()
    while any(t.is_alive() for t in threads):
        time.sleep(30.0)
        rem = max(0.0, args.duration - (time.monotonic() - t0)) / 60.0
        print(f"[CAPTURE] {(time.monotonic() - t0) / 60:.1f}m elapsed, {rem:.1f}m left | {stats}", flush=True)
    for t in threads:
        t.join()
    (frames_dir.parent / "capture_stats.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- autolabel
def autolabel(args: argparse.Namespace, frames_dir: Path, labels_dir: Path) -> dict[str, Any]:
    from ultralytics import YOLO

    labels_dir.mkdir(parents=True, exist_ok=True)
    model = YOLO(str(args.autolabel_model))
    images = sorted(p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS)
    per_cam: dict[str, dict[str, int]] = {}
    for img in images:
        cam = "cam_49" if "cam_49" in img.name else "cam_51"
        st = per_cam.setdefault(cam, {"frames": 0, "positive": 0, "cars": 0, "trucks": 0, "empty": 0})
        st["frames"] += 1
        r = model.predict(source=str(img), classes=[2, 7], conf=args.autolabel_conf, imgsz=args.autolabel_imgsz, verbose=False)[0]
        lines: list[str] = []
        if r.boxes is not None:
            for cls_t, xywhn_t in zip(r.boxes.cls, r.boxes.xywhn):
                coco_id = int(cls_t.item())
                if coco_id not in COCO_TO_CUSTOM:
                    continue
                cid = COCO_TO_CUSTOM[coco_id]
                cx, cy, w, h = (float(v) for v in xywhn_t.tolist())
                lines.append(f"{cid} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}")
                st["cars" if cid == 0 else "trucks"] += 1
        (labels_dir / f"{img.stem}.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        if lines:
            st["positive"] += 1
        else:
            st["empty"] += 1
    print(f"[AUTOLABEL] {json.dumps(per_cam)}", flush=True)
    return per_cam


# --------------------------------------------------------------------------- dataset
def _old_pairs(root: Path) -> list[tuple[Path, Path]]:
    pairs: list[tuple[Path, Path]] = []
    for split in ("train", "val"):
        img_dir = root / "images" / split
        lbl_dir = root / "labels" / split
        if not img_dir.exists():
            continue
        for img in sorted(img_dir.iterdir()):
            if img.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            lbl = lbl_dir / f"{img.stem}.txt"
            if lbl.exists():
                pairs.append((img, lbl))
    return pairs


def _evenly_spaced(items: list[Any], limit: int) -> list[Any]:
    if len(items) <= limit:
        return list(items)
    idx = np.linspace(0, len(items) - 1, limit).round().astype(int)
    return [items[i] for i in sorted(set(idx.tolist()))]


def build_dataset(
    args: argparse.Namespace,
    frames_dir: Path,
    labels_dir: Path,
    dataset_dir: Path,
    autolabel_stats: dict[str, Any],
) -> dict[str, Any]:
    old_pairs = _old_pairs(ROOT / "vehicle_dataset")
    new_pairs: list[tuple[Path, Path]] = []
    for img in sorted(p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS):
        lbl = labels_dir / f"{img.stem}.txt"
        if lbl.exists():
            new_pairs.append((img, lbl))

    def positive(pair: tuple[Path, Path]) -> bool:
        return bool(pair[1].read_text(encoding="utf-8").strip())

    old_pos = [p for p in old_pairs if positive(p)]
    old_neg = [p for p in old_pairs if not positive(p)]
    new_pos_by_cam: dict[str, list[tuple[Path, Path]]] = {"cam_49": [], "cam_51": []}
    new_neg_by_cam: dict[str, list[tuple[Path, Path]]] = {"cam_49": [], "cam_51": []}
    for p in new_pairs:
        cam = "cam_49" if "cam_49" in p[0].name else "cam_51"
        (new_pos_by_cam if positive(p) else new_neg_by_cam)[cam].append(p)

    selected: list[tuple[Path, Path]] = list(old_pairs)
    new_selected_pos = 0
    new_selected_neg = 0
    for cam in ("cam_49", "cam_51"):
        pos = _evenly_spaced(new_pos_by_cam[cam], args.max_new_pos_per_cam)
        neg = _evenly_spaced(new_neg_by_cam[cam], args.max_new_neg_per_cam)
        selected.extend(pos)
        selected.extend(neg)
        new_selected_pos += len(pos)
        new_selected_neg += len(neg)

    rng = random.Random(args.seed)
    rng.shuffle(selected)
    val_count = max(1, int(round(len(selected) * args.val_ratio)))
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

    stats = {
        "old_pairs": len(old_pairs),
        "old_positives": len(old_pos),
        "old_negatives": len(old_neg),
        "new_frames_labelled": len(new_pairs),
        "new_available_pos": {c: len(new_pos_by_cam[c]) for c in new_pos_by_cam},
        "new_available_neg": {c: len(new_neg_by_cam[c]) for c in new_neg_by_cam},
        "new_selected_positives": new_selected_pos,
        "new_selected_negatives": new_selected_neg,
        "total_selected": len(selected),
        "train": len(train_items),
        "val": len(val_items),
        "autolabel": autolabel_stats,
    }
    print(f"[DATASET] {json.dumps(stats)}", flush=True)
    return stats


# --------------------------------------------------------------------------- train/eval
def evaluate(weights: str, data_yaml: Path, imgsz: int) -> dict[str, float]:
    from ultralytics import YOLO

    model = YOLO(str(weights))
    m = model.val(data=str(data_yaml), split="val", imgsz=imgsz, batch=8, verbose=False, plots=False)
    return {
        "precision": round(float(m.box.mp), 4),
        "recall": round(float(m.box.mr), 4),
        "mAP50": round(float(m.box.map50), 4),
        "mAP50_95": round(float(m.box.map), 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=600.0, help="live capture seconds")
    ap.add_argument("--interval", type=float, default=1.5, help="seconds between saved frames")
    ap.add_argument("--blur-threshold", type=float, default=40.0)
    ap.add_argument("--autolabel-model", default="yolo26n.pt")
    ap.add_argument("--autolabel-conf", type=float, default=0.30)
    ap.add_argument("--autolabel-imgsz", type=int, default=640)
    ap.add_argument("--max-new-pos-per-cam", type=int, default=100)
    ap.add_argument("--max-new-neg-per-cam", type=int, default=15)
    ap.add_argument("--val-ratio", type=float, default=0.15)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--base-weights", default="models/vehicle_gate/best.pt")
    ap.add_argument("--epochs", type=int, default=8)
    ap.add_argument("--imgsz", type=int, default=416)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--out-root", default="data/main_gate_live_train")
    ap.add_argument("--dataset-dir", default="vehicle_dataset_live")
    ap.add_argument("--models-dir", default="models/vehicle_gate")
    ap.add_argument("--skip-capture", action="store_true")
    ap.add_argument("--skip-train", action="store_true")
    ap.add_argument("--reuse-run-dir", default=None, help="existing run dir under out-root to reuse instead of a new capture")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    run_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.reuse_run_dir:
        run_dir = ROOT / args.out_root / args.reuse_run_dir
    else:
        run_dir = ROOT / args.out_root / f"train_{run_stamp}"
    frames_dir = run_dir / "frames"
    labels_dir = run_dir / "labels"
    frames_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"run_dir": str(run_dir), "started": run_stamp}

    if not args.skip_capture:
        run_capture(args, frames_dir)
    else:
        print("[CAPTURE] skipped (using existing frames)", flush=True)

    summary["autolabel"] = autolabel(args, frames_dir, labels_dir)
    dataset_dir = ROOT / args.dataset_dir
    summary["dataset"] = build_dataset(args, frames_dir, labels_dir, dataset_dir, summary["autolabel"])
    summary_path = run_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    if args.skip_train:
        print("[TRAIN] skipped", flush=True)
        return

    import torch
    from ultralytics import YOLO

    device = 0 if torch.cuda.is_available() else "cpu"
    base_weights = ROOT / args.base_weights
    new_run_name = f"live_run_{run_stamp}"
    print(
        f"[TRAIN] fine-tune base={base_weights.name} device={device} epochs={args.epochs} imgsz={args.imgsz} batch={args.batch}",
        flush=True,
    )
    model = YOLO(str(base_weights))
    model.train(
        data=str(dataset_dir / "dataset.yaml"),
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        device=device,
        project=str((ROOT / args.models_dir).resolve()),
        name=new_run_name,
        exist_ok=True,
        verbose=True,
    )
    new_best = ROOT / args.models_dir / new_run_name / "weights" / "best.pt"
    if not new_best.exists():
        summary["status"] = "failed: best.pt not produced"
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print("[TRAIN] no best.pt produced", flush=True)
        return

    data_yaml = dataset_dir / "dataset.yaml"
    print("[EVAL] validating previous weights on new validation split...", flush=True)
    old_metrics = evaluate(str(base_weights), data_yaml, args.imgsz)
    print(f"[EVAL] old={old_metrics}", flush=True)
    print("[EVAL] validating new weights on same validation split...", flush=True)
    new_metrics = evaluate(str(new_best), data_yaml, args.imgsz)
    print(f"[EVAL] new={new_metrics}", flush=True)
    summary["eval"] = {"old": old_metrics, "new": new_metrics, "val_split": str(data_yaml)}
    summary["new_weights"] = str(new_best)

    improved = new_metrics["mAP50"] > old_metrics["mAP50"] or (
        new_metrics["mAP50"] == old_metrics["mAP50"] and new_metrics["mAP50_95"] > old_metrics["mAP50_95"]
    )
    if improved:
        target = ROOT / args.models_dir / "best.pt"
        backup = ROOT / args.models_dir / "best_prev.pt"
        if target.exists():
            shutil.copy2(target, backup)
        shutil.copy2(new_best, target)
        summary["promoted"] = True
        print(f"[PROMOTE] new weights improved -> copied to {target} (previous kept at {backup})", flush=True)
    else:
        summary["promoted"] = False
        print("[PROMOTE] new weights did not beat previous val mAP; keeping old best.pt", flush=True)

    summary["status"] = "complete"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("=== LIVE TRAIN COMPLETE ===", flush=True)
    print(json.dumps({k: summary.get(k) for k in ("dataset", "eval", "promoted", "new_weights")}, indent=2), flush=True)


if __name__ == "__main__":
    main()
