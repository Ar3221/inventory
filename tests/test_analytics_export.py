"""Tests for day/month/year stock flow analytics, Excel export, and dashboard view separation."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from wh_inv.api import create_app
from wh_inv.contracts import WarehouseConfig
from wh_inv.db import InventoryStore
from wh_inv.pipeline import WarehousePipeline

CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "warehouse.example.yaml"


def _seed_ledger(store: InventoryStore) -> None:
    # Day 1 (2025-11-15): +5 inbound to zone_recv_01
    store.commit_correction_event(
        event_id=uuid4(),
        idempotency_key="k-2025-11-15-in",
        zone_id="zone_recv_01",
        delta_qty=5,
        corrects_entry_id=None,
        rationale="Inbound batch Nov 2025",
        evidence_refs=[],
        decided_at=datetime(2025, 11, 15, 10, 0, tzinfo=timezone.utc),
        actor="TEST",
        reason_code="SEED",
    )
    # Day 2 (2026-12-28): +3 added, -2 removed
    store.commit_correction_event(
        event_id=uuid4(),
        idempotency_key="k-2026-12-28-in",
        zone_id="zone_recv_01",
        delta_qty=3,
        corrects_entry_id=None,
        rationale="Added Dec 28",
        evidence_refs=[],
        decided_at=datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        actor="TEST",
        reason_code="SEED",
    )
    store.commit_correction_event(
        event_id=uuid4(),
        idempotency_key="k-2026-12-28-out",
        zone_id="zone_recv_01",
        delta_qty=-2,
        corrects_entry_id=None,
        rationale="Removed Dec 28",
        evidence_refs=[],
        decided_at=datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc),
        actor="TEST",
        reason_code="SEED",
    )
    # Day 3 (2026-12-29): +4 added, -1 removed
    store.commit_correction_event(
        event_id=uuid4(),
        idempotency_key="k-2026-12-29-in",
        zone_id="zone_storage_01",
        delta_qty=4,
        corrects_entry_id=None,
        rationale="Added Dec 29",
        evidence_refs=[],
        decided_at=datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc),
        actor="TEST",
        reason_code="SEED",
    )
    store.commit_correction_event(
        event_id=uuid4(),
        idempotency_key="k-2026-12-29-out",
        zone_id="zone_storage_01",
        delta_qty=-1,
        corrects_entry_id=None,
        rationale="Removed Dec 29",
        evidence_refs=[],
        decided_at=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
        actor="TEST",
        reason_code="SEED",
    )


def test_flow_analytics_and_excel_export() -> None:
    cfg = WarehouseConfig.from_yaml(CFG_PATH)
    store = InventoryStore(":memory:")
    pipe = WarehousePipeline(cfg, store)
    _seed_ledger(store)
    client = TestClient(create_app(pipe))

    # Dashboard HTML front page focuses on analytics and hides cameras tab initially
    home = client.get("/")
    assert home.status_code == 200
    assert "Analytics Dashboard" in home.text
    assert "Live Cameras" in home.text
    assert "Export Excel" in home.text
    assert 'id="viewCameras" class="hidden"' in home.text

    # Flow endpoint aggregates day/month/year accurately
    r_flows = client.get("/api/v1/analytics/flows")
    assert r_flows.status_code == 200
    flows = r_flows.json()
    assert flows["totals"] == {"added": 12, "removed": 3, "net": 9, "transfers": 0}
    assert len(flows["day"]) == 3
    assert len(flows["month"]) == 2
    assert len(flows["year"]) == 2
    assert flows["day"][1] == {"period": "2026-12-28", "added": 3, "removed": 2, "net": 1, "transfers": 0}
    assert flows["month"][1] == {"period": "2026-12", "added": 7, "removed": 3, "net": 4, "transfers": 0}
    assert flows["year"][0] == {"period": "2025", "added": 5, "removed": 0, "net": 5, "transfers": 0}
    assert flows["year"][1] == {"period": "2026", "added": 7, "removed": 3, "net": 4, "transfers": 0}

    # Excel export returns valid multi-sheet workbook
    r_xlsx = client.get("/api/v1/analytics/export.xlsx")
    assert r_xlsx.status_code == 200
    assert "spreadsheetml.sheet" in r_xlsx.headers["content-type"]
    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert wb.sheetnames == [
        "Summary",
        "Zone Breakdown",
        "Daily Flow",
        "Monthly Flow",
        "Yearly Flow",
        "Movement Events",
        "Inventory Ledger",
    ]
    ws_year = wb["Yearly Flow"]
    assert ws_year.cell(row=2, column=1).value == "2025"
    assert ws_year.cell(row=2, column=2).value == 5
    assert ws_year.cell(row=3, column=1).value == "2026"
    assert ws_year.cell(row=3, column=2).value == 7
    assert ws_year.cell(row=3, column=3).value == 3
    assert ws_year.cell(row=3, column=4).value == 4
