"""Deterministic multi-camera warehouse simulation demonstrating Architecture v1.0.

Run:
    python -m wh_inv.demo
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from wh_inv.contracts import (
    CameraStatus,
    Detection,
    WarehouseConfig,
    WorldPoint,
)
from wh_inv.db import InventoryStore
from wh_inv.pipeline import WarehousePipeline


def _det(
    camera_id: str,
    frame_seq: int,
    ts: datetime,
    x_m: float,
    y_m: float,
    zone_ids: tuple[str, ...],
    conf: float = 0.92,
) -> Detection:
    # Map world point roughly into deterministic bbox coords for clean ByteTrack IoU matching
    px = x_m * 40.0
    py = y_m * 40.0
    return Detection(
        detection_id=uuid4(),
        camera_id=camera_id,
        frame_seq=frame_seq,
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


def run_demo(db_path: str = "data/wh_inv_demo.db") -> WarehousePipeline:
    cfg = WarehouseConfig.from_yaml(Path("config/warehouse.example.yaml"))
    store = InventoryStore(db_path)
    pipeline = WarehousePipeline(cfg, store)

    t0 = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
    seq = 0

    def step(dets_by_cam: dict[str, list[Detection]], dt_s: float = 0.5):
        nonlocal t0, seq
        t0 = t0 + timedelta(seconds=dt_s)
        seq += 1
        return pipeline.process_frame_detections(dets_by_cam, t0)

    # 1. Box A enters receiving dock across bnd_entry_recv_1 (x=0.5)
    for x in [0.05, 0.1, 0.4, 0.95, 1.3, 1.6]:
        step({"cam_01": [_det("cam_01", seq, t0, x, 5.0, ("zone_recv_01",))]})

    # 2. Box A sits stationary inside receiving bay (seen by both cam_01 & cam_02 overlap -> no double count)
    for _ in range(8):
        step({
            "cam_01": [_det("cam_01", seq, t0, 5.0, 5.0, ("zone_recv_01",))],
            "cam_02": [_det("cam_02", seq, t0, 5.05, 5.02, ("zone_recv_01",))],
        })

    # 3. Box A transfers from zone_recv_01 -> zone_storage_01 across bnd_xfer_recv_storage (x=10.0)
    for x in [9.2, 9.5, 10.0, 10.6, 11.1, 11.5]:
        z = ("zone_recv_01",) if x < 10.0 else ("zone_storage_01",)
        step({"cam_02": [_det("cam_02", seq, t0, x, 5.0, z)]})

    # 4. Box B appears in storage and then disappears WITHOUT crossing any exit boundary
    for _ in range(4):
        step({"cam_02": [_det("cam_02", seq, t0, 15.0, 3.0, ("zone_storage_01",))]})
    for _ in range(77):
        step({"cam_02": []})

    # 5. Camera 3 temporarily goes offline and reconnects
    pipeline.set_camera_status("cam_03", CameraStatus.OFFLINE, t0 + timedelta(seconds=1))
    pipeline.set_camera_status("cam_03", CameraStatus.ONLINE, t0 + timedelta(seconds=5))

    print("=== Warehouse State After Autonomous Simulation ===")
    for z in store.list_zone_states():
        print(
            f"  {z.zone_id:18s} | health={z.zone_health.value:11s} | "
            f"confirmed={z.confirmed_qty:2d} | observed={str(z.observed_qty):4s} | "
            f"open_discrepancies={z.open_discrepancies}"
        )
    print(f"Total ledger entries : {len(store.list_ledger())}")
    print(f"Total open issues    : {len(store.list_discrepancies())}")
    print(f"Saved database       : {db_path}")
    return pipeline


if __name__ == "__main__":
    run_demo()
