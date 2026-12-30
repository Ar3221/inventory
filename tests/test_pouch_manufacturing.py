"""Tests for Pouch Manufacturing counter (CONE 2 & CONE 3), API, and Excel export."""

from __future__ import annotations

import io
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from wh_inv.skills.pouch_manufacturing import ChutePouchCounter, PouchSystemConfig
from wh_inv.skills.pouch_manufacturing.api import create_pouch_router

IST = ZoneInfo("Asia/Kolkata")
CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "pouch_manufacturing.yaml"


def test_pouch_chute_line_crossing_counts_once_per_pouch() -> None:
    cfg = PouchSystemConfig.from_yaml(CFG_PATH)
    cam = cfg.camera_map()["CONE_2"]
    counter = ChutePouchCounter(cam)
    t = datetime(2026, 12, 30, 15, 0, 0, tzinfo=IST)

    # Empty dark belt frame -> 0 events
    empty = np.full((720, 1280, 3), (90, 80, 40), dtype=np.uint8)
    evs, _ = counter.process_frame(empty, t)
    assert len(evs) == 0

    # White pouch appears crossing line_y (0.56 * 720 = 403) inside ROI (x: 345..473, y: 316..446)
    with_pouch = empty.copy()
    cv2.rectangle(with_pouch, (390, 385), (425, 420), (245, 245, 245), -1)
    evs1, boxes = counter.process_frame(with_pouch, t + timedelta(seconds=1.0))
    assert len(boxes) == 1
    assert len(evs1) == 1

    # Same pouch still sitting on line -> 0 duplicate events
    evs2, _ = counter.process_frame(with_pouch, t + timedelta(seconds=1.2))
    assert len(evs2) == 0

    # Pouch exits line -> clear
    evs3, _ = counter.process_frame(empty, t + timedelta(seconds=1.6))
    assert len(evs3) == 0

    # Next pouch crosses after cooldown -> 2nd count
    evs4, _ = counter.process_frame(with_pouch, t + timedelta(seconds=2.5))
    assert len(evs4) == 1


def test_pouch_dashboard_and_excel_export(tmp_path: Path) -> None:
    router, svc = create_pouch_router(CFG_PATH, tmp_path / "pouches.db")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    assert client.get("/pouches").status_code == 200
    assert client.get("/api/v1/pouches/status").status_code == 200
    assert client.get("/api/v1/pouches/analytics").status_code == 200
    assert client.get("/api/v1/pouches/camera/CONE_2/snapshot").headers["content-type"] == "image/jpeg"

    r_xlsx = client.get("/api/v1/pouches/export.xlsx?date=2026-12-30")
    assert r_xlsx.status_code == 200
    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert wb.sheetnames == ["Daily Pouch Summary", "Pouch Count Log"]
    svc.store.close()
