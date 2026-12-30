"""Autonomous Drum Tilt Detection & Daily Counting System (Camera: dhoop plant)."""

from .models import (
    CameraHealthRecord,
    DrumConfig,
    DrumState,
    DrumSystemConfig,
    DrumTrackingState,
    OrientationEstimate,
    TiltEventRecord,
    DailySummary,
)
from .orientation import PivotOrientationEstimator, angular_delta_deg, wrap_angle_deg
from .state_machine import DrumTiltStateMachine, StateMachineOutput
from .store import DrumTiltStore

__all__ = [
    "CameraHealthRecord",
    "DailySummary",
    "DrumConfig",
    "DrumState",
    "DrumSystemConfig",
    "DrumTiltStateMachine",
    "DrumTiltStore",
    "DrumTrackingState",
    "OrientationEstimate",
    "PivotOrientationEstimator",
    "StateMachineOutput",
    "TiltEventRecord",
    "angular_delta_deg",
    "wrap_angle_deg",
]
