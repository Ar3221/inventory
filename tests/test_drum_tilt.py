"""All 12 acceptance tests from Section 14 of the Drum Tilt Detection Master Specification."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wh_inv.skills.drum_tilt import (
    DrumState,
    DrumSystemConfig,
    DrumTiltStore,
    PivotOrientationEstimator,
    angular_delta_deg,
    wrap_angle_deg,
)
from wh_inv.skills.drum_tilt.api import create_drum_tilt_router
from wh_inv.skills.drum_tilt.service import DrumTiltService

IST = ZoneInfo("Asia/Kolkata")
CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "drum_tilt.yaml"


def make_service(db_path: str | Path = ":memory:") -> DrumTiltService:
    cfg = DrumSystemConfig.from_yaml(CFG_PATH)
    store = DrumTiltStore(db_path)
    return DrumTiltService(cfg, store)


def drive_angle(
    svc: DrumTiltService,
    angles_by_drum: dict[str, float | None],
    t: datetime,
    conf: float = 0.97,
) -> list:
    ests = {}
    for dcfg in svc.config.drums:
        ang = angles_by_drum.get(dcfg.drum_id)
        if ang is None:
            ests[dcfg.drum_id] = None
        else:
            est = PivotOrientationEstimator(dcfg).estimate_from_angle(ang, conf)
            ests[dcfg.drum_id] = est
    return svc.process_orientations(ests, t)


def test_angle_wraparound_and_delta() -> None:
    assert wrap_angle_deg(190.0) == pytest.approx(-170.0)
    assert wrap_angle_deg(-190.0) == pytest.approx(170.0)
    assert angular_delta_deg(-170.0, 170.0) == pytest.approx(20.0)
    assert angular_delta_deg(170.0, -170.0) == pytest.approx(-20.0)


def test_01_upright_extended_period_zero_events() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=IST)
    for _ in range(30):
        t += timedelta(seconds=1.0)
        evs = drive_angle(svc, {"DRUM_01": 1.0, "DRUM_02": -2.0, "DRUM_03": 0.5}, t)
        assert evs == []
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 0


def test_02_03_04_05_full_tilt_cycle_and_rearm() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 10, 0, 0, tzinfo=IST)

    # (2) Drum 01 completes one tilt -> 1 event
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 45.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.store.get_daily_summary("2026-12-29").drum_01_count == 1
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1

    # (3) Remains tilted for long period -> STILL 1 event
    for _ in range(25):
        t += timedelta(seconds=1.0)
        drive_angle(svc, {"DRUM_01": 50.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1

    # (4) Returns upright -> NO additional event
    for _ in range(15):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 2.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1

    # (5) Tilts again after rearming -> 2nd event
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 48.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.store.get_daily_summary("2026-12-29").drum_01_count == 2
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 2


def test_06_07_simultaneous_and_all_three_drums() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 11, 0, 0, tzinfo=IST)

    # (6) Two drums tilt simultaneously -> 2 events
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 45.0, "DRUM_02": 42.0, "DRUM_03": 0.0}, t)
    s = svc.store.get_daily_summary("2026-12-29")
    assert (s.drum_01_count, s.drum_02_count, s.drum_03_count, s.combined_count) == (1, 1, 0, 2)

    # (7) Third drum tilts independently -> 3 combined events
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 45.0, "DRUM_02": 42.0, "DRUM_03": 46.0}, t)
    s = svc.store.get_daily_summary("2026-12-29")
    assert (s.drum_01_count, s.drum_02_count, s.drum_03_count, s.combined_count) == (1, 1, 1, 3)


def test_08_worker_blocks_drum_no_false_event() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 12, 0, 0, tzinfo=IST)
    for _ in range(10):
        t += timedelta(seconds=0.5)
        drive_angle(svc, {"DRUM_01": None, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.status_payload()["drums"][0]["state"] == DrumState.OCCLUDED.value
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 0


def test_09_camera_disconnect_preserves_uncertainty() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 12, 30, 0, tzinfo=IST)
    drive_angle(svc, {"DRUM_01": 35.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    svc.mark_camera_unavailable(t + timedelta(seconds=1))
    st = svc.status_payload()
    assert st["camera_health"]["health_status"] == "UNAVAILABLE"
    assert st["drums"][0]["state"] == DrumState.UNKNOWN.value
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 0


def test_10_restart_while_tilted_no_duplicate_event(tmp_path: Path) -> None:
    db_file = tmp_path / "drum_restart.db"
    svc1 = make_service(db_file)
    t = datetime(2026, 12, 29, 14, 0, 0, tzinfo=IST)

    # Confirm tilt on DRUM_02
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc1, {"DRUM_01": 0.0, "DRUM_02": 48.0, "DRUM_03": 0.0}, t)
    assert svc1.store.get_daily_summary("2026-12-29").combined_count == 1
    svc1.store.close()

    # Simulate application restart while DRUM_02 is STILL tilted
    svc2 = make_service(db_file)
    for _ in range(15):
        t += timedelta(seconds=0.5)
        drive_angle(svc2, {"DRUM_01": 0.0, "DRUM_02": 48.0, "DRUM_03": 0.0}, t)
    assert svc2.store.get_daily_summary("2026-12-29").combined_count == 1
    svc2.store.close()


def test_11_duplicate_event_delivery_counted_once() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 15, 0, 0, tzinfo=IST)
    confirmed = []
    for _ in range(12):
        t += timedelta(seconds=0.3)
        confirmed.extend(drive_angle(svc, {"DRUM_03": 50.0, "DRUM_01": 0.0, "DRUM_02": 0.0}, t))
    assert len(confirmed) == 1
    # Re-deliver exact same event
    assert svc.store.commit_tilt_event(confirmed[0]) is False
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1
    assert any(a["action"] == "REJECT_DUPLICATE_EVENT" for a in svc.store.list_audit_logs())


def test_12_tilted_across_midnight_ist_no_duplicate() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 23, 59, 50, tzinfo=IST)
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 46.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1

    # Cross midnight into 2026-12-30 while STILL tilted
    t = datetime(2026, 12, 30, 0, 0, 5, tzinfo=IST)
    for _ in range(15):
        t += timedelta(seconds=1.0)
        drive_angle(svc, {"DRUM_01": 46.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t)
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1
    assert svc.store.get_daily_summary("2026-12-30").combined_count == 0


def test_min_95_percent_confidence_gate() -> None:
    svc = make_service()
    t = datetime(2026, 12, 29, 16, 0, 0, tzinfo=IST)
    # 0.94 confidence (< 0.95 minimum) must NOT confirm a tilt event
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 48.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t, conf=0.94)
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 0
    assert svc.status_payload()["drums"][0]["state"] == DrumState.OCCLUDED.value

    # 0.96 confidence (>= 0.95 minimum) confirms and records in dashboard summary
    for _ in range(12):
        t += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 48.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t, conf=0.96)
    assert svc.store.get_daily_summary("2026-12-29").drum_01_count == 1
    assert svc.store.get_daily_summary("2026-12-29").combined_count == 1


def test_drum_tilt_api_dashboard_csv_and_calibration(tmp_path: Path) -> None:
    router, svc = create_drum_tilt_router(CFG_PATH, tmp_path / "api.db")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    assert client.get("/drums").status_code == 200
    assert client.get("/api/v1/drums/status").status_code == 200
    assert client.get("/api/v1/drums/analytics").status_code == 200
    assert client.get("/api/v1/drums/camera/snapshot").headers["content-type"] == "image/jpeg"

    r_csv = client.get("/api/v1/drums/export.csv")
    assert r_csv.status_code == 200
    assert "drum_id" in r_csv.text

    # Drive one tilt event and verify Excel export includes emptied time + daily total
    t_ev = datetime(2026, 12, 30, 10, 0, 0, tzinfo=IST)
    for _ in range(12):
        t_ev += timedelta(seconds=0.3)
        drive_angle(svc, {"DRUM_01": 46.0, "DRUM_02": 0.0, "DRUM_03": 0.0}, t_ev)

    r_xlsx = client.get("/api/v1/drums/export.xlsx?date=2026-12-30")
    assert r_xlsx.status_code == 200
    assert r_xlsx.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    import io
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert wb.sheetnames == ["Daily Summary", "Drum Emptied Times"]
    ws_sum = wb["Daily Summary"]
    assert ws_sum["E2"].value == 1  # Total Drums Emptied for 2026-12-30
    ws_ev = wb["Drum Emptied Times"]
    assert ws_ev["B2"].value == "DRUM_01"
    assert ws_ev["D2"].value  # Emptied Time (IST) populated

    # All-dates Excel export works without a date filter
    r_xlsx_all = client.get("/api/v1/drums/export.xlsx")
    assert r_xlsx_all.status_code == 200
    wb_all = load_workbook(io.BytesIO(r_xlsx_all.content))
    assert wb_all["Daily Summary"]["E2"].value == 1

    r_cal = client.put(
        "/api/v1/drums/DRUM_01/calibration",
        json={"tilt_threshold_deg": 30.0, "reset_threshold_deg": 10.0, "calibration_version": "cal-test-1"},
    )
    assert r_cal.status_code == 200
    assert r_cal.json()["calibration_version"] == "cal-test-1"

    # Model reload failure must NOT report success and must preserve state
    r_reload = client.post("/api/v1/drums/model/reload")
    assert r_reload.status_code == 400
    assert r_reload.json()["detail"]["model_ready"] is False
    svc.store.close()


def test_real_uploaded_cls_model_loads_and_detects(monkeypatch: pytest.MonkeyPatch) -> None:
    weights = Path("models/drum_tilt/yolo11n_cls_v2/best.pt")
    sample = Path("drum_dataset/raw_sequences/live_20261229/main_stream_sample.jpg")
    if not weights.exists() or not sample.exists():
        pytest.skip("Uploaded model or sample frame not present.")
    import cv2

    monkeypatch.setenv("DRUM_YOLO_WEIGHTS", str(weights))
    svc = make_service()
    assert svc.detector.model_ready is True
    assert svc.detector.task_mode == "classify"

    frame = cv2.imread(str(sample))
    dets = svc.detector.detect(frame)
    assert set(dets.keys()) == {"DRUM_01", "DRUM_02", "DRUM_03"}
    assert all(d.cls_state in {"upright", "tipped", "blocked"} for d in dets.values())
    svc.store.close()
