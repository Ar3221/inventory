# 01 — Module Interfaces & Data Contracts

All internal modules communicate through strongly typed, immutable (frozen) Python dataclasses or Pydantic v2 models defined in `wh_inv.contracts`. Timestamps are always **timezone-aware UTC** (`datetime` with `tzinfo=UTC`).

## 1. Core Enumerations

```python
from enum import StrEnum

class CameraStatus(StrEnum):
    ONLINE = "ONLINE"
    DEGRADED = "DEGRADED"       # High latency, dropped frames, blur
    OFFLINE = "OFFLINE"
    RECONNECTING = "RECONNECTING"
    MAINTENANCE = "MAINTENANCE"

class ZoneHealth(StrEnum):
    HEALTHY = "HEALTHY"
    STALE = "STALE"             # Covering camera(s) degraded/offline
    UNAVAILABLE = "UNAVAILABLE" # Zero online cameras covering zone
    UNOBSERVABLE = "UNOBSERVABLE"  # Blind spot / occluded region

class TrackState(StrEnum):
    TENTATIVE = "TENTATIVE"
    ACTIVE = "ACTIVE"
    OCCLUDED = "OCCLUDED"
    LOST = "LOST"
    EXITED = "EXITED"

class AssociationStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    CANDIDATE = "CANDIDATE"
    AMBIGUOUS = "AMBIGUOUS"
    SPLIT = "SPLIT"
    MERGED = "MERGED"
    REJECTED = "REJECTED"

class EventType(StrEnum):
    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"
    TRANSFER = "TRANSFER"
    BASELINE = "BASELINE"
    CORRECTION = "CORRECTION"
    COUNT_SNAPSHOT = "COUNT_SNAPSHOT"

class EventState(StrEnum):
    DETECTED = "DETECTED"
    VALIDATING = "VALIDATING"
    CONFIRMED = "CONFIRMED"
    COMMITTED = "COMMITTED"
    UNRESOLVED = "UNRESOLVED"
    INVESTIGATING = "INVESTIGATING"
    RESOLVED_COMMITTED = "RESOLVED_COMMITTED"
    STILL_UNCLEAR = "STILL_UNCLEAR"
    REJECTED_DUPLICATE = "REJECTED_DUPLICATE"
    REJECTED_INVALID = "REJECTED_INVALID"

class DiscrepancyType(StrEnum):
    DISAPPEARANCE_NO_EXIT = "DISAPPEARANCE_NO_EXIT"
    APPEARANCE_NO_ENTRY = "APPEARANCE_NO_ENTRY"
    IDENTITY_AMBIGUITY = "IDENTITY_AMBIGUITY"
    COUNT_MISMATCH = "COUNT_MISMATCH"
    CAMERA_OUTAGE_GAP = "CAMERA_OUTAGE_GAP"
    UNEXPECTED_PATH = "UNEXPECTED_PATH"
    LOW_CONFIDENCE_CROSSING = "LOW_CONFIDENCE_CROSSING"
```

## 2. Canonical Pipeline Data Structures

### 2.1 Frame & Calibration

```python
@dataclass(frozen=True)
class FramePacket:
    camera_id: str
    frame_seq: int
    captured_at: datetime       # Camera RTSP/NTP timestamp or monotonic-adjusted UTC
    received_at: datetime       # Host ingestion timestamp
    width: int
    height: int
    image_ref: str              # Shared-memory handle / ring-buffer key (avoid copying raw frames)
    decode_latency_ms: float
    is_keyframe: bool

@dataclass(frozen=True)
class WorldPoint:
    x_m: float                  # Warehouse floor X in meters
    y_m: float                  # Warehouse floor Y in meters
    z_m: float = 0.0
    projection_error_m: float = 0.0

@dataclass(frozen=True)
class SyncedFrameBatch:
    batch_id: UUID
    reference_ts: datetime      # Center of sync window
    max_skew_ms: float          # Actual max delta between included cameras
    frames: tuple[FramePacket, ...]
    missing_camera_ids: tuple[str, ...]
```

### 2.2 Perception & Tracking

