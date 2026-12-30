"""Global identity association with spatial memory, candidate matching, and ambiguity preservation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from wh_inv.contracts import (
    AssociationStatus,
    BoxStatus,
    Detection,
    IdentityAssignment,
    IdentityCandidate,
    LocalTrackObservation,
    ThresholdsConfig,
    TrackState,
)


@dataclass
class _EntityRecord:
    box_entity_id: UUID
    class_name: str
    status: BoxStatus
    current_zone_id: str | None
    world_x_m: float
    world_y_m: float
    velocity_mps: tuple[float, float]
    area_px: float
    appearance_vec: tuple[float, ...] | None
    identity_confidence: float
    first_seen_at: datetime
    last_seen_at: datetime
    last_camera_id: str


def _cosine_similarity(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    return max(0.0, min(1.0, (dot / (na * nb) + 1.0) * 0.5))


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    return max(1.0, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))


class GlobalIdentityEngine:
    """Associates local per-camera tracks to global box entities without forcing ambiguous merges."""

    def __init__(self, thresholds: ThresholdsConfig) -> None:
        self._thr = thresholds
        self._entities: dict[UUID, _EntityRecord] = {}
        self._session_to_entity: dict[UUID, UUID] = {}

    @property
    def entities(self) -> dict[UUID, _EntityRecord]:
        return self._entities

    def query_candidates(self, detection: Detection, window_s: float | None = None) -> list[IdentityCandidate]:
        gap_s = window_s if window_s is not None else self._thr.max_assoc_gap_s
        if detection.world_point is None:
            return []
        obs_area = _bbox_area(detection.bbox_xyxy)
        candidates: list[IdentityCandidate] = []
        for ent in self._entities.values():
            if ent.status == BoxStatus.EXITED:
                continue
            dt = (detection.captured_at - ent.last_seen_at).total_seconds()
            if dt < -0.5 or dt > gap_s:
                continue
            dt_pos = max(0.0, dt)
            pred_x = ent.world_x_m + ent.velocity_mps[0] * min(dt_pos, 2.0)
            pred_y = ent.world_y_m + ent.velocity_mps[1] * min(dt_pos, 2.0)
            dist = math.hypot(detection.world_point.x_m - pred_x, detection.world_point.y_m - pred_y)
            spatial_score = math.exp(-((dist / self._thr.sigma_pos_m) ** 2))
            temporal_score = math.exp(-(dt_pos / self._thr.tau_s))
            max_area = max(obs_area, ent.area_px, 1.0)
            geometry_score = max(0.0, min(1.0, 1.0 - abs(obs_area - ent.area_px) / max_area / 0.5))

            app_score: float | None = None
            reasons = [f"dist={dist:.2f}m", f"dt={dt_pos:.2f}s"]
            if detection.appearance_vec is not None and ent.appearance_vec is not None:
                app_score = _cosine_similarity(detection.appearance_vec, ent.appearance_vec)
                reasons.append(f"app={app_score:.2f}")
                score = (
                    0.40 * spatial_score
                    + 0.15 * temporal_score
                    + 0.15 * geometry_score
                    + 0.30 * app_score
                )
            else:
                score = 0.58 * spatial_score + 0.22 * temporal_score + 0.20 * geometry_score

            if score >= 0.20:
                candidates.append(
                    IdentityCandidate(
                        box_entity_id=ent.box_entity_id,
                        score=round(score, 4),
                        spatial_score=round(spatial_score, 4),
                        temporal_score=round(temporal_score, 4),
                        appearance_score=round(app_score, 4) if app_score is not None else None,
                        geometry_score=round(geometry_score, 4),
                        reasons=tuple(reasons),
                    )
                )
        candidates.sort(key=lambda c: c.score, reverse=True)
        return candidates

    def associate(self, observations: list[LocalTrackObservation]) -> list[IdentityAssignment]:
        assignments: list[IdentityAssignment] = []
        # Track which entities were already matched by another track in the same camera this batch.
        # Two simultaneous tracks from the same camera cannot represent the exact same physical box.
        claimed_by_cam_entity: dict[tuple[str, UUID], list[int]] = {}
        already_matched_in_cam: dict[str, set[UUID]] = {}

        for obs in observations:
            if obs.state in (TrackState.LOST, TrackState.EXITED):
                if obs.session_id in self._session_to_entity:
                    eid = self._session_to_entity[obs.session_id]
                    if eid in self._entities:
                        self._entities[eid].status = (
                            BoxStatus.EXITED if obs.state == TrackState.EXITED else BoxStatus.MISSING_UNRESOLVED
                        )
                continue

            det = obs.detection
            # If this session already owns an entity and another track in the same camera hasn't claimed it,
            # keep continuity first before global search.
            existing_cam_claims = already_matched_in_cam.setdefault(obs.camera_id, set())
            raw_candidates = self.query_candidates(det)
            candidates = [c for c in raw_candidates if c.box_entity_id not in existing_cam_claims]
            s1 = candidates[0].score if candidates else 0.0
            s2 = candidates[1].score if len(candidates) >= 2 else 0.0
            margin = round(s1 - s2, 4) if len(candidates) >= 2 else None

            status: AssociationStatus
            assigned_id: UUID | None = None

            if candidates and s1 >= self._thr.t_confirm and (len(candidates) == 1 or (s1 - s2) >= self._thr.t_margin):
                status = AssociationStatus.CONFIRMED
                assigned_id = candidates[0].box_entity_id
            elif candidates and s1 >= self._thr.t_candidate and len(candidates) >= 2 and (s1 - s2) < self._thr.t_margin:
                # Preserve ambiguity rather than guessing a permanent identity
                status = AssociationStatus.AMBIGUOUS
                assigned_id = None
            elif candidates and s1 >= self._thr.t_candidate:
                status = AssociationStatus.CANDIDATE
                assigned_id = candidates[0].box_entity_id
            else:
                # Spawn a new entity only for sufficiently stable detections
                if det.world_point is not None and obs.age_frames >= 3 and det.quality_score >= 0.45:
                    new_id = uuid4()
                    zone_id = det.zone_ids[0] if det.zone_ids else None
                    self._entities[new_id] = _EntityRecord(
                        box_entity_id=new_id,
                        class_name=det.class_name,
                        status=BoxStatus.PRESENT,
                        current_zone_id=zone_id,
                        world_x_m=det.world_point.x_m,
                        world_y_m=det.world_point.y_m,
                        velocity_mps=obs.velocity_mps or (0.0, 0.0),
                        area_px=_bbox_area(det.bbox_xyxy),
                        appearance_vec=det.appearance_vec,
                        identity_confidence=round(min(0.95, det.quality_score), 4),
                        first_seen_at=obs.first_seen_at,
                        last_seen_at=obs.last_seen_at,
                        last_camera_id=obs.camera_id,
                    )
                    self._session_to_entity[obs.session_id] = new_id
                    status = AssociationStatus.CONFIRMED
                    assigned_id = new_id
                    s1 = round(min(0.95, det.quality_score), 4)
                else:
                    status = AssociationStatus.CANDIDATE
                    assigned_id = None

            if assigned_id is not None and status == AssociationStatus.CONFIRMED:
                key = (obs.camera_id, assigned_id)
                claimed_by_cam_entity.setdefault(key, []).append(len(assignments))
                existing_cam_claims.add(assigned_id)
                self._update_entity(assigned_id, obs)
                self._session_to_entity[obs.session_id] = assigned_id

            assignments.append(
                IdentityAssignment(
                    assignment_id=uuid4(),
                    session_id=obs.session_id,
                    camera_id=obs.camera_id,
                    observed_at=obs.last_seen_at,
                    status=status,
                    assigned_box_id=assigned_id,
                    candidates=tuple(candidates[:5]),
                    confidence=round(s1, 4),
                    margin_to_runner_up=margin,
                )
            )

        # Split/merge guard: two simultaneous tracks from the same camera cannot both CONFIRMED-claim one entity
        for (_cam_id, _eid), idxs in claimed_by_cam_entity.items():
            if len(idxs) > 1:
                for idx in idxs:
                    orig = assignments[idx]
                    assignments[idx] = IdentityAssignment(
                        assignment_id=orig.assignment_id,
                        session_id=orig.session_id,
                        camera_id=orig.camera_id,
                        observed_at=orig.observed_at,
                        status=AssociationStatus.AMBIGUOUS,
                        assigned_box_id=None,
                        candidates=orig.candidates,
                        confidence=orig.confidence,
                        margin_to_runner_up=0.0,
                    )
        return assignments

    def mark_disappearance(self, session_id: UUID, ts: datetime) -> UUID | None:
        eid = self._session_to_entity.get(session_id)
        if eid and eid in self._entities:
            self._entities[eid].status = BoxStatus.MISSING_UNRESOLVED
            self._entities[eid].last_seen_at = ts
        return eid

    def get_entity_id_for_session(self, session_id: UUID) -> UUID | None:
        return self._session_to_entity.get(session_id)

    def _update_entity(self, entity_id: UUID, obs: LocalTrackObservation) -> None:
        ent = self._entities.get(entity_id)
        det = obs.detection
        if ent is None or det.world_point is None:
            return
        ent.world_x_m = det.world_point.x_m
        ent.world_y_m = det.world_point.y_m
        ent.last_seen_at = obs.last_seen_at
        ent.last_camera_id = obs.camera_id
        ent.area_px = _bbox_area(det.bbox_xyxy)
        if obs.velocity_mps is not None:
            ent.velocity_mps = obs.velocity_mps
        if det.zone_ids:
            ent.current_zone_id = det.zone_ids[0]
        if det.appearance_vec is not None:
            ent.appearance_vec = det.appearance_vec
        ent.status = BoxStatus.OCCLUDED if obs.state == TrackState.OCCLUDED else BoxStatus.PRESENT
