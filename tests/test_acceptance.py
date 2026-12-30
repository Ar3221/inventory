"""Acceptance & integration test suite mapped to Engineering Specification v1.0 (A1-A9)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from wh_inv.api import create_app
from wh_inv.contracts import (
    AssociationStatus,
    CameraStatus,
    Detection,
    DiscrepancyType,
    EventState,
    EventType,
    MovementCandidate,
    WarehouseConfig,
    WorldPoint,
    ZoneHealth,
)
from wh_inv.db import InventoryStore
from wh_inv.perception import HomographyProjector
from wh_inv.pipeline import WarehousePipeline

CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "warehouse.example.yaml"


def make_pipeline() -> WarehousePipeline:
    cfg = WarehouseConfig.from_yaml(CFG_PATH)
    store = InventoryStore(":memory:")
    return WarehousePipeline(cfg, store)


def make_det(
    camera_id: str,
    seq: int,
    ts: datetime,
    x_m: float,
    y_m: float,
    zone_ids: tuple[str, ...],
    conf: float = 0.92,
) -> Detection:
    px, py = x_m * 40.0, y_m * 40.0
    return Detection(
        detection_id=uuid4(),
        camera_id=camera_id,
        frame_seq=seq,
        captured_at=ts,
        class_id=0,
        class_name="box",
        confidence=conf,
        bbox_xyxy=(px - 18.0, py - 18.0, px + 18.0, py + 18.0),
        ground_point_px=(px, py + 18.0),
        world_point=WorldPoint(x_m=x_m, y_m=y_m),
        zone_ids=zone_ids,
        quality_score=conf,
    )


def test_homography_projection() -> None:
    proj = HomographyProjector(((0.01, 0.0, 0.0), (0.0, 0.01, 0.0), (0.0, 0.0, 1.0)))
    wp = proj.project(500.0, 250.0)
    assert wp is not None
    assert wp.x_m == pytest.approx(5.0)
    assert wp.y_m == pytest.approx(2.5)


def test_append_only_ledger_and_audit_triggers() -> None:
    pipe = make_pipeline()
    pipe.inventory.commit_baseline(uuid4(), "zone_recv_01", 5, 0.95, ["snap:init"])

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        pipe.store.execute_raw("UPDATE inventory_ledger SET delta_qty = 99")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        pipe.store.execute_raw("DELETE FROM inventory_ledger")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        pipe.store.execute_raw("UPDATE audit_logs SET action = 'TAMPER'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        pipe.store.execute_raw("DELETE FROM audit_logs")


def test_a1_stationary_box_not_repeatedly_counted() -> None:
    pipe = make_pipeline()
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
    for i in range(25):
        t += timedelta(seconds=0.5)
        pipe.process_frame_detections(
            {"cam_01": [make_det("cam_01", i, t, 4.0, 5.0, ("zone_recv_01",))]},
            t,
        )
    assert pipe.store.get_confirmed_qty("zone_recv_01") == 0
    assert len(pipe.store.list_ledger()) == 0
    assert pipe.store.get_zone_state("zone_recv_01").observed_qty == 1


def test_a2_cross_camera_overlap_deduplicated() -> None:
    pipe = make_pipeline()
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
    for i in range(5):
        t += timedelta(seconds=0.5)
        pipe.process_frame_detections(
            {
                "cam_01": [make_det("cam_01", i, t, 5.0, 5.0, ("zone_recv_01",))],
                "cam_02": [make_det("cam_02", i, t, 5.08, 5.04, ("zone_recv_01",))],
            },
            t,
        )
    state = pipe.store.get_zone_state("zone_recv_01")
    assert state.observed_qty == 1


def test_a3_inbound_and_internal_transfer_atomic() -> None:
    pipe = make_pipeline()
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
    seq = 0

    # Cross entry boundary x=0.5 into zone_recv_01
    for x in [0.05, 0.10, 0.45, 0.95, 1.35, 1.65]:
        seq += 1
        t += timedelta(seconds=0.6)
        pipe.process_frame_detections(
            {"cam_01": [make_det("cam_01", seq, t, x, 5.0, ("zone_recv_01",))]}, t
        )

    assert pipe.store.get_confirmed_qty("zone_recv_01") == 1
    assert pipe.store.get_confirmed_qty("zone_storage_01") == 0

    # Cross transfer boundary x=10.0 from zone_recv_01 -> zone_storage_01
    for x in [9.2, 9.5, 10.0, 10.55, 11.0, 11.4]:
        seq += 1
        t += timedelta(seconds=0.6)
        z = ("zone_recv_01",) if x < 10.0 else ("zone_storage_01",)
        pipe.process_frame_detections({"cam_02": [make_det("cam_02", seq, t, x, 5.0, z)]}, t)

    assert pipe.store.get_confirmed_qty("zone_recv_01") == 0
    assert pipe.store.get_confirmed_qty("zone_storage_01") == 1
    # Total warehouse stock remains invariant across internal transfer
    total = sum(pipe.store.get_confirmed_qty(z.zone_id) for z in pipe.config.zones)
    assert total == 1


def test_a4_disappearance_without_exit_never_dispatches() -> None:
    pipe = make_pipeline()
    pipe.inventory.commit_baseline(uuid4(), "zone_storage_01", 1, 0.95, ["snap:init"])
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)

    for i in range(4):
        t += timedelta(seconds=0.5)
        pipe.process_frame_detections(
            {"cam_02": [make_det("cam_02", i, t, 14.0, 5.0, ("zone_storage_01",))]}, t
        )

    # Box vanishes in mid-zone without crossing any exit boundary
    for i in range(4, 82):
        t += timedelta(seconds=0.5)
        pipe.process_frame_detections({"cam_02": []}, t)

    assert pipe.store.get_confirmed_qty("zone_storage_01") == 1  # NOT decremented!
    discs = pipe.store.list_discrepancies()
    assert any(d.discrepancy_type == DiscrepancyType.DISAPPEARANCE_NO_EXIT for d in discs)


def test_a5_ambiguous_identity_preserved() -> None:
    pipe = make_pipeline()
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
    # Create two very close tracks in zone_storage_01
    for i in range(4):
        t += timedelta(seconds=0.5)
        pipe.process_frame_detections(
            {
                "cam_02": [
                    make_det("cam_02", i, t, 15.0, 5.0, ("zone_storage_01",)),
                    make_det("cam_02", i, t, 15.05, 5.0, ("zone_storage_01",)),
                ]
            },
            t,
        )
    # Verify identity engine refuses to force a single confirmed match when candidates tie
    t += timedelta(seconds=0.5)
    tie_det = make_det("cam_03", 10, t, 15.025, 5.0, ("zone_storage_01",))
    obs_res = pipe.process_frame_detections({"cam_03": [tie_det]}, t)
    statuses = [a.status for a in obs_res["assignments"] if a.camera_id == "cam_03"]
    assert statuses and statuses[0] in (AssociationStatus.AMBIGUOUS, AssociationStatus.CANDIDATE)


def test_duplicate_event_rejected_idempotently() -> None:
    pipe = make_pipeline()
    now = datetime(2026, 12, 29, 9, 10, 0, tzinfo=UTC)
    cand = MovementCandidate(
        event_id=uuid4(),
        idempotency_key="fixed_idem_key_001",
        event_type=EventType.INBOUND,
        detected_at=now,
        box_entity_id=None,
        session_ids=(uuid4(),),
        source_zone_id=None,
        destination_zone_id="zone_recv_01",
        boundary_id="bnd_entry_recv_1",
        crossing_direction="IN",
        quantity=1,
        evidence_score=0.92,
        evidence_refs=("det:1",),
        camera_ids=("cam_01",),
    )
    d1 = pipe.inventory.process_movement(cand, {"zone_recv_01": ZoneHealth.HEALTHY})
    cand_dup = MovementCandidate(**{**cand.__dict__, "event_id": uuid4()})
    d2 = pipe.inventory.process_movement(cand_dup, {"zone_recv_01": ZoneHealth.HEALTHY})

    assert d1.state == EventState.COMMITTED
    assert d2.state == EventState.REJECTED_DUPLICATE
    assert pipe.store.get_confirmed_qty("zone_recv_01") == 1
    assert any(a["action"] == "REJECT_DUPLICATE" for a in pipe.store.list_audit_logs())


def test_a7_camera_outage_and_reconnect_reconciliation() -> None:
    pipe = make_pipeline()
    t = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
    pipe.inventory.commit_baseline(uuid4(), "zone_dispatch_01", 2, 0.95, ["snap:init"])

    outage_info = pipe.set_camera_status("cam_03", CameraStatus.OFFLINE, t)
    assert outage_info["outage_discrepancies"]
    assert pipe.store.get_zone_state("zone_dispatch_01").zone_health == ZoneHealth.UNAVAILABLE

    recon = pipe.set_camera_status("cam_03", CameraStatus.ONLINE, t + timedelta(seconds=10))
    assert recon["reconnect_outcomes"]["zone_dispatch_01"] == "DISCREPANCY_OPENED"
    # Confirmed stock remains untouched despite reconnect count=0 vs confirmed=2
    assert pipe.store.get_confirmed_qty("zone_dispatch_01") == 2


def test_a8_a9_api_audit_and_confirmed_vs_observed_separation() -> None:
    pipe = make_pipeline()
    pipe.inventory.commit_baseline(uuid4(), "zone_recv_01", 3, 0.95, ["snap:init"])
    app = create_app(pipe)
    client = TestClient(app)

    r_health = client.get("/api/v1/health")
    assert r_health.status_code == 200
    assert r_health.json()["offline_capable"] is True

    r_zones = client.get("/api/v1/zones")
    assert r_zones.status_code == 200
    recv = next(z for z in r_zones.json()["items"] if z["zone_id"] == "zone_recv_01")
    assert recv["confirmed_qty"] == 3
    assert "observed_qty" in recv

    r_corr = client.post(
        "/api/v1/ledger/corrections",
        json={
            "zone_id": "zone_recv_01",
            "delta_qty": -1,
            "reason_code": "AUDIT_ADJUSTMENT",
            "rationale": "Optional physical audit verified 2 crates.",
            "evidence_refs": ["audit:01"],
        },
    )
    assert r_corr.status_code == 201
    assert pipe.store.get_confirmed_qty("zone_recv_01") == 2

    # Every ledger entry maps to an event and audit log
    ledger = client.get("/api/v1/ledger").json()["items"]
    audits = client.get("/api/v1/audit-logs").json()["items"]
    audit_event_ids = {a["event_id"] for a in audits if a["event_id"]}
    assert all(entry["event_id"] in audit_event_ids for entry in ledger)

    r_metrics = client.get("/metrics")
    assert r_metrics.status_code == 200
    assert "wh_zone_confirmed_qty" in r_metrics.text

    r_dash = client.get("/")
    assert r_dash.status_code == 200
    assert "Autonomous Warehouse Inventory System" in r_dash.text
