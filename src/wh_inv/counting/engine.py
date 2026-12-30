"""Spatial-temporal occupancy fusion with cross-camera deduplication."""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime
from uuid import UUID, uuid4

from wh_inv.contracts import (
    AssociationStatus,
    CameraStatus,
    IdentityAssignment,
    LocalTrackObservation,
    ThresholdsConfig,
    TrackState,
    WarehouseConfig,
    ZoneHealth,
    ZoneOccupancySnapshot,
)


def _weighted_median(values_weights: list[tuple[int, float]]) -> int:
    if not values_weights:
        return 0
    sorted_vw = sorted(values_weights, key=lambda x: x[0])
    total_w = sum(w for _, w in sorted_vw)
    if total_w <= 0:
        return sorted_vw[len(sorted_vw) // 2][0]
    acc = 0.0
    half = total_w * 0.5
    for val, w in sorted_vw:
        acc += w
        if acc >= half:
            return val
    return sorted_vw[-1][0]


class CountingEngine:
    """Computes deduplicated zone occupancy snapshots without ever mutating inventory ledger."""

    def __init__(self, config: WarehouseConfig) -> None:
        self._cfg = config
        self._thr: ThresholdsConfig = config.thresholds
        self._history: dict[str, deque[tuple[datetime, int, float]]] = {}

    def compute_zone_health(
        self, zone_id: str, camera_statuses: dict[str, CameraStatus]
    ) -> tuple[ZoneHealth, list[str], list[str]]:
        cams = self._cfg.cameras_for_zone(zone_id)
        if not cams:
            return ZoneHealth.UNOBSERVABLE, [], []
        online: list[str] = []
        missing: list[str] = []
        degraded = 0
        for cam in cams:
            st = camera_statuses.get(cam.camera_id, CameraStatus.OFFLINE)
            if st == CameraStatus.ONLINE:
                online.append(cam.camera_id)
            elif st == CameraStatus.DEGRADED:
                online.append(cam.camera_id)
                degraded += 1
            else:
                missing.append(cam.camera_id)
        if not online:
            return ZoneHealth.UNAVAILABLE, online, missing
        if missing or degraded > 0:
            return ZoneHealth.STALE, online, missing
        return ZoneHealth.HEALTHY, online, missing

    def fuse_zone(
        self,
        zone_id: str,
        assignments: list[IdentityAssignment],
        observations: list[LocalTrackObservation],
        camera_statuses: dict[str, CameraStatus],
        ts: datetime,
    ) -> ZoneOccupancySnapshot:
        zone_cfg = self._cfg.zone_map()[zone_id]
        health, contributing, missing = self.compute_zone_health(zone_id, camera_statuses)
        assign_by_session: dict[UUID, IdentityAssignment] = {a.session_id: a for a in assignments}

        in_zone_active: list[LocalTrackObservation] = []
        occluded_count = 0
        for obs in observations:
            if obs.camera_id not in contributing:
                continue
            if zone_id not in obs.detection.zone_ids:
                continue
            if obs.state == TrackState.OCCLUDED:
                occluded_count += 1
                continue
            if obs.state in (TrackState.TENTATIVE, TrackState.ACTIVE):
                in_zone_active.append(obs)

        # 1. Group observations sharing a CONFIRMED global entity ID
        confirmed_entity_ids: set[str] = set()
        unassociated_obs: list[LocalTrackObservation] = []

        for obs in in_zone_active:
            asn = assign_by_session.get(obs.session_id)
            if asn and asn.status == AssociationStatus.CONFIRMED and asn.assigned_box_id is not None:
                confirmed_entity_ids.add(str(asn.assigned_box_id))
            else:
                unassociated_obs.append(obs)

        # 2. Greedy cross-camera floor-space deduplication for unassociated observations.
        #    Never merge two distinct observations from the same camera.
        clusters: list[list[LocalTrackObservation]] = []
        for obs in unassociated_obs:
            wp = obs.detection.world_point
            placed = False
            if wp is not None:
                for cluster in clusters:
                    same_cam = any(c.camera_id == obs.camera_id for c in cluster)
                    if same_cam:
                        continue
                    for member in cluster:
                        mwp = member.detection.world_point
                        if mwp is not None:
                            dist = math.hypot(wp.x_m - mwp.x_m, wp.y_m - mwp.y_m)
                            if dist <= self._thr.dedup_radius_m:
                                cluster.append(obs)
                                placed = True
                                break
                    if placed:
                        break
            if not placed:
                clusters.append([obs])

        dedup_ids = sorted(confirmed_entity_ids) + [f"tmp:{i}" for i in range(len(clusters))]
        raw_count = len(confirmed_entity_ids) + len(clusters)

        # Effective coverage adjusts for offline cameras covering the zone
        total_cams = max(1, len(self._cfg.cameras_for_zone(zone_id)))
        cam_fraction = len(contributing) / total_cams
        effective_coverage = round(zone_cfg.coverage_ratio * cam_fraction, 3)

        mean_quality = (
            sum(o.detection.quality_score for o in in_zone_active) / len(in_zone_active)
            if in_zone_active
            else (1.0 if health == ZoneHealth.HEALTHY else 0.0)
        )
        weight = max(0.05, effective_coverage * max(0.2, mean_quality))

        hist = self._history.setdefault(zone_id, deque(maxlen=60))
        hist.append((ts, raw_count, weight))
        cutoff = ts.timestamp() - self._thr.count_window_s
        window_items = [(q, w) for t, q, w in hist if t.timestamp() >= cutoff]
        smoothed_qty = _weighted_median(window_items) if window_items else raw_count

        confidence = round(min(1.0, effective_coverage * (0.5 + 0.5 * mean_quality)), 3)
        if health == ZoneHealth.UNAVAILABLE:
            confidence = 0.0

        return ZoneOccupancySnapshot(
            snapshot_id=uuid4(),
            zone_id=zone_id,
            captured_at=ts,
            zone_health=health,
            observed_qty=smoothed_qty,
            deduplicated_box_ids=tuple(dedup_ids),
            unassociated_count=len(clusters),
            occluded_track_count=occluded_count,
            contributing_cameras=tuple(contributing),
            missing_cameras=tuple(missing),
            confidence=confidence,
            coverage_ratio=effective_coverage,
        )
