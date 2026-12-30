from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from wh_inv.api import create_default_app
from wh_inv.skills.main_gate import create_main_gate_router
from wh_inv.skills.main_gate.service import MainGateService, VirtualLine, is_corrupt_frame
from wh_inv.skills.main_gate.store import IST, MainGateStore


def test_main_gate_cross_camera_verification_and_excel_export(tmp_path: Path) -> None:
    router, svc = create_main_gate_router(tmp_path / "gate.db", "models/vehicle_gate/best.pt")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    r_dash = client.get("/main-gate")
    assert r_dash.status_code == 200
    assert "Main Gate Vehicle Counter" in r_dash.text
    assert "Cross-Cam Verified" in r_dash.text
    assert "Export Day (.xlsx)" in r_dash.text
    assert "Export All Dates (.xlsx)" in r_dash.text

    # Snapshot placeholder
    r_snap = client.get("/api/v1/gate/cameras/cam_49/snapshot")
    assert r_snap.status_code == 200
    assert r_snap.headers["content-type"] == "image/jpeg"
    assert r_snap.content[:2] == b"\xff\xd8"

    # Same car seen by cam_49 at 10:15:00 and corroborated by cam_51 at 10:15:18 -> MUST count ONCE as VERIFIED_BOTH
    ev1 = svc.store.record_event(
        camera_id="cam_49",
        vehicle_class="car",
        direction="OUT",
        confidence=0.88,
        track_id=1,
        timestamp=datetime(2026, 12, 30, 10, 15, 0, tzinfo=IST),
    )
    assert ev1["verification_status"] == "SINGLE_CAM_49"

    ev2 = svc.store.record_event(
        camera_id="cam_51",
        vehicle_class="car",
        direction="OUT",
        confidence=0.90,
        track_id=7,
        timestamp=datetime(2026, 12, 30, 10, 15, 18, tzinfo=IST),
    )
    assert ev2["verification_status"] == "VERIFIED_BOTH"
    assert ev2["verified_event_id"] == ev1["verified_event_id"]

    # Separate truck seen only by cam_51 -> SINGLE_CAM_51
    ev3 = svc.store.record_event(
        camera_id="cam_51",
        vehicle_class="truck",
        direction="IN",
        confidence=0.84,
        track_id=2,
        timestamp=datetime(2026, 12, 30, 11, 30, 0, tzinfo=IST),
    )
    assert ev3["verification_status"] == "SINGLE_CAM_51"

    st = client.get("/api/v1/gate/status?date=2026-12-30").json()
    ds = st["daily_summary"]
    assert ds["cars"] == 1  # NOT double-counted!
    assert ds["trucks"] == 1
    assert ds["total"] == 2
    assert ds["out_count"] == 1
    assert ds["in_count"] == 1
    assert ds["verified_both_count"] == 1
    assert ds["single_cam_count"] == 1

    an = client.get("/api/v1/gate/analytics?date=2026-12-30").json()
    assert an["daily"]["total"] == 2
    assert an["hourly_distribution"][10]["cars"] == 1
    assert an["hourly_distribution"][11]["trucks"] == 1

    # CSV export contains unified verified events
    r_csv = client.get("/api/v1/gate/export.csv?date=2026-12-30")
    assert r_csv.status_code == 200
    assert "verification_status" in r_csv.text
    assert "VERIFIED_BOTH" in r_csv.text

    # Excel export (unified report, no separate cam 49 vs cam 51 totals)
    r_xlsx = client.get("/api/v1/gate/export.xlsx?date=2026-12-30")
    assert r_xlsx.status_code == 200
    assert "spreadsheetml.sheet" in r_xlsx.headers["content-type"]
    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert wb.sheetnames == ["Daily Summary", "Verified Vehicle Events"]
    ws_sum = wb["Daily Summary"]
    assert ws_sum["B2"].value == 1  # Cars
    assert ws_sum["C2"].value == 1  # Trucks
    assert ws_sum["D2"].value == 2  # Total
    assert ws_sum["G2"].value == 1  # Verified (Both Cams)
    assert ws_sum["H2"].value == 1  # Single Camera
    ws_ev = wb["Verified Vehicle Events"]
    assert ws_ev.max_row == 4  # header + 2 unified events + total row

    r_xlsx_all = client.get("/api/v1/gate/export.xlsx")
    assert r_xlsx_all.status_code == 200
    wb_all = load_workbook(io.BytesIO(r_xlsx_all.content))
    assert wb_all["Daily Summary"]["D2"].value == 2

    svc.store.close()


