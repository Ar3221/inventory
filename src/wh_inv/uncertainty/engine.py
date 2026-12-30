"""Autonomous investigation for disappearances, ambiguities, and unexplained discrepancies."""

from __future__ import annotations

from uuid import UUID

from wh_inv.contracts import (
    DiscrepancyRecord,
    DiscrepancyStatus,
    DiscrepancyType,
    InvestigationResult,
    ZoneHealth,
)
from wh_inv.db.store import InventoryStore


class UncertaintyEngine:
    """Investigates disappearances and records unresolved discrepancies instead of guessing dispatch."""

    def __init__(self, store: InventoryStore) -> None:
        self._store = store

    def investigate_disappearance(
        self,
        *,
        zone_id: str | None,
        box_entity_id: UUID | None,
        session_id: UUID,
        zone_health: ZoneHealth,
        camera_id: str,
        evidence_refs: list[str],
    ) -> InvestigationResult | None:
        # 1. Suppress individual disappearance alerts during camera outage (handled by outage gap record)
        if zone_health == ZoneHealth.UNAVAILABLE:
            return None

        # 2. Check if a validated EXIT boundary crossing was already committed
        if self._store.has_recent_exit_event(box_entity_id, session_id):
            return None

        # 3. No exit evidence -> open HIGH severity DISAPPEARANCE_NO_EXIT without touching ledger
        did = self._store.open_discrepancy(
            discrepancy_type=DiscrepancyType.DISAPPEARANCE_NO_EXIT,
            severity="HIGH",
            zone_id=zone_id,
            box_entity_id=box_entity_id,
            event_id=None,
            expected_qty=None,
            observed_qty=None,
            summary=(
                f"Box track disappeared in {zone_id or 'unknown zone'} on {camera_id} "
                f"without a validated EXIT boundary crossing. Stock was NOT decremented."
            ),
            evidence_refs=evidence_refs,
        )
        return InvestigationResult(
            discrepancy_id=did,
            status=DiscrepancyStatus.OPEN,
            outcome_summary="Opened DISAPPEARANCE_NO_EXIT; preserved confirmed stock unchanged.",
        )

    def record_identity_ambiguity(
        self,
        *,
        zone_id: str | None,
        session_id: UUID,
        candidate_ids: list[str],
        confidence: float,
        margin: float | None,
    ) -> UUID:
        return self._store.open_discrepancy(
            discrepancy_type=DiscrepancyType.IDENTITY_AMBIGUITY,
            severity="MEDIUM",
            zone_id=zone_id,
            box_entity_id=None,
            event_id=None,
            expected_qty=None,
            observed_qty=None,
            summary=(
                f"Ambiguous identity on session {session_id} (conf={confidence:.2f}, margin={margin}); "
                f"preserved {len(candidate_ids)} candidate associations."
            ),
            evidence_refs=[f"session:{session_id}", *[f"cand:{cid}" for cid in candidate_ids]],
        )

    def list_open(self, zone_id: str | None = None) -> list[DiscrepancyRecord]:
        return [
            d
            for d in self._store.list_discrepancies(zone_id=zone_id)
            if d.status in (DiscrepancyStatus.OPEN, DiscrepancyStatus.INVESTIGATING, DiscrepancyStatus.STILL_UNCLEAR)
        ]
