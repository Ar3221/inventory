"""Independent per-drum tilt event state machine with hysteresis, occlusion & midnight safety."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from .models import (
    DrumConfig,
    DrumState,
    DrumTrackingState,
    OrientationEstimate,
    TiltEventRecord,
    local_date_str,
    make_tilt_event_idempotency_key,
)


@dataclass(frozen=True)
class StateMachineOutput:
    state: DrumState
    smoothed_delta_deg: float | None
    confirmed_event: TiltEventRecord | None = None
    completed_event_id: str | None = None
    completed_event_end_ts: str | None = None
    audit_note: str | None = None


class DrumTiltStateMachine:
    """Tracks one drum through:

    UPRIGHT -> TILT_CANDIDATE -> ROTATING -> TILTED_CONFIRMED
            -> RETURNING -> UPRIGHT_CONFIRMED -> UPRIGHT

    Safety guarantees:
    - Increments count EXACTLY ONCE when entering TILTED_CONFIRMED from a previously upright cycle.
    - Preserves last known physical state across OCCLUDED, camera disconnects, restarts, and midnight.
    - Never silently converts missing visual evidence into UPRIGHT or TILTED.
    """

    def __init__(
        self,
        config: DrumConfig,
        *,
        timezone: str = "Asia/Kolkata",
        model_version: str = "untrained-v0",
    ) -> None:
        self.config = config
        self._tz = timezone
        self._model_version = model_version

        self.state: DrumState = DrumState.UPRIGHT
        self._pre_occlusion_state: DrumState = DrumState.UPRIGHT
        self._is_armed: bool = True  # Armed only after confirmed upright
        self._smoothed_delta: float | None = None
        self._last_orientation: float | None = None
        self._last_confidence: float = 0.0
        self._last_observed_ts: datetime | None = None
        self._active_track_id: str | None = None

        self._candidate_since: datetime | None = None
        self._rotating_since: datetime | None = None
        self._upright_since: datetime | None = None
        self._occluded_since: datetime | None = None

        self._active_event_id: str | None = None
        self._active_event_start_ts: datetime | None = None
        self._active_event_max_deg: float = 0.0

    def hydrate(self, persisted: DrumTrackingState) -> None:
        """Restore persisted physical state after process restart (prevents duplicate post-restart counts)."""
        self.state = persisted.current_state
        self._last_orientation = persisted.current_orientation
        self._smoothed_delta = persisted.angular_displacement
        self._last_confidence = persisted.confidence
        self._active_track_id = persisted.active_track_id
        if persisted.last_observed_timestamp:
            self._last_observed_ts = datetime.fromisoformat(persisted.last_observed_timestamp)

        if self.state in (DrumState.TILTED_CONFIRMED, DrumState.RETURNING):
            self._is_armed = False
            self._active_event_id = persisted.last_confirmed_event_id
            self._active_event_max_deg = abs(persisted.angular_displacement or 0.0)
            self._pre_occlusion_state = self.state
        elif self.state in (DrumState.UPRIGHT, DrumState.UPRIGHT_CONFIRMED):
            self._is_armed = True
            self._pre_occlusion_state = DrumState.UPRIGHT

    def snapshot(self) -> DrumTrackingState:
        return DrumTrackingState(
            drum_id=self.config.drum_id,
            current_state=self.state,
            current_orientation=self._last_orientation,
            angular_displacement=round(self._smoothed_delta, 2) if self._smoothed_delta is not None else None,
            last_observed_timestamp=self._last_observed_ts.isoformat() if self._last_observed_ts else None,
            confidence=round(self._last_confidence, 3),
            active_track_id=self._active_track_id,
            last_confirmed_event_id=self._active_event_id,
        )

    def mark_camera_unavailable(self, ts: datetime) -> StateMachineOutput:
        """Preserve last known physical state on disconnect; never fabricate a tilt or return."""
        if self.state not in (DrumState.OCCLUDED, DrumState.UNKNOWN):
            self._pre_occlusion_state = self.state
        self.state = DrumState.UNKNOWN
        self._last_confidence = 0.0
        return StateMachineOutput(
            state=self.state,
            smoothed_delta_deg=self._smoothed_delta,
            audit_note=f"Camera unavailable at {ts.isoformat()}; preserved prior state {self._pre_occlusion_state.value}.",
        )

    def update(
        self,
        estimate: OrientationEstimate | None,
        ts: datetime,
        *,
        track_id: str | None = None,
    ) -> StateMachineOutput:
        # Handle missing/occluded/low-confidence observations cleanly
        if (
            estimate is None
            or estimate.delta_angle_deg is None
            or estimate.confidence < self.config.min_confidence
        ):
            if self.state not in (DrumState.OCCLUDED, DrumState.UNKNOWN):
                self._pre_occlusion_state = self.state
                self._occluded_since = ts
            self.state = DrumState.OCCLUDED
            self._last_confidence = estimate.confidence if estimate else 0.0
            # Do NOT clear _is_armed or _active_event_id — preserve uncertainty!
            return StateMachineOutput(
                state=self.state,
                smoothed_delta_deg=self._smoothed_delta,
                audit_note="Occluded or low-confidence observation; prior physical state preserved.",
            )

        # Recover from OCCLUDED / UNKNOWN back to prior physical state before evaluating angle
        if self.state in (DrumState.OCCLUDED, DrumState.UNKNOWN):
            self.state = self._pre_occlusion_state
            self._occluded_since = None

        self._last_observed_ts = ts
        self._last_orientation = estimate.current_orientation_deg
        self._last_confidence = estimate.confidence
        if track_id is not None:
            self._active_track_id = track_id

        # Temporal EMA smoothing
        alpha = self.config.smoothing_alpha
        raw_delta = estimate.delta_angle_deg
        if self._smoothed_delta is None:
            self._smoothed_delta = raw_delta
        else:
            self._smoothed_delta = (1.0 - alpha) * self._smoothed_delta + alpha * raw_delta

        mag = self._effective_tilt_magnitude(self._smoothed_delta)
        tilt_thr = self.config.tilt_threshold_deg
        reset_thr = self.config.reset_threshold_deg
        cand_thr = reset_thr + 0.35 * (tilt_thr - reset_thr)

        # State transitions
        if self.state == DrumState.UPRIGHT:
            if self._is_armed and mag >= cand_thr:
                self.state = DrumState.TILT_CANDIDATE
                self._candidate_since = ts
                self._active_event_start_ts = ts
                self._active_event_max_deg = mag
            return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))

        if self.state == DrumState.TILT_CANDIDATE:
            if mag < reset_thr:
                self._reset_candidate()
                self.state = DrumState.UPRIGHT
                return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))
            self._active_event_max_deg = max(self._active_event_max_deg, mag)
            if mag >= tilt_thr and self._elapsed_s(self._candidate_since, ts) >= self.config.candidate_persist_s:
                self.state = DrumState.ROTATING
                self._rotating_since = ts
            return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))

        if self.state == DrumState.ROTATING:
            if mag < reset_thr:
                self._reset_candidate()
                self.state = DrumState.UPRIGHT
                return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))
            self._active_event_max_deg = max(self._active_event_max_deg, mag)
            if mag >= tilt_thr and self._elapsed_s(self._rotating_since, ts) >= self.config.confirm_persist_s:
                self.state = DrumState.TILTED_CONFIRMED
                self._is_armed = False
                start_ts = self._active_event_start_ts or ts
                event_id = str(uuid4())
                idem_key = make_tilt_event_idempotency_key(
                    self.config.drum_id, start_ts, self.config.calibration_version
                )
                self._active_event_id = event_id
                event = TiltEventRecord(
                    event_id=event_id,
                    idempotency_key=idem_key,
                    drum_id=self.config.drum_id,
                    event_date=local_date_str(ts, self._tz),
                    event_start_timestamp=start_ts.isoformat(),
                    event_confirmation_timestamp=ts.isoformat(),
                    event_end_timestamp=None,
                    maximum_angular_displacement=round(self._active_event_max_deg, 2),
                    confidence=round(self._last_confidence, 3),
                    evidence_image_path=None,
                    evidence_video_path=None,
                    calibration_version=self.config.calibration_version,
                    model_version=self._model_version,
                    event_status="CONFIRMED",
                )
                return StateMachineOutput(
                    state=self.state,
                    smoothed_delta_deg=round(self._smoothed_delta, 2),
                    confirmed_event=event,
                    audit_note=f"Confirmed tilt event {event_id} (max_deg={self._active_event_max_deg:.1f}).",
                )
            return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))

        if self.state == DrumState.TILTED_CONFIRMED:
            self._active_event_max_deg = max(self._active_event_max_deg, mag)
            if mag < tilt_thr - 0.25 * (tilt_thr - reset_thr):
                self.state = DrumState.RETURNING
                self._upright_since = None
            return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))

        if self.state == DrumState.RETURNING:
            if mag >= tilt_thr:
                self.state = DrumState.TILTED_CONFIRMED
                self._upright_since = None
                return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))
            if mag <= reset_thr:
                if self._upright_since is None:
                    self._upright_since = ts
                if self._elapsed_s(self._upright_since, ts) >= self.config.upright_persist_s:
                    self.state = DrumState.UPRIGHT_CONFIRMED
                    completed_id = self._active_event_id
                    # Immediately transition to rearmed UPRIGHT while reporting completion
                    self._is_armed = True
                    self._reset_candidate()
                    self.state = DrumState.UPRIGHT
                    return StateMachineOutput(
                        state=self.state,
                        smoothed_delta_deg=round(self._smoothed_delta, 2),
                        completed_event_id=completed_id,
                        completed_event_end_ts=ts.isoformat(),
                        audit_note=f"Drum returned upright and rearmed (completed {completed_id}).",
                    )
            else:
                self._upright_since = None
            return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))

        # UPRIGHT_CONFIRMED fallback
        self.state = DrumState.UPRIGHT
        self._is_armed = True
        return StateMachineOutput(state=self.state, smoothed_delta_deg=round(self._smoothed_delta, 2))

    def _effective_tilt_magnitude(self, delta_deg: float) -> float:
        d = self.config.tilt_direction.upper()
        if d == "CW":
            return max(0.0, delta_deg)
        if d == "CCW":
            return max(0.0, -delta_deg)
        return abs(delta_deg)

    def _reset_candidate(self) -> None:
        self._candidate_since = None
        self._rotating_since = None
        self._upright_since = None
        self._active_event_start_ts = None
        self._active_event_max_deg = 0.0

    @staticmethod
    def _elapsed_s(since: datetime | None, now: datetime) -> float:
        if since is None:
            return 0.0
        return max(0.0, (now - since).total_seconds())
