"""Camera outage/reconnect reconciliation, count-mismatch detection, and commissioning baseline."""

from __future__ import annotations

from uuid import uuid4

from wh_inv.contracts import (
    BaselineReport,
    DiscrepancyType,
    WarehouseConfig,
    ZoneHealth,
    ZoneOccupancySnapshot,
    utc_now,
)
from wh_inv.db.store import InventoryStore
from wh_inv.inventory import InventoryEngine


class ReconciliationEngine:
    """Reconciles observed snapshots against ledger state without silently rewriting stock."""

    def __init__(
        self,
        config: WarehouseConfig,
        store: InventoryStore,
        inventory_engine: InventoryEngine,
    ) -> None:
        self._cfg = config
        self._store = store
        self._inv = inventory_engine
        self._mismatch_streaks: dict[str, int] = {}

    def record_camera_outage(self, camera_id: str, affected_zones: list[str]) -> list[str]:
        opened: list[str] = []
        for zid in affected_zones:
            did = self._store.open_discrepancy(
                discrepancy_type=DiscrepancyType.CAMERA_OUTAGE_GAP,
                severity="MEDIUM",
                zone_id=zid,
                box_entity_id=None,
                event_id=None,
                expected_qty=self._store.get_confirmed_qty(zid),
                observed_qty=None,
                summary=(
                    f"Camera {camera_id} went OFFLINE affecting {zid}. "
                    f"Absence-based events suppressed during outage window."
                ),
                evidence_refs=[f"camera:{camera_id}"],
            )
            opened.append(str(did))
        return opened

    def reconcile_camera_reconnect(self, camera_id: str, snapshot: ZoneOccupancySnapshot) -> str:
        confirmed = self._store.get_confirmed_qty(snapshot.zone_id)
        observed = snapshot.observed_qty
        if confirmed == observed and snapshot.confidence >= 0.80:
            self._store.save_reconciliation_run(
                trigger_type="CAMERA_RECONNECT",
                camera_id=camera_id,
                zone_id=snapshot.zone_id,
                outcome="CLEAN",
                details={"confirmed_qty": confirmed, "observed_qty": observed, "confidence": snapshot.confidence},
            )
            return "CLEAN"

        did = self._store.open_discrepancy(
            discrepancy_type=DiscrepancyType.COUNT_MISMATCH,
            severity="HIGH",
            zone_id=snapshot.zone_id,
            box_entity_id=None,
            event_id=None,
            expected_qty=confirmed,
            observed_qty=observed,
            summary=(
                f"After camera {camera_id} reconnected, {snapshot.zone_id} shows "
                f"observed={observed} vs confirmed={confirmed} (conf={snapshot.confidence:.2f}). "
                f"Ledger was NOT silently altered."
            ),
            evidence_refs=[f"snap:{snapshot.snapshot_id}", f"camera:{camera_id}"],
        )
        self._store.save_reconciliation_run(
            trigger_type="CAMERA_RECONNECT",
            camera_id=camera_id,
            zone_id=snapshot.zone_id,
            outcome="DISCREPANCY_OPENED",
            details={"discrepancy_id": str(did), "confirmed_qty": confirmed, "observed_qty": observed},
        )
        return "DISCREPANCY_OPENED"

    def evaluate_count_snapshot(self, snapshot: ZoneOccupancySnapshot) -> bool:
        """Open COUNT_MISMATCH only after persistent discrepancy on a healthy, high-coverage zone."""
        zid = snapshot.zone_id
        if snapshot.zone_health != ZoneHealth.HEALTHY or snapshot.confidence < 0.80 or snapshot.coverage_ratio < 0.85:
            return False

        confirmed = self._store.get_confirmed_qty(zid)
        if snapshot.observed_qty == confirmed:
            self._mismatch_streaks[zid] = 0
            return False

        streak = self._mismatch_streaks.get(zid, 0) + 1
        self._mismatch_streaks[zid] = streak
        if streak < self._cfg.thresholds.reconcile_persistence_windows:
            return False

        if self._store.has_open_count_mismatch(zid):
            return False

        self._store.open_discrepancy(
            discrepancy_type=DiscrepancyType.COUNT_MISMATCH,
            severity="HIGH",
            zone_id=zid,
            box_entity_id=None,
            event_id=None,
            expected_qty=confirmed,
            observed_qty=snapshot.observed_qty,
            summary=(
                f"Persistent count mismatch in {zid}: observed={snapshot.observed_qty} vs "
                f"confirmed={confirmed} across {streak} checks. No automatic stock adjustment made."
            ),
            evidence_refs=[f"snap:{snapshot.snapshot_id}"],
        )
        self._store.save_reconciliation_run(
            trigger_type="COUNT_CONFLICT",
            camera_id=None,
            zone_id=zid,
            outcome="DISCREPANCY_OPENED",
            details={"confirmed_qty": confirmed, "observed_qty": snapshot.observed_qty, "streak": streak},
        )
        return True

    def commit_baseline_from_snapshots(
        self,
        snapshots: dict[str, ZoneOccupancySnapshot],
        auto_commit_eligible: bool = True,
    ) -> BaselineReport:
        run_id = uuid4()
        started_at = utc_now().isoformat()
        results: dict[str, dict[str, object]] = {}
        unobservable: list[str] = []
        any_partial = False

        for zone in self._cfg.zones:
            snap = snapshots.get(zone.zone_id)
            if snap is None or snap.zone_health == ZoneHealth.UNAVAILABLE:
                any_partial = True
                unobservable.append(f"{zone.zone_id}: no live camera coverage")
                results[zone.zone_id] = {
                    "qty": None,
                    "confidence": 0.0,
                    "coverage_ratio": 0.0,
                    "committed": False,
                    "reason": "UNAVAILABLE",
                }
                continue

            eligible = snap.coverage_ratio >= 0.85 and snap.confidence >= zone.min_baseline_conf
            committed = False
            if eligible and auto_commit_eligible:
                self._inv.commit_baseline(
                    baseline_run_id=run_id,
                    zone_id=zone.zone_id,
                    qty=snap.observed_qty,
                    confidence=snap.confidence,
                    evidence_refs=[f"snap:{snap.snapshot_id}"],
                )
                committed = True
            elif not eligible:
                any_partial = True
                unobservable.append(
                    f"{zone.zone_id}: coverage={snap.coverage_ratio:.2f}, conf={snap.confidence:.2f}"
                )

            results[zone.zone_id] = {
                "qty": snap.observed_qty,
                "confidence": snap.confidence,
                "coverage_ratio": snap.coverage_ratio,
                "committed": committed,
                "reason": "AUTO_COMMITTED" if committed else "INSUFFICIENT_OBSERVABILITY",
            }

        completed_at = utc_now().isoformat()
        status = "PARTIAL" if any_partial else "COMPLETED"
        notes = "; ".join(unobservable) if unobservable else None
        self._store.save_baseline_run(run_id, started_at, completed_at, status, results, notes)
        return BaselineReport(
            baseline_run_id=run_id,
            status=status,
            started_at=started_at,
            completed_at=completed_at,
            zone_results=results,
            unobservable_notes=notes,
        )