```python
@dataclass(frozen=True)
class Detection:
    detection_id: UUID
    camera_id: str
    frame_seq: int
    captured_at: datetime
    class_id: int
    class_name: str             # e.g., "box", "pallet_box", "crate"
    confidence: float           # [0.0, 1.0]
    bbox_xyxy: tuple[float, float, float, float]
    mask_polygon_px: tuple[tuple[float, float], ...] | None  # From YOLO11-seg
    ground_point_px: tuple[float, float]  # Bottom-center or mask contact point
    world_point: WorldPoint | None
    zone_ids: tuple[str, ...]
    occlusion_ratio: float      # [0.0, 1.0] estimated from overlapping masks/ROI edges
    appearance_vec: tuple[float, ...] | None  # L2-normalized embedding (optional/on-demand)
    quality_score: float        # Combined sharpness, size, truncation, occlusion score

@dataclass(frozen=True)
class LocalTrackObservation:
    session_id: UUID            # Unique per camera track lifecycle
    camera_id: str
    local_track_id: int         # ByteTrack ID within camera
    state: TrackState
    first_seen_at: datetime
    last_seen_at: datetime
    detection: Detection
    velocity_mps: tuple[float, float] | None
    age_frames: int
    missed_frames: int
    is_stationary: bool
```

### 2.3 Global Identity

```python
@dataclass(frozen=True)
class IdentityCandidate:
    box_entity_id: UUID
    score: float                # [0.0, 1.0] composite confidence
    spatial_score: float
    temporal_score: float
    appearance_score: float | None
    geometry_score: float
    reasons: tuple[str, ...]

@dataclass(frozen=True)
class IdentityAssignment:
    assignment_id: UUID
    session_id: UUID
    camera_id: str
    observed_at: datetime
    status: AssociationStatus
    assigned_box_id: UUID | None          # None when AMBIGUOUS or unresolved new candidate
    candidates: tuple[IdentityCandidate, ...]
    confidence: float
    margin_to_runner_up: float | None     # top1 - top2
```

### 2.4 Counting & Movement

```python
@dataclass(frozen=True)
class ZoneOccupancySnapshot:
    snapshot_id: UUID
    zone_id: str
    captured_at: datetime
    zone_health: ZoneHealth
    observed_qty: int
    deduplicated_box_ids: tuple[UUID, ...]  # Known global IDs + temp cluster IDs
    unassociated_count: int                 # Visible boxes without confirmed global ID
    occluded_track_count: int
    contributing_cameras: tuple[str, ...]
    missing_cameras: tuple[str, ...]
    confidence: float                       # [0.0, 1.0]
    coverage_ratio: float                   # Observable fraction of zone [0.0, 1.0]

@dataclass(frozen=True)
class MovementCandidate:
    event_id: UUID
    idempotency_key: str
    event_type: EventType                   # INBOUND | OUTBOUND | TRANSFER
    detected_at: datetime
    box_entity_id: UUID | None
    session_ids: tuple[UUID, ...]
    source_zone_id: str | None              # None for INBOUND
    destination_zone_id: str | None         # None for OUTBOUND
    boundary_id: str
    crossing_direction: str                 # "IN" | "OUT" | "A_TO_B"
    quantity: int                           # Default 1 for individual box event
    evidence_score: float                   # [0.0, 1.0]
    evidence_refs: tuple[str, ...]          # Observation IDs, snapshot IDs, clip refs
    camera_ids: tuple[str, ...]
    flags: tuple[str, ...]                  # e.g., ("AMBIGUOUS_ID", "CAMERA_DEGRADED")
```

### 2.5 Inventory Engine Result & Audit Envelope

```python
@dataclass(frozen=True)
class EvidenceDecision:
    event_id: UUID
    idempotency_key: str
    state: EventState
    should_commit: bool
    evidence_score: float
    rules_passed: tuple[str, ...]
    rules_failed: tuple[str, ...]
    discrepancy_type: DiscrepancyType | None
    rationale: str                          # Human-readable audit reason
    decided_at: datetime
```

## 3. Deterministic Idempotency Key Format

Every inventory-affecting candidate event MUST compute a deterministic `idempotency_key` before reaching the `InventoryEngine`:

- **Movement event:**  
  `sha256(f"{event_type}|{boundary_id}|{box_or_track_key}|{floor_ts_bucket_5s}|{src_zone}|{dst_zone}")`
  where `box_or_track_key` is `box_entity_id` if confirmed, else `primary_session_id`.
- **Baseline snapshot:**  
  `sha256(f"BASELINE|{zone_id}|{baseline_run_id}")`
- **Correction event:**  
  `sha256(f"CORRECTION|{corrects_entry_id}|{reason_code}|{revision}")`