def _det(
    vclass: str,
    conf: float,
    cx: float,
    cy: float,
    w: float = 0.08,
    h: float = 0.10,
    frame_w: int = 1280,
    frame_h: int = 720,
) -> tuple[str, float, float, float, float, float]:
    """Normalised centre/size -> pixel detection tuple (cls, conf, x1, y1, x2, y2)."""
    x1 = (cx - w / 2.0) * frame_w
    x2 = (cx + w / 2.0) * frame_w
    y1 = (cy - h / 2.0) * frame_h
    y2 = (cy + h / 2.0) * frame_h
    return (vclass, conf, x1, y1, x2, y2)


def test_virtual_line_crossing_direction_bounds_and_deadband() -> None:
    # cam_49: vertical segment at x = 0.68, y in [0.24, 0.75]
    gate49 = VirtualLine(0.68, 0.24, 0.68, 0.75, "IN", 0.015)
    assert gate49.crossing(0.75, 0.31, 0.60, 0.31) == "IN"  # right -> left = entering yard
    assert gate49.crossing(0.60, 0.31, 0.75, 0.31) == "OUT"  # left -> right = exiting
    assert gate49.crossing(0.75, 0.15, 0.60, 0.15) is None  # parked cars row (above segment)
    assert gate49.crossing(0.75, 0.80, 0.60, 0.80) is None  # below segment

    # cam_51: horizontal segment at y = 0.44, x in [0.0, 0.30] (left-side road)
    road51 = VirtualLine(0.0, 0.44, 0.30, 0.44, "IN", 0.015)
    assert road51.crossing(0.12, 0.36, 0.14, 0.50) == "IN"  # down the road
    assert road51.crossing(0.14, 0.50, 0.12, 0.36) == "OUT"  # up the road
    assert road51.crossing(0.60, 0.36, 0.62, 0.50) is None  # outside segment x-range
    assert road51.crossing(0.12, 0.435, 0.12, 0.445) is None  # jitter inside deadband


def test_tracker_cam49_counts_exit_out_only_and_ignores_in_and_parked() -> None:
    store = MainGateStore(":memory:")
    svc = MainGateService(store, config_path="config/main_gate.yaml")
    cam = svc._cameras["cam_49"]

    def frame(ts: float, truck_cx: float | None) -> None:
        dets = [_det("car", 0.55, 0.77, 0.18, 0.11, 0.11)]  # parked white car (stationary)
        if truck_cx is not None:
            dets.append(_det("truck", 0.60, truck_cx, 0.31, 0.16, 0.16))
        svc._update_tracks_and_count(cam, dets, 1280, 720, ts)

    # Truck entering right -> left across x = 0.68 is IN -> must be ignored on Main Gate-2.
    for i, cx in enumerate([0.93, 0.86, 0.78, 0.72, 0.64, 0.56, 0.49, 0.42]):
        frame(100.0 + i * 0.35, cx)
    assert store.get_daily_summary()["total"] == 0

    # Truck exiting left -> right across x = 0.68 is OUT -> must count EXACTLY ONCE.
    for i, cx in enumerate([0.42, 0.49, 0.56, 0.64, 0.72, 0.78, 0.86, 0.93]):
        frame(110.0 + i * 0.35, cx)
    for i in range(4):
        frame(110.0 + 2.8 + i * 0.35, 0.93)

    summary = store.get_daily_summary()
    assert summary["total"] == 1
    assert summary["trucks"] == 1
    assert summary["cars"] == 0
    assert summary["in_count"] == 0
    assert summary["out_count"] == 1
    events = store.list_events()
    assert len(events) == 1
    assert events[0]["vehicle_class"] == "truck"
    assert events[0]["direction"] == "OUT"
    cam_ids = [r[0] for r in store._conn.execute("SELECT camera_id FROM vehicle_events").fetchall()]
    assert cam_ids == ["cam_49"]
    store.close()


