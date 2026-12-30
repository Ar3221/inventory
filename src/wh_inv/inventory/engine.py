"""Evidence Validation Gate and single-authority Autonomous Inventory Engine."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from wh_inv.contracts import (
    DiscrepancyStatus,
    DiscrepancyType,
    EventState,
    EventType,
    EvidenceDecision,
    MovementCandidate,
    WarehouseConfig,
    ZoneHealth,
    ZoneInventoryState,
    make_baseline_idempotency_key,
    make_correction_idempotency_key,
    utc_now,
)

if TYPE_CHECKING:
    from wh_inv.db.store import InventoryStore


class EvidenceValidator:
    """Enforces hard business constraints before any stock-mutating commit."""

    def __init__(self, config: WarehouseConfig) -> None:
        self._cfg = config

    def validate(
        self,
        candidate: MovementCandidate,
        *,
        already_committed: bool,
        zone_health_map: dict[str, ZoneHealth],
        conflicting_active_entity_inside: bool = False,
    ) -> EvidenceDecision:
        passed: list[str] = []
        failed: list[str] = []
        discrepancy_type: DiscrepancyType | None = None
        now = utc_now()

        if already_committed:
            return EvidenceDecision(
                event_id=candidate.event_id,
                idempotency_key=candidate.idempotency_key,
                state=EventState.REJECTED_DUPLICATE,
                should_commit=False,
                evidence_score=candidate.evidence_score,
                rules_passed=(),
                rules_failed=("IDEMPOTENCY_UNIQUE",),
                discrepancy_type=None,
                rationale="Rejected duplicate event with already-committed idempotency_key.",
                decided_at=now,
            )
        passed.append("IDEMPOTENCY_UNIQUE")

        bnd = self._cfg.boundary_map().get(candidate.boundary_id)
        if bnd is None:
            return EvidenceDecision(
                event_id=candidate.event_id,
                idempotency_key=candidate.idempotency_key,
                state=EventState.REJECTED_INVALID,
                should_commit=False,
                evidence_score=candidate.evidence_score,
                rules_passed=tuple(passed),
                rules_failed=("VALID_BOUNDARY",),
                discrepancy_type=None,
                rationale=f"Unknown virtual boundary '{candidate.boundary_id}'.",
                decided_at=now,
            )
        passed.append("VALID_BOUNDARY")

        if "AMBIGUOUS_ID" in candidate.flags:
            failed.append("IDENTITY_NOT_AMBIGUOUS")
            discrepancy_type = DiscrepancyType.IDENTITY_AMBIGUITY
        else:
            passed.append("IDENTITY_NOT_AMBIGUOUS")

        if candidate.evidence_score >= bnd.min_evidence_score:
            passed.append("EVIDENCE_SCORE_OK")
        else:
            failed.append("EVIDENCE_SCORE_OK")
            discrepancy_type = discrepancy_type or DiscrepancyType.LOW_CONFIDENCE_CROSSING

        zone_map = self._cfg.zone_map()
        if candidate.event_type == EventType.INBOUND:
            dst = candidate.destination_zone_id
            if dst and dst in zone_map:
                if zone_health_map.get(dst, ZoneHealth.UNAVAILABLE) != ZoneHealth.UNAVAILABLE:
                    passed.append("ENTRY_ZONE_OBSERVABLE")
                else:
                    failed.append("ENTRY_ZONE_OBSERVABLE")
                    discrepancy_type = discrepancy_type or DiscrepancyType.CAMERA_OUTAGE_GAP
            else:
                failed.append("VALID_DESTINATION_ZONE")

        elif candidate.event_type == EventType.OUTBOUND:
            src = candidate.source_zone_id
            if src and src in zone_map:
                passed.append("VALID_SOURCE_ZONE")
            else:
                failed.append("VALID_SOURCE_ZONE")
            if conflicting_active_entity_inside:
                failed.append("NO_CONFLICTING_ACTIVE_TRACK")
                discrepancy_type = discrepancy_type or DiscrepancyType.IDENTITY_AMBIGUITY
            else:
                passed.append("NO_CONFLICTING_ACTIVE_TRACK")

        elif candidate.event_type == EventType.TRANSFER:
            src, dst = candidate.source_zone_id, candidate.destination_zone_id
            if src in zone_map and dst in zone_map and dst in zone_map[src].adjacent_zone_ids:
                passed.append("ADJACENT_TRANSFER_PATH")
            else:
                failed.append("ADJACENT_TRANSFER_PATH")
                discrepancy_type = discrepancy_type or DiscrepancyType.UNEXPECTED_PATH

        if not failed:
            return EvidenceDecision(
                event_id=candidate.event_id,
                idempotency_key=candidate.idempotency_key,
                state=EventState.CONFIRMED,
                should_commit=True,
                evidence_score=candidate.evidence_score,
                rules_passed=tuple(passed),
                rules_failed=(),
                discrepancy_type=None,
                rationale=(
                    f"Confirmed {candidate.event_type.value} crossing at {candidate.boundary_id} "
                    f"(score={candidate.evidence_score:.2f})."
                ),
                decided_at=now,
            )

        return EvidenceDecision(
            event_id=candidate.event_id,
            idempotency_key=candidate.idempotency_key,
            state=EventState.UNRESOLVED,
            should_commit=False,
            evidence_score=candidate.evidence_score,
            rules_passed=tuple(passed),
            rules_failed=tuple(failed),
            discrepancy_type=discrepancy_type or DiscrepancyType.LOW_CONFIDENCE_CROSSING,
            rationale=(
                f"Held as UNRESOLVED for {candidate.event_type.value} at {candidate.boundary_id}; "
                f"failed rules: {', '.join(failed)}."
            ),
            decided_at=now,
        )


class InventoryEngine:
    """Single authority allowed to mutate the append-only inventory ledger."""

    def __init__(self, config: WarehouseConfig, store: InventoryStore) -> None:
        self._cfg = config
        self._store = store
        self._validator = EvidenceValidator(config)

    def process_movement(
        self,
        candidate: MovementCandidate,
        zone_health_map: dict[str, ZoneHealth],
        conflicting_active_entity_inside: bool = False,
    ) -> EvidenceDecision:
        already_committed = self._store.is_idempotency_key_committed(candidate.idempotency_key)
        decision = self._validator.validate(
            candidate,
            already_committed=already_committed,
            zone_health_map=zone_health_map,
            conflicting_active_entity_inside=conflicting_active_entity_inside,
        )

        if decision.state == EventState.REJECTED_DUPLICATE:
            self._store.record_audit_log(
                action="REJECT_DUPLICATE",
                entity_type="movement_event",
                entity_id=str(candidate.event_id),
                event_id=None,
                decision_payload={
                    "idempotency_key": candidate.idempotency_key,
                    "event_type": candidate.event_type.value,
                    "boundary_id": candidate.boundary_id,
                },
                evidence_refs=list(candidate.evidence_refs),
            )
            return decision

        if decision.should_commit:
            committed = self._store.commit_movement_event(candidate, decision)
            if not committed:
                # Concurrent duplicate guard
                self._store.record_audit_log(
                    action="REJECT_DUPLICATE",
                    entity_type="movement_event",
                    entity_id=str(candidate.event_id),
                    event_id=None,
                    decision_payload={"idempotency_key": candidate.idempotency_key},
                    evidence_refs=list(candidate.evidence_refs),
                )
                return EvidenceDecision(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    state=EventState.REJECTED_DUPLICATE,
                    should_commit=False,
                    evidence_score=candidate.evidence_score,
                    rules_passed=(),
                    rules_failed=("IDEMPOTENCY_UNIQUE",),
                    discrepancy_type=None,
                    rationale="Rejected duplicate event during atomic ledger commit.",
                    decided_at=utc_now(),
                )
            return EvidenceDecision(
                event_id=decision.event_id,
                idempotency_key=decision.idempotency_key,
                state=EventState.COMMITTED,
                should_commit=True,
                evidence_score=decision.evidence_score,
                rules_passed=decision.rules_passed,
                rules_failed=decision.rules_failed,
                discrepancy_type=None,
                rationale=decision.rationale,
                decided_at=decision.decided_at,
            )

        # UNRESOLVED or REJECTED_INVALID: persist event without mutating ledger
        self._store.record_unresolved_event(candidate, decision)
        if decision.state == EventState.UNRESOLVED:
            self._store.open_discrepancy(
                discrepancy_type=decision.discrepancy_type or DiscrepancyType.LOW_CONFIDENCE_CROSSING,
                severity="MEDIUM",
                zone_id=candidate.source_zone_id or candidate.destination_zone_id,
                box_entity_id=candidate.box_entity_id,
                event_id=candidate.event_id,
                expected_qty=None,
                observed_qty=None,
                summary=decision.rationale,
                evidence_refs=list(candidate.evidence_refs),
            )
        return decision

    def commit_baseline(
        self,
        baseline_run_id: UUID,
        zone_id: str,
        qty: int,
        confidence: float,
        evidence_refs: list[str],
    ) -> EvidenceDecision:
        now = utc_now()
        event_id = uuid4()
        idem_key = make_baseline_idempotency_key(zone_id, baseline_run_id)
        if self._store.is_idempotency_key_committed(idem_key):
            return EvidenceDecision(
                event_id=event_id,
                idempotency_key=idem_key,
                state=EventState.REJECTED_DUPLICATE,
                should_commit=False,
                evidence_score=confidence,
                rules_passed=(),
                rules_failed=("IDEMPOTENCY_UNIQUE",),
                discrepancy_type=None,
                rationale="Baseline already committed for this run and zone.",
                decided_at=now,
            )
        decision = EvidenceDecision(
            event_id=event_id,
            idempotency_key=idem_key,
            state=EventState.COMMITTED,
            should_commit=True,
            evidence_score=confidence,
            rules_passed=("IDEMPOTENCY_UNIQUE", "BASELINE_COVERAGE_OK"),
            rules_failed=(),
            discrepancy_type=None,
            rationale=f"Autonomous commissioning baseline committed for {zone_id} (qty={qty}, conf={confidence:.2f}).",
            decided_at=now,
        )
        self._store.commit_baseline_event(
            event_id=event_id,
            baseline_run_id=baseline_run_id,
            idempotency_key=idem_key,
            zone_id=zone_id,
            qty=qty,
            confidence=confidence,
            rationale=decision.rationale,
            evidence_refs=evidence_refs,
            decided_at=now,
        )
        return decision

    def commit_correction(
        self,
        zone_id: str,
        delta_qty: int,
        reason_code: str,
        rationale: str,
        evidence_refs: list[str],
        corrects_entry_id: UUID | None = None,
        actor: str = "OPERATOR",
    ) -> EvidenceDecision:
        if delta_qty == 0:
            raise ValueError("Correction delta_qty must be non-zero.")
        now = utc_now()
        event_id = uuid4()
        revision = now.isoformat()
        idem_key = make_correction_idempotency_key(corrects_entry_id, zone_id, reason_code, revision)
        decision = EvidenceDecision(
            event_id=event_id,
            idempotency_key=idem_key,
            state=EventState.COMMITTED,
            should_commit=True,
            evidence_score=1.0,
            rules_passed=("APPEND_ONLY_CORRECTION", "AUDIT_RATIONALE_PRESENT"),
            rules_failed=(),
            discrepancy_type=None,
            rationale=rationale,
            decided_at=now,
        )
        self._store.commit_correction_event(
            event_id=event_id,
            idempotency_key=idem_key,
            zone_id=zone_id,
            delta_qty=delta_qty,
            corrects_entry_id=corrects_entry_id,
            rationale=rationale,
            evidence_refs=evidence_refs,
            decided_at=now,
            actor=actor,
            reason_code=reason_code,
        )
        return decision

    def get_zone_state(self, zone_id: str) -> ZoneInventoryState:
        return self._store.get_zone_state(zone_id)

    def resolve_discrepancy_no_change(self, discrepancy_id: UUID, note: str, actor: str = "OPERATOR") -> None:
        self._store.update_discrepancy_status(
            discrepancy_id, DiscrepancyStatus.RESOLVED_NO_CHANGE, note=note, actor=actor
        )
