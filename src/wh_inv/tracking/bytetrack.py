"""Two-stage ByteTrack-style local tracker with occlusion and stationary detection."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID, uuid4

from wh_inv.contracts import Detection, LocalTrackObservation, ThresholdsConfig, TrackState
from wh_inv.perception import compute_bbox_iou


@dataclass
class _TrackSlot:
    session_id: UUID
    camera_id: str
    local_track_id: int
    state: TrackState
    first_seen_at: datetime
    last_seen_at: datetime
    last_detection: Detection
    age_frames: int = 1
    missed_frames: int = 0
    velocity_mps: tuple[float, float] | None = None
    history: deque[tuple[datetime, float, float]] = field(default_factory=lambda: deque(maxlen=150))

    def predicted_bbox(self) -> tuple[float, float, float, float]:
        return self.last_detection.bbox_xyxy

    def is_stationary(self, window_s: float, disp_threshold_m: float) -> bool:
        if len(self.history) < 2:
            return False
        latest_ts, lx, ly = self.history[-1]
        if (latest_ts - self.history[0][0]).total_seconds() < window_s:
            return False
        cutoff = latest_ts.timestamp() - window_s
        relevant = [(x, y) for ts, x, y in self.history if ts.timestamp() >= cutoff]
        if len(relevant) < 2:
            return False
        max_disp = max(math.hypot(x - lx, y - ly) for x, y in relevant)
        return max_disp < disp_threshold_m


class ByteTrackLocalTracker:
    """Maintains independent local tracks per camera using high/low confidence two-stage IoU matching."""

    def __init__(self, thresholds: ThresholdsConfig, match_iou: float = 0.25) -> None:
        self._thr = thresholds
        self._match_iou = match_iou
        self._next_local_id: dict[str, int] = {}
        self._tracks: dict[str, list[_TrackSlot]] = {}

    def update(
        self,
        camera_id: str,
        detections: list[Detection],
        ts: datetime,
    ) -> list[LocalTrackObservation]:
        slots = self._tracks.setdefault(camera_id, [])
        high_dets = [d for d in detections if d.confidence >= self._thr.det_conf_high]
        low_dets = [
            d
            for d in detections
            if self._thr.det_conf_low <= d.confidence < self._thr.det_conf_high
        ]

        active_indices = [
            i for i, t in enumerate(slots) if t.state in (TrackState.TENTATIVE, TrackState.ACTIVE, TrackState.OCCLUDED)
        ]

        # Stage 1: match high-confidence detections
        matched_pairs, unmatched_tracks, unmatched_high = self._match(
            slots, active_indices, high_dets, self._match_iou
        )

        # Stage 2: match remaining tracks against low-confidence detections (handles occlusion)
        matched_low, still_unmatched_tracks, _ = self._match(
            slots, unmatched_tracks, low_dets, max(0.15, self._match_iou - 0.10)
        )

        results: list[LocalTrackObservation] = []

        for t_idx, d_idx in matched_pairs:
            results.append(self._update_matched(slots[t_idx], high_dets[d_idx], ts))
        for t_idx, d_idx in matched_low:
            results.append(self._update_matched(slots[t_idx], low_dets[d_idx], ts))

        # Advance unmatched tracks toward OCCLUDED -> LOST
        for t_idx in still_unmatched_tracks:
            slot = slots[t_idx]
            slot.missed_frames += 1
            if slot.missed_frames <= 2 and slot.state == TrackState.ACTIVE:
                next_state = TrackState.ACTIVE
            elif slot.missed_frames <= self._thr.max_occlusion_frames:
                next_state = TrackState.OCCLUDED
            else:
                next_state = TrackState.LOST
            slot.state = next_state
            results.append(self._to_observation(slot))

        # Spawn new tracks for unmatched high-confidence detections
        for d_idx in unmatched_high:
            det = high_dets[d_idx]
            local_id = self._next_local_id.get(camera_id, 1)
            self._next_local_id[camera_id] = local_id + 1
            slot = _TrackSlot(
                session_id=uuid4(),
                camera_id=camera_id,
                local_track_id=local_id,
                state=TrackState.TENTATIVE,
                first_seen_at=ts,
                last_seen_at=ts,
                last_detection=det,
            )
            if det.world_point is not None:
                slot.history.append((ts, det.world_point.x_m, det.world_point.y_m))
            slots.append(slot)
            results.append(self._to_observation(slot))

        # Retain active/occluded tracks; prune long-lost tracks
        self._tracks[camera_id] = [
            t for t in slots if t.state != TrackState.LOST or t.missed_frames <= self._thr.max_occlusion_frames + 1
        ]
        return results

    def mark_exited(self, session_id: UUID) -> None:
        for slots in self._tracks.values():
            for slot in slots:
                if slot.session_id == session_id:
                    slot.state = TrackState.EXITED
                    return

    def active_tracks_for_camera(self, camera_id: str) -> list[LocalTrackObservation]:
        return [
            self._to_observation(t)
            for t in self._tracks.get(camera_id, [])
            if t.state in (TrackState.TENTATIVE, TrackState.ACTIVE, TrackState.OCCLUDED)
        ]

    def mark_camera_offline(self, camera_id: str, ts: datetime) -> list[LocalTrackObservation]:
        out: list[LocalTrackObservation] = []
        for slot in self._tracks.get(camera_id, []):
            if slot.state in (TrackState.TENTATIVE, TrackState.ACTIVE):
                slot.state = TrackState.OCCLUDED
                slot.missed_frames += 1
                out.append(self._to_observation(slot))
        return out

    def _match(
        self,
        slots: list[_TrackSlot],
        track_indices: list[int],
        detections: list[Detection],
        iou_threshold: float,
    ) -> tuple[list[tuple[int, int]], list[int], list[int]]:
        if not track_indices or not detections:
            return [], list(track_indices), list(range(len(detections)))

        candidates: list[tuple[float, int, int]] = []
        for t_idx in track_indices:
            slot = slots[t_idx]
            tbbox = slot.predicted_bbox()
            twp = slot.last_detection.world_point
            for d_idx, det in enumerate(detections):
                iou = compute_bbox_iou(tbbox, det.bbox_xyxy)
                score = iou
                if score < iou_threshold and twp is not None and det.world_point is not None:
                    dist = math.hypot(twp.x_m - det.world_point.x_m, twp.y_m - det.world_point.y_m)
                    if dist <= 1.2:
                        score = max(score, 1.0 - dist / 1.5)
                if score >= iou_threshold:
                    candidates.append((score, t_idx, d_idx))

        candidates.sort(reverse=True, key=lambda x: x[0])
        used_t: set[int] = set()
        used_d: set[int] = set()
        matched: list[tuple[int, int]] = []
        for _, t_idx, d_idx in candidates:
            if t_idx in used_t or d_idx in used_d:
                continue
            used_t.add(t_idx)
            used_d.add(d_idx)
            matched.append((t_idx, d_idx))

        unmatched_t = [t for t in track_indices if t not in used_t]
        unmatched_d = [d for d in range(len(detections)) if d not in used_d]
        return matched, unmatched_t, unmatched_d

    def _update_matched(
        self, slot: _TrackSlot, det: Detection, ts: datetime
    ) -> LocalTrackObservation:
        dt = max(1e-3, (ts - slot.last_seen_at).total_seconds())
        prev_wp = slot.last_detection.world_point
        if prev_wp is not None and det.world_point is not None:
            vx = (det.world_point.x_m - prev_wp.x_m) / dt
            vy = (det.world_point.y_m - prev_wp.y_m) / dt
            slot.velocity_mps = (vx, vy)
            slot.history.append((ts, det.world_point.x_m, det.world_point.y_m))
        slot.last_detection = det
        slot.last_seen_at = ts
        slot.age_frames += 1
        slot.missed_frames = 0
        slot.state = TrackState.ACTIVE if slot.age_frames >= 3 else TrackState.TENTATIVE
        return self._to_observation(slot)

    def _to_observation(self, slot: _TrackSlot) -> LocalTrackObservation:
        return LocalTrackObservation(
            session_id=slot.session_id,
            camera_id=slot.camera_id,
            local_track_id=slot.local_track_id,
            state=slot.state,
            first_seen_at=slot.first_seen_at,
            last_seen_at=slot.last_seen_at,
            detection=slot.last_detection,
            velocity_mps=slot.velocity_mps,
            age_frames=slot.age_frames,
            missed_frames=slot.missed_frames,
            is_stationary=slot.is_stationary(
                self._thr.stationary_window_s, self._thr.stationary_disp_m
            ),
        )