def test_tracker_cam51_counts_in_only_and_ignores_out_and_parked() -> None:
    store = MainGateStore(":memory:")
    svc = MainGateService(store, config_path="config/main_gate.yaml")
    cam = svc._cameras["cam_51"]

    def frame(ts: float, moving: tuple[str, float, float] | None) -> None:
        dets = [
            _det("car", 0.60, 0.05, 0.30, 0.06, 0.19, 640, 360),  # parked at top-left edge
            _det("car", 0.80, 0.11, 0.41, 0.17, 0.31, 640, 360),  # waiting car just above line
        ]
        if moving is not None:
            vclass, cx, cy = moving
            dets.append(_det(vclass, 0.70, cx, cy, 0.10, 0.12, 640, 360))
        svc._update_tracks_and_count(cam, dets, 640, 360, ts)

    t = 200.0
    # Car comes DOWN the left road (cy increasing) -> IN (counted)
    for i, cy in enumerate([0.33, 0.37, 0.41, 0.43, 0.47, 0.52]):
        frame(t + i * 0.4, ("car", 0.13, cy))
    # Truck goes UP the road (cy decreasing) -> OUT (ignored on Main Road camera)
    t2 = t + 4.0
    for i, cy in enumerate([0.62, 0.55, 0.47, 0.43, 0.36, 0.30]):
        frame(t2 + i * 0.4, ("car", 0.15, cy) if i < 3 else ("truck", 0.15, cy))
        if i == 3:
            svc._update_tracks_and_count(cam, [], 640, 360, t2 + i * 0.4 + 0.1)

    summary = store.get_daily_summary()
    assert summary["total"] == 1, summary
    assert summary["in_count"] == 1
    assert summary["out_count"] == 0
    directions = sorted(e["direction"] for e in store.list_events())
    assert directions == ["IN"]
    store.close()


def test_corrupt_frame_detector_flags_decoder_concealment() -> None:
    import numpy as np

    rng = np.random.default_rng(0)
    clean = rng.integers(0, 256, size=(360, 640, 3), dtype=np.uint8)
    assert is_corrupt_frame(clean) is False

    flat_gray = np.full((360, 640, 3), 128, dtype=np.uint8)
    assert is_corrupt_frame(flat_gray) is True

    green = np.zeros((360, 640, 3), dtype=np.uint8)
    green[:, :, 1] = 140
    green[:, :, 0] = 30
    green[:, :, 2] = 30
    assert is_corrupt_frame(green) is True


def test_corrupt_frame_detector_flags_partial_pink_smear() -> None:
    import numpy as np

    rng = np.random.default_rng(1)
    clean = rng.integers(0, 256, size=(720, 1280, 3), dtype=np.uint8)
    assert is_corrupt_frame(clean) is False

    # NVR HEVC luma loss smears part of the frame pink while the top stays clean.
    partial = clean.copy()
    partial[360:, :, :] = (235, 185, 242)  # BGR pink concealment
    assert is_corrupt_frame(partial) is True

    # A clean frame with only a small pink object (e.g. clothing) still passes.
    small_obj = clean.copy()
    small_obj[300:340, 500:560, :] = (235, 185, 242)
    assert is_corrupt_frame(small_obj) is False


def test_main_console_has_main_gate_beside_drum_tilt() -> None:
    import os

    prev = dict(os.environ)
    try:
        app = create_default_app()
        client = TestClient(app)
        r = client.get("/")
        assert r.status_code == 200
        assert "/drums" in r.text
        assert "/main-gate" in r.text
        assert r.text.index("/drums") < r.text.index("/main-gate")
        assert client.get("/main-gate").status_code == 200
    finally:
        os.environ.clear()
        os.environ.update(prev)
