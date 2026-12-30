"""Virtual boundary crossing detection with hysteresis, dwell time, and evidence scoring."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID, uuid4

from wh_inv.contracts import (
    AssociationStatus,
    BoundaryConfig,
    BoundaryType,
    CameraStatus,
    EventType,
    IdentityAssignment,
    LocalTrackObservation,
    MovementCandidate,
    TrackState,
    WarehouseConfig,
    make_movement_idempotency_key,
)


def _signed_distance_and_projection(
    px: float,
    py: float,
    seg_p1: tuple[float, float],
    seg_p2: tuple[float, float],
    normal: tuple[float, float],
) -> tuple[float, bool]:
    """Return signed perpendicular distance along `normal` and whether projection lies on segment."""
    x1, y1 = seg_p1
    x2, y2 = seg_p2
    dx, dy = x2 - x1, y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq < 1e-9:
        return 0.0, False
    t = ((px - x1) * dx + (py - y1) * dy) / seg_len_sq
    on_segment = -0.15 <= t <= 1.15
    n_len = math.hypot(normal[0], normal[1])
    nx, ny = (normal[0] / n_len, normal[1] / n_len) if n_len > 1e-9 else (1.0, 0.0)
    signed_dist = (px - x1) * nx + (py - y1) * ny
    return signed_dist, on_segment


@dataclass
class _TrackBoundaryState:
    side_a_entered_at: datetime | None = None
    side_b_entered_at: datetime | None = None
    crossed_emitted: bool = False
    frames_in_band: int = 0
    crossing_confs: list[float] = field(default_factory=list)
    last_side: str | None = None
    last_pos: tuple[float, float] | None = None


class MovementEngine:
    """Emits MovementCandidate events when tracks cleanly cross configured virtual boundaries."""

    def __init__(self, config: WarehouseConfig) -> None:
        self._cfg = config
        self._states: dict[tuple[UUID, str], _TrackBoundaryState] = {}

    def evaluate(
        self,
        observations: list[LocalTrackObservation],
        assignments: list[IdentityAssignment],
        camera_statuses: dict[str, CameraStatus],
    ) -> list[MovementCandidate]:
        assign_map = {a.session_id: a for a in assignments}
        candidates: list[MovementCandidate] = []

        for obs in observations:
            if obs.state not in (TrackState.TENTATIVE, TrackState.ACTIVE):
                continue
            wp = obs.detection.world_point
            if wp is None or obs.is_stationary:
                continue

            asn = assign_map.get(obs.session_id)
            for bnd in self._cfg.boundaries:
                if not bnd.active:
                    continue
                if bnd.camera_ids and obs.camera_id not in bnd.camera_ids:
                    continue
                cam_status = camera_statuses.get(obs.camera_id, CameraStatus.OFFLINE)
                if cam_status not in (CameraStatus.ONLINE, CameraStatus.DEGRADED):
                    continue

                cand = self._check_boundary(obs, asn, bnd, wp.x_m, wp.y_m, camera_statuses)
                if cand is not None:
                    candidates.append(cand)
        return candidates

    def _check_boundary(
        self,
        obs: LocalTrackObservation,
        asn: IdentityAssignment | None,
        bnd: BoundaryConfig,
        x_m: float,
        y_m: float,
        camera_statuses: dict[str, CameraStatus],
    ) -> MovementCandidate | None:
        dist, on_seg = _signed_distance_and_projection(
            x_m, y_m, bnd.segment_floor_m[0], bnd.segment_floor_m[1], bnd.direction_vector
        )
        if not on_seg:
            return None

        key = (obs.session_id, bnd.boundary_id)
        st = self._states.setdefault(key, _TrackBoundaryState())
        ts = obs.last_seen_at
        h = bnd.hysteresis_m

        # Track hysteresis state
        if dist < -h:
            if st.side_a_entered_at is None:
                st.side_a_entered_at = ts
            st.last_side = "A"
            st.side_b_entered_at = None
            st.crossed_emitted = False
            st.crossing_confs.clear()
            st.frames_in_band = 0
        elif -h <= dist <= h:
            st.frames_in_band += 1
            st.crossing_confs.append(obs.detection.confidence)
        elif dist > h:
            if st.side_a_entered_at is not None and not st.crossed_emitted:
                if st.side_b_entered_at is None:
                    st.side_b_entered_at = ts
                st.crossing_confs.append(obs.detection.confidence)

                dwell_a_ms = (ts - st.side_a_entered_at).total_seconds() * 1000.0
                dwell_b_ms = (ts - st.side_b_entered_at).total_seconds() * 1000.0

                if dwell_a_ms >= bnd.min_dwell_ms and dwell_b_ms >= bnd.min_dwell_ms and obs.age_frames >= 3:
                    # Check direction vector alignment
                    vx, vy = obs.velocity_mps or (
                        (x_m - st.last_pos[0], y_m - st.last_pos[1]) if st.last_pos else (0.0, 0.0)
                    )
                    v_len = math.hypot(vx, vy)
                    nx, ny = bnd.direction_vector
                    n_len = math.hypot(nx, ny)
                    dot = (
                        ((vx * nx + vy * ny) / (v_len * n_len))
                        if (v_len > 1e-4 and n_len > 1e-4)
                        else 1.0
                    )
                    st.last_pos = (x_m, y_m)
                    if dot < 0.35:
                        return None

                    st.crossed_emitted = True
                    st.last_side = "B"
                    return self._build_candidate(obs, asn, bnd, st, dot, camera_statuses)
            else:
                st.last_side = "B"

        st.last_pos = (x_m, y_m)
        return None

    def _build_candidate(
        self,
        obs: LocalTrackObservation,
        asn: IdentityAssignment | None,
        bnd: BoundaryConfig,
        st: _TrackBoundaryState,
        dir_dot: float,
        camera_statuses: dict[str, CameraStatus],
    ) -> MovementCandidate:
        mean_conf = (
            sum(st.crossing_confs) / len(st.crossing_confs)
            if st.crossing_confs
            else obs.detection.confidence
        )
        continuity = min(1.0, 0.65 + 0.15 * st.frames_in_band)
        online_bnd_cams = [
            cid
            for cid in bnd.camera_ids
            if camera_statuses.get(cid, CameraStatus.OFFLINE) == CameraStatus.ONLINE
        ]
        multi_cam_score = 1.0 if len(online_bnd_cams) >= 2 else 0.78

        id_confirmed = asn is not None and asn.status == AssociationStatus.CONFIRMED and asn.assigned_box_id is not None
        id_ambiguous = asn is not None and asn.status == AssociationStatus.AMBIGUOUS
        id_score = 1.0 if id_confirmed else (0.35 if id_ambiguous else 0.65)
        dir_score = max(0.0, min(1.0, dir_dot))

        evidence_score = round(
            0.30 * mean_conf
            + 0.25 * continuity
            + 0.20 * multi_cam_score
            + 0.15 * id_score
            + 0.10 * dir_score,
            4,
        )

        event_type = {
            BoundaryType.ENTRY: EventType.INBOUND,
            BoundaryType.EXIT: EventType.OUTBOUND,
            BoundaryType.TRANSFER: EventType.TRANSFER,
        }[bnd.boundary_type]

        box_entity_id = asn.assigned_box_id if id_confirmed else None
        box_or_track_key = str(box_entity_id) if box_entity_id else str(obs.session_id)

        flags: list[str] = []
        if id_ambiguous:
            flags.append("AMBIGUOUS_ID")
        if camera_statuses.get(obs.camera_id) == CameraStatus.DEGRADED:
            flags.append("CAMERA_DEGRADED")

        idem_key = make_movement_idempotency_key(
            event_type=event_type,
            boundary_id=bnd.boundary_id,
            box_or_track_key=box_or_track_key,
            detected_at=obs.last_seen_at,
            source_zone_id=bnd.from_zone_id,
            destination_zone_id=bnd.to_zone_id,
        )

        return MovementCandidate(
            event_id=uuid4(),
            idempotency_key=idem_key,
            event_type=event_type,
            detected_at=obs.last_seen_at,
            box_entity_id=box_entity_id,
            session_ids=(obs.session_id,),
            source_zone_id=bnd.from_zone_id,
            destination_zone_id=bnd.to_zone_id,
            boundary_id=bnd.boundary_id,
            crossing_direction="IN"
            if event_type == EventType.INBOUND
            else ("OUT" if event_type == EventType.OUTBOUND else "A_TO_B"),
            quantity=1,
            evidence_score=evidence_score,
            evidence_refs=(f"det:{obs.detection.detection_id}", f"session:{obs.session_id}"),
            camera_ids=(obs.camera_id,),
            flags=tuple(flags),
        )
