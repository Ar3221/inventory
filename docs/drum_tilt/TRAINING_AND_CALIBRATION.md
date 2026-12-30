# Drum Tilt Detection — Calibration, Training & Evaluation Guide

## 1. Verify Camera Channel (`dhoop plant`)

> **Important:** The uploaded PRAMA NVR playback screenshot shows **`No.: 29`** (`dhoop plant`) at the top-left of the video frame, while the prompt referenced `camera 28`. Confirm in PRAMA **Camera Management** whether `dhoop plant` is Channel **29** or **28**, then set `DRUM_CAM_RTSP_URI` in `.env`:

```env
# Use sub-stream (2902) for CPU laptop; main stream (2901) for dataset extraction / GPU server
DRUM_CAM_RTSP_URI=rtsp://admin:<URL_ENCODED_PASS>@192.168.0.193:554/Streaming/Channels/2901
DRUM_YOLO_WEIGHTS=models/drum_tilt_yolo26n_seg.pt
```

## 2. Official Ultralytics Environment Check (Verified)

Already verified in this environment:
- `ultralytics 8.4.265` (officially includes `yolo26.yaml`, `yolo26-seg.yaml`, `yolo26-pose.yaml`)
- `torch 2.9.1+cpu` (`cuda: False` on this i7 laptop — train on an NVIDIA GPU machine or export to OpenVINO for CPU inference)
- `opencv-python 4.11.0`

## 3. Dataset Preparation (Video-Sequence-Level Split)

1. Export **original CCTV recordings** (not browser screenshots!) from PRAMA Playback covering:
   - Upright rest state for `DRUM_01`, `DRUM_02`, `DRUM_03`
   - Full tilt cycles (start → mid-rotation → full tilt → return)
   - Worker occlusion, varying lighting (day/night), simultaneous tilts
2. Extract frames (e.g., 1–2 FPS) into separate folders **per video sequence**.
3. Annotate instance segmentation polygons for the 3 classes:
   - `0: DRUM_01` (upper metal trough)
   - `1: DRUM_02` (middle metal trough)
   - `2: DRUM_03` (lower metal trough)
4. **Critical:** Split **by video sequence** (e.g., Mon–Thu sequences → `train`, Fri → `val`, Sat → `test`). Never randomly split adjacent frames across train/val.

## 4. Training Custom YOLO26 Segmentation Model

```bash
yolo segment train \
  model=yolo26n-seg.pt \
  data=data/drum_dataset/data.yaml \
  epochs=100 \
  imgsz=640 \
  batch=16 \
  device=0   # use device=cpu only for quick smoke test
```

Copy the validated best weights to `models/drum_tilt_yolo26n_seg.pt`, update `model_version` in `config/drum_tilt.yaml`, and set `DRUM_YOLO_WEIGHTS` in `.env`.

## 5. Per-Drum Pivot Calibration

Use the REST API (or edit `config/drum_tilt.yaml`) to calibrate each drum independently from real upright and tilted footage:

- `GET  /api/v1/drums/calibration`
- `PUT  /api/v1/drums/DRUM_01/calibration`
  ```json
  {
    "roi_norm": [0.22, 0.16, 0.40, 0.38],
    "pivot_norm": [0.32, 0.31],
    "upright_reference_angle_deg": -82.0,
    "tilt_threshold_deg": 28.0,
    "reset_threshold_deg": 12.0,
    "calibration_version": "cal-v1-live"
  }
  ```

Every calibration change is logged to `audit_logs` and versioned on subsequent `drum_tilt_events`.

## 6. Evaluation Metrics Before Production Sign-Off

Evaluate on the held-out **test video sequence** against manually labeled tilt timestamps:
- **Event Precision** = `TP / (TP + FP)`
- **Event Recall** = `TP / (TP + FN)`
- **Duplicate Event Rate** = duplicate confirmed events / total true events (target: `0.0%`)
- **Orientation MAE** (degrees) against labeled upright/mid/tilted frames
- **Latency** (detection, orientation, event confirmation, WebSocket sync)
