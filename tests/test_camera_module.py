"""Tests for the live OpenCV camera ingestion module and MJPEG/snapshot API endpoints."""

from __future__ import annotations

import time
from pathlib import Path

import cv2
import numpy as np
from fastapi.testclient import TestClient

from wh_inv.api import create_app
from wh_inv.contracts import WarehouseConfig
from wh_inv.db import InventoryStore
from wh_inv.ingestion import parse_video_source
from wh_inv.pipeline import WarehousePipeline

CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "warehouse.example.yaml"


def test_parse_video_source() -> None:
    assert parse_video_source("0") == 0
    assert parse_video_source(" 1 ") == 1
    assert parse_video_source(2) == 2
    assert parse_video_source("rtsp://192.168.1.10/stream") == "rtsp://192.168.1.10/stream"
    assert parse_video_source("video.mp4") == "video.mp4"


def test_camera_module_video_file_capture_and_api(tmp_path: Path) -> None:
    # Create a tiny synthetic video file
    video_path = tmp_path / "sample.avi"
    writer = cv2.VideoWriter(
        str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (320, 240)
    )
    for i in range(6):
        frame = np.full((240, 320, 3), (i * 30, 80, 120), dtype=np.uint8)
        cv2.rectangle(frame, (50 + i * 10, 60), (140 + i * 10, 160), (0, 255, 0), 2)
        writer.write(frame)
    writer.release()

    cfg = WarehouseConfig.from_yaml(CFG_PATH)
    pipe = WarehousePipeline(cfg, InventoryStore(":memory:"))
    app = create_app(pipe)
    client = TestClient(app)

    # Idle snapshot returns valid JPEG placeholder
    snap_idle = client.get("/api/v1/cameras/cam_01/snapshot")
    assert snap_idle.status_code == 200
    assert snap_idle.headers["content-type"] == "image/jpeg"
    assert snap_idle.content[:2] == b"\xff\xd8"

    # Start capturing from synthetic video file
    r_start = client.post("/api/v1/cameras/cam_01/start", json={"source": str(video_path)})
    assert r_start.status_code == 200

    # Wait briefly for at least 1 frame to be captured
    deadline = time.time() + 3.0
    captured = 0
    while time.time() < deadline:
        cams = client.get("/api/v1/cameras").json()["items"]
        cam1 = next(c for c in cams if c["camera_id"] == "cam_01")
        captured = cam1["frames_captured"]
        if captured >= 1:
            break
        time.sleep(0.05)

    assert captured >= 1

    # Snapshot returns valid live JPEG frame
    snap_live = client.get("/api/v1/cameras/cam_01/snapshot")
    assert snap_live.status_code == 200
    assert snap_live.content[:2] == b"\xff\xd8"

    # Stop camera cleanly
    r_stop = client.post("/api/v1/cameras/cam_01/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["stopped"] is True
