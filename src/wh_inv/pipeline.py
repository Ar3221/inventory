"""End-to-end WarehousePipeline orchestrator (Architecture v1.0)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from wh_inv.contracts import (
    AssociationStatus,
    CameraStatus,
    Detection,
    EvidenceDecision,
    IdentityAssignment,
    LocalTrackObservation,
    TrackState,
    WarehouseConfig,
    ZoneHealth,
    ZoneOccupancySnapshot,
)
from wh_inv.counting import CountingEngine
from wh_inv.db import InventoryStore
from wh_inv.identity import GlobalIdentityEngine
from wh_inv.inventory import InventoryEngine
from wh_inv.movement import MovementEngine
from wh_inv.perception import ZoneMatcher
from wh_inv.reconciliation import ReconciliationEngine
from wh_inv.tracking import ByteTrackLocalTracker
from wh_inv.uncertainty import UncertaintyEngine


class WarehousePipeline:
    """Wires perception detections through tracking, identity, counting, movement, inventory & reconciliation."""

    def __init__(self, config: WarehouseConfig, store: InventoryStore) -> None:
        self.config = config
        self.store = store
        self.store.sync_topology(config)

        self.zone_matcher = ZoneMatcher(config.zones)
        self.tracker = ByteTrackLocalTracker(config.thresholds)
        self.identity = GlobalIdentityEngine(config.thresholds)
        self.counting = CountingEngine(config)
        self.movement = MovementEngine(config)
        self.inventory = InventoryEngine(config, store)
        self.uncertainty = UncertaintyEngine(store)
        self.reconciliation = ReconciliationEngine(config, store, self.inventory)

        self.camera_statuses: dict[str, CameraStatus] = {
            c.camera_id: CameraStatus.ONLINE for c in config.cameras
        }
        for c in config.cameras:
            self.store.update_camera_status(c.camera_id, CameraStatus.ONLINE)

        self._reported_lost_sessions: set[UUID] = set()
        self._reported_ambiguous_sessions: set[UUID] = set()

    def set_camera_status(self, camera_id: str, status: CameraStatus, ts: datetime) -> dict[str, Any]:
        prev = self.camera_statuses.get(camera_id, CameraStatus.OFFLINE)
        self.camera_statuses[camera_id] = status
        self.store.update_camera_status(camera_id, status, last_frame_at=ts if status == CameraStatus.ONLINE else None)

        affected_zones = list(self.config.camera_map()[camera_id].zone_ids)
        result: dict[str, Any] = {"camera_id": camera_id, "prev": prev.value, "status": status.value, "affected_zones": affected_zones}

        if status == CameraStatus.OFFLINE and prev != CameraStatus.OFFLINE:
            self.tracker.mark_camera_offline(camera_id, ts)
            result["outage_discrepancies"] = self.reconciliation.record_camera_outage(camera_id, affected_zones)
            for zid in affected_zones:
                health, _, _ = self.counting.compute_zone_health(zid, self.camera_statuses)
                self.store.update_zone_health(zid, health)
        elif status == CameraStatus.ONLINE and prev in (CameraStatus.OFFLINE, CameraStatus.RECONNECTING):
            outcomes: dict[str, str] = {}
            all_obs = self._all_active_observations()
            assignments = self.identity.associate(all_obs)
            for zid in affected_zones:
                snap = self.counting.fuse_zone(zid, assignments, all_obs, self.camera_statuses, ts)
                self.store.record_snapshot(snap)
                outcomes[zid] = self.reconciliation.reconcile_camera_reconnect(camera_id, snap)
            result["reconnect_outcomes"] = outcomes
        return result

    def process_frame_detections(
        self,
        detections_by_camera: dict[str, list[Detection]],
        ts: datetime,
    ) -> dict[str, Any]:
        # 1. Local ByteTrack update per online camera
        all_obs: list[LocalTrackObservation] = []
        for cam_id, dets in detections_by_camera.items():
            if self.camera_statuses.get(cam_id, CameraStatus.OFFLINE) not in (
                CameraStatus.ONLINE,
                CameraStatus.DEGRADED,
            ):
                continue
            self.store.update_camera_status(cam_id, self.camera_statuses[cam_id], last_frame_at=ts)
            obs_list = self.tracker.update(cam_id, dets, ts)
            all_obs.extend(obs_list)

        # Include already-active tracks from other online cameras in this tick
        seen_sessions = {o.session_id for o in all_obs}
        for cam in self.config.cameras:
            if cam.camera_id in detections_by_camera:
                continue
            if self.camera_statuses.get(cam.camera_id) in (CameraStatus.ONLINE, CameraStatus.DEGRADED):
                for o in self.tracker.active_tracks_for_camera(cam.camera_id):
                    if o.session_id not in seen_sessions:
                        all_obs.append(o)

        # 2. Confidence-based global identity association
        assignments: list[IdentityAssignment] = self.identity.associate(all_obs)
        assign_map = {a.session_id: a for a in assignments}

        # Persist box entities & ambiguous identity records
        for obs in all_obs:
            asn = assign_map.get(obs.session_id)
            if asn and asn.status == AssociationStatus.CONFIRMED and asn.assigned_box_id is not None:
                ent = self.identity.entities.get(asn.assigned_box_id)
                if ent is not None:
                    self.store.upsert_box_entity(
                        box_entity_id=ent.box_entity_id,
                        class_name=ent.class_name,
                        status=ent.status.value,
                        current_zone_id=ent.current_zone_id,
                        world_x_m=ent.world_x_m,
                        world_y_m=ent.world_y_m,
                        identity_confidence=ent.identity_confidence,
                        first_seen_at=ent.first_seen_at,
                        last_seen_at=ent.last_seen_at,
                    )
            elif asn and asn.status == AssociationStatus.AMBIGUOUS:
                if obs.session_id not in self._reported_ambiguous_sessions:
                    self._reported_ambiguous_sessions.add(obs.session_id)
                    cands_json = [
                        {
                            "box_entity_id": str(c.box_entity_id),
                            "score": c.score,
                            "spatial_score": c.spatial_score,
                            "temporal_score": c.temporal_score,
                            "geometry_score": c.geometry_score,
                            "reasons": list(c.reasons),
                        }
                        for c in asn.candidates
                    ]
                    self.store.record_identity_history(
                        session_id=obs.session_id,
                        assigned_box_id=None,
                        status=asn.status.value,
                        confidence=asn.confidence,
                        margin_to_runner_up=asn.margin_to_runner_up,
                        candidates=cands_json,
                        reason="Candidate margin below T_margin; ambiguity preserved.",
                        recorded_at=ts,
                    )
                    zid = obs.detection.zone_ids[0] if obs.detection.zone_ids else None
                    self.uncertainty.record_identity_ambiguity(
                        zone_id=zid,
                        session_id=obs.session_id,
                        candidate_ids=[str(c.box_entity_id) for c in asn.candidates],
                        confidence=asn.confidence,
                        margin=asn.margin_to_runner_up,
                    )

        # 3. Zone health & occupancy snapshots (cross-camera dedup + temporal smoothing)
        zone_health_map: dict[str, ZoneHealth] = {}
        snapshots: dict[str, ZoneOccupancySnapshot] = {}
        for z in self.config.zones:
            snap = self.counting.fuse_zone(z.zone_id, assignments, all_obs, self.camera_statuses, ts)
            self.store.record_snapshot(snap)
            snapshots[z.zone_id] = snap
            zone_health_map[z.zone_id] = snap.zone_health

        # 4. Movement candidates -> Autonomous Inventory Engine
        candidates = self.movement.evaluate(all_obs, assignments, self.camera_statuses)
        decisions: list[EvidenceDecision] = []
        for cand in candidates:
            decision = self.inventory.process_movement(cand, zone_health_map)
            decisions.append(decision)
            if decision.state.value == "COMMITTED" and cand.event_type.value == "OUTBOUND":
                for sid in cand.session_ids:
                    self.tracker.mark_exited(sid)

        # 5. Lost track investigation (Disappearance != Dispatch)
        discrepancies_opened: list[str] = []
        for obs in all_obs:
            if obs.state == TrackState.LOST and obs.session_id not in self._reported_lost_sessions:
                self._reported_lost_sessions.add(obs.session_id)
                eid = self.identity.mark_disappearance(obs.session_id, ts)
                zid = obs.detection.zone_ids[0] if obs.detection.zone_ids else None
                zhealth = zone_health_map.get(zid, ZoneHealth.UNAVAILABLE) if zid else ZoneHealth.HEALTHY
                inv_res = self.uncertainty.investigate_disappearance(
                    zone_id=zid,
                    box_entity_id=eid,
                    session_id=obs.session_id,
                    zone_health=zhealth,
                    camera_id=obs.camera_id,
                    evidence_refs=[f"session:{obs.session_id}", f"det:{obs.detection.detection_id}"],
                )
                if inv_res is not None:
                    discrepancies_opened.append(str(inv_res.discrepancy_id))

        return {
            "observations": len(all_obs),
            "assignments": assignments,
            "snapshots": snapshots,
            "decisions": decisions,
            "discrepancies_opened": discrepancies_opened,
        }

    def _all_active_observations(self) -> list[LocalTrackObservation]:
        out: list[LocalTrackObservation] = []
        for cam in self.config.cameras:
            if self.camera_statuses.get(cam.camera_id) in (CameraStatus.ONLINE, CameraStatus.DEGRADED):
                out.extend(self.tracker.active_tracks_for_camera(cam.camera_id))
        return out