If a `COMMITTED` event already exists with the same `idempotency_key`, the engine MUST return `EventState.REJECTED_DUPLICATE`, write an audit log entry, and perform zero ledger mutations.

## 4. Abstract Module Interfaces (`Protocol`)

```python
class FrameIngestor(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def status(self, camera_id: str) -> CameraStatus: ...
    async def frames(self) -> AsyncIterator[FramePacket]: ...

class FrameSynchronizer(Protocol):
    def push(self, frame: FramePacket) -> list[SyncedFrameBatch]: ...
    def flush_stale(self, now: datetime) -> list[SyncedFrameBatch]: ...

class PerceptionEngine(Protocol):
    async def infer_batch(self, batch: SyncedFrameBatch) -> list[Detection]: ...
    def extract_embedding(self, frame_ref: str, bbox_xyxy: tuple[float, float, float, float]) -> tuple[float, ...]: ...

class LocalTracker(Protocol):
    def update(self, camera_id: str, detections: list[Detection], ts: datetime) -> list[LocalTrackObservation]: ...
    def mark_camera_offline(self, camera_id: str, ts: datetime) -> list[LocalTrackObservation]: ...

class GlobalIdentityEngine(Protocol):
    def associate(self, observations: list[LocalTrackObservation]) -> list[IdentityAssignment]: ...
    def query_candidates(self, detection: Detection, window_s: float) -> list[IdentityCandidate]: ...
    def mark_disappearance(self, session_id: UUID, ts: datetime) -> None: ...

class CountingEngine(Protocol):
    def fuse_zone(
        self,
        zone_id: str,
        assignments: list[IdentityAssignment],
        observations: list[LocalTrackObservation],
        camera_statuses: dict[str, CameraStatus],
        ts: datetime,
    ) -> ZoneOccupancySnapshot: ...

class MovementEngine(Protocol):
    def evaluate(
        self,
        observations: list[LocalTrackObservation],
        assignments: list[IdentityAssignment],
        camera_statuses: dict[str, CameraStatus],
    ) -> list[MovementCandidate]: ...

class EvidenceValidator(Protocol):
    def validate(
        self,
        candidate: MovementCandidate,
        context: "ValidationContext",
    ) -> EvidenceDecision: ...

class InventoryEngine(Protocol):
    async def process_movement(self, candidate: MovementCandidate) -> EvidenceDecision: ...
    async def commit_baseline(self, zone_id: str, qty: int, confidence: float, evidence_refs: list[str]) -> EvidenceDecision: ...
    async def commit_correction(self, corrects_entry_id: UUID, delta: int, rationale: str, evidence_refs: list[str]) -> EvidenceDecision: ...
    async def get_zone_state(self, zone_id: str) -> "ZoneInventoryState": ...

class UncertaintyEngine(Protocol):
    async def open_discrepancy(self, discrepancy: "DiscrepancyCreate") -> UUID: ...
    async def investigate(self, discrepancy_id: UUID) -> "InvestigationResult": ...
    async def list_open(self, zone_id: str | None = None) -> list["DiscrepancyRecord"]: ...

class ReconciliationEngine(Protocol):
    async def reconcile_camera_reconnect(self, camera_id: str, snapshot: ZoneOccupancySnapshot) -> list[EvidenceDecision]: ...
    async def reconcile_count_snapshot(self, snapshot: ZoneOccupancySnapshot) -> list[UUID]: ...
    async def run_baseline_scan(self, zone_ids: list[str] | None = None) -> "BaselineReport": ...
```

## 5. Module Failure Isolation Rules

| Failing Module | Expected Behavior | Stock Safety Guarantee |
| --- | --- | --- |
| Single camera stream | Mark camera `OFFLINE`, affected zones `STALE`/`UNAVAILABLE` | Absence-based events suppressed |
| Perception GPU hiccup | Drop oldest non-keyframe batch, increment drop metric | No fabricated events |
| Identity matcher low confidence | Emit `AMBIGUOUS` assignment with candidate list | Never forces merge or ID swap |
| PostgreSQL transient error | Retry with exponential backoff; buffer in local durable outbox | Zero lost/duplicate commits (idempotency key) |
| Redis unavailable | Fall back to in-process `asyncio.Queue` | Core local pipeline keeps running |
| Web dashboard disconnected | Continue autonomous operation unaffected | UI is strictly an observer/operator surface |
