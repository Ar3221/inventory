"""Official Ultralytics YOLO26-seg fine-tuning CLI for DRUM_01 / DRUM_02 / DRUM_03.

Saves versioned model artifacts to:
    models/drum_tilt/yolo26n_seg/
        best.pt
        metadata.json
        evaluation.json

Includes:
- Dataset annotation presence verification (refuses to train on unannotated images).
- Automatic CUDA GPU detection and OOM-safe batch size halving retry.
- Validation evaluation and test-set metrics export.
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
EXPECTED_CLASSES = {0: "DRUM_01", 1: "DRUM_02", 2: "DRUM_03"}


def _count_label_files(dataset_dir: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for split in ("train", "val", "test"):
        lbl_dir = dataset_dir / "labels" / split
        if not lbl_dir.exists():
            counts[split] = 0
            continue
        non_empty = [p for p in lbl_dir.glob("*.txt") if p.read_text(encoding="utf-8").strip()]
        counts[split] = len(non_empty)
    return counts


def train_drum_seg_model(
    data_yaml: str | Path = "drum_dataset/dataset.yaml",
    *,
    base_model: str = "yolo26n-seg.pt",
    epochs: int = 100,
    imgsz: int = 960,
    patience: int = 20,
    batch: int | None = None,
    device: str | None = None,
    workers: int = 4,
    project: str = "runs/drum_tilt",
    name: str = "yolo26n_seg_drums",
    output_dir: str | Path = "models/drum_tilt/yolo26n_seg",
    dataset_version: str = "ds-v1",
    model_version: str | None = None,
) -> Path:
    import torch
    from ultralytics import YOLO  # type: ignore[import-not-found]

    data_path = Path(data_yaml)
    if not data_path.exists():
        raise FileNotFoundError(f"Dataset YAML not found: {data_path}")

    dataset_dir = data_path.parent
    label_counts = _count_label_files(dataset_dir)
    if label_counts["train"] == 0 or label_counts["val"] == 0:
        raise RuntimeError(
            f"Dataset is not annotated yet (non-empty labels: {label_counts}). "
            "Annotate DRUM_01/DRUM_02/DRUM_03 segmentation polygons in CVAT/Roboflow "
            "and export YOLO-seg .txt files to labels/train, labels/val, labels/test before training."
        )

    has_cuda = torch.cuda.is_available()
    chosen_device = device if device is not None else ("0" if has_cuda else "cpu")
    cur_batch = batch if batch is not None else (8 if has_cuda else 4)

    model = YOLO(base_model)
    results = None

    # OOM-safe retry loop: halve batch size on CUDA out-of-memory
    while True:
        try:
            results = model.train(
                data=str(data_path),
                epochs=epochs,
                imgsz=imgsz,
                patience=patience,
                batch=cur_batch,
                device=chosen_device,
                workers=workers,
                project=project,
                name=name,
                pretrained=True,
                plots=True,
                save=True,
                verbose=True,
            )
            break
        except RuntimeError as exc:
            if "out of memory" in str(exc).lower() and cur_batch > 1:
                cur_batch = max(1, cur_batch // 2)
                print(f"[OOM] Retrying training with reduced batch={cur_batch}...")
                if has_cuda:
                    torch.cuda.empty_cache()
                continue
            raise

    save_dir = Path(getattr(results, "save_dir", Path(project) / name))
    best_pt = save_dir / "weights" / "best.pt"
    if not best_pt.exists():
        raise RuntimeError(f"Expected trained checkpoint at {best_pt}, but file is missing.")

    best_model = YOLO(str(best_pt))
    eval_split = "test" if label_counts["test"] > 0 else "val"
    metrics = best_model.val(data=str(data_path), split=eval_split, imgsz=imgsz, device=chosen_device)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target_pt = out_dir / "best.pt"
    if target_pt.exists():
        backup = out_dir / f"best_backup_{datetime.now(tz=IST).strftime('%Y%m%d_%H%M%S')}.pt"
        shutil.copy2(target_pt, backup)
    shutil.copy2(best_pt, target_pt)

    ver = model_version or f"yolo26n-seg-{datetime.now(tz=IST).strftime('%Y%m%d_%H%M%S')}"
    metadata = {
        "model_version": ver,
        "base_model": base_model,
        "dataset_version": dataset_version,
        "classes": EXPECTED_CLASSES,
        "label_counts": label_counts,
        "training_params": {
            "epochs": epochs,
            "imgsz": imgsz,
            "patience": patience,
            "batch": cur_batch,
            "device": chosen_device,
            "workers": workers,
        },
        "trained_at": datetime.now(tz=IST).isoformat(),
    }
    (out_dir / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    box = getattr(metrics, "box", None)
    seg = getattr(metrics, "seg", None)
    evaluation = {
        "split": eval_split,
        "box_precision": float(box.mp) if box is not None else None,
        "box_recall": float(box.mr) if box is not None else None,
        "box_map50": float(box.map50) if box is not None else None,
        "box_map50_95": float(box.map) if box is not None else None,
        "seg_map50": float(seg.map50) if seg is not None else None,
        "seg_map50_95": float(seg.map) if seg is not None else None,
        "evaluated_at": datetime.now(tz=IST).isoformat(),
    }
    (out_dir / "evaluation.json").write_text(json.dumps(evaluation, indent=2), encoding="utf-8")
    print(f"Saved validated checkpoint to: {target_pt}")
    print(f"Update .env: DRUM_YOLO_WEIGHTS={target_pt.as_posix()}")
    return target_pt


def main() -> None:
    parser = argparse.ArgumentParser(description="Fine-tune YOLO26-seg on DRUM_01/02/03.")
    parser.add_argument("--data", default="drum_dataset/dataset.yaml")
    parser.add_argument("--base-model", default="yolo26n-seg.pt")
    parser.add_argument("--epochs", type=int, default=100)
    parser.add_argument("--imgsz", type=int, default=960)
    parser.add_argument("--patience", type=int, default=20)
    parser.add_argument("--batch", type=int, default=None)
    parser.add_argument("--device", default=None)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output-dir", default="models/drum_tilt/yolo26n_seg")
    parser.add_argument("--dataset-version", default="ds-v1")
    args = parser.parse_args()
    train_drum_seg_model(
        args.data,
        base_model=args.base_model,
        epochs=args.epochs,
        imgsz=args.imgsz,
        patience=args.patience,
        batch=args.batch,
        device=args.device,
        workers=args.workers,
        output_dir=args.output_dir,
        dataset_version=args.dataset_version,
    )


if __name__ == "__main__":
    main()
