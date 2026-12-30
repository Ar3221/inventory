# 03 — Algorithms & Autonomous State Machine

All threshold values below are **v1.0 defaults** stored in YAML configuration and tunable per site/camera after commissioning benchmarking.

## 1. Frame Synchronization, ROI & Calibration

### 1.1 Multi-Camera Time Synchronization
- Each camera frame carries `captured_at` (NTP-synced camera clock if reliable, otherwise host monotonic clock converted to UTC minus rolling median decode delay).
- Frames are bucketed into windows of width `sync_window_ms = 66 ms` (~1 frame at 15 FPS).
- A `SyncedFrameBatch` emits when:
  - All `ONLINE` cameras contributing to a zone have pushed a frame within `sync_window_ms`, **OR**
  - `max_wait_ms = 120 ms` elapses (missing cameras are listed in `missing_camera_ids` so downstream logic knows coverage is partial).

### 1.2 Floor-Plane Homography Projection
- Each camera stores a 3×3 homography matrix `H` mapping image ground-contact point `(u, v, 1)` to warehouse floor coordinates `(x_m, y_m, 1)`.
- Ground-contact point preference:
  1. Lowest centroid segment of the `YOLO11-seg` mask inside the bbox (handles perspective skew & tilted boxes).
  2. Fallback: bbox bottom-center `((x1 + x2) / 2, y2)`.
- Reprojection error is verified during calibration; cameras with mean error `> 0.15 m` are flagged `DEGRADED`.

## 2. Perception & Local Tracking

- **Detection & Segmentation:** `YOLO26` + `YOLO26-seg` run in batched FP16 TensorRT mode (native end-to-end NMS-free inference; ONNX Runtime fallback; `YOLO11` retained as benchmark fallback).
- **Default filters:**
  - `det_conf_high = 0.50` (ByteTrack high-score pool)
  - `det_conf_low = 0.20` (ByteTrack second-stage association pool)
  - `nms_iou = 0.55` (applied only when using legacy NMS-based fallback models such as `YOLO11`)
- **Occlusion ratio estimate:** fraction of detection mask/bbox area overlapped by nearer (larger `y2`) detections or truncated by ROI/frame borders.
- **Quality score:**
  `quality_score = det_conf * (1 - 0.5 * occlusion_ratio) * size_factor * sharpness_factor`
- **Stationary flag:** a track is marked `is_stationary = True` when its smoothed floor displacement over the last `3.0 s` is `< 0.12 m`.
- **Track lifecycle:**
  - `TENTATIVE`: `< 3` confirmed frames
  - `ACTIVE`: `≥ 3` confirmed frames and seen within `missed_frames ≤ 2`
  - `OCCLUDED`: missed for `3..max_occlusion_frames` (default `max_occlusion_frames = 75` at 15 FPS = `5.0 s`), especially when overlapping another track or static occluder
  - `LOST`: missed beyond `max_occlusion_frames` without validated exit crossing
  - `EXITED`: crossed validated `EXIT` boundary

## 3. Global Identity Engine (Confidence-Based, Uncertainty-Preserving)

### 3.1 Composite Candidate Score
For a local track observation `o` and an active/recently seen `box_entity` `e` within `max_assoc_gap_s = 10.0 s`:

```text
spatial_score    = exp(-(dist_floor_m(o, pred_pos(e)) / sigma_pos_m)^2)   # sigma_pos_m = 0.60 m
temporal_score   = exp(-(dt_seconds / tau_s))                              # tau_s = 6.0 s
geometry_score   = clamp(1 - abs(area_norm(o) - area_norm(e)) / 0.5, 0, 1)
appearance_score = cosine_sim(emb(o), emb(e)) if embeddings available else None

if appearance_score is not None:
    score = 0.40 * spatial_score + 0.15 * temporal_score + 0.15 * geometry_score + 0.30 * appearance_score
else:
    score = 0.58 * spatial_score + 0.22 * temporal_score + 0.20 * geometry_score
```

### 3.2 Ambiguity-Preserving Decision Rule
Let `s1` be the highest candidate score and `s2` the second highest (`0.0` if none):

- **Hard thresholds:** `T_confirm = 0.78`, `T_candidate = 0.55`, `T_margin = 0.12`.
- If `s1 >= T_confirm` AND `(s1 - s2) >= T_margin`:
  - Assign `CONFIRMED` to `top1`.
- Else if `s1 >= T_candidate` AND `(s1 - s2) < T_margin`:
  - Emit `AMBIGUOUS` (`assigned_box_id = None`), store all candidates in `identity_history.candidates_json`, open `IDENTITY_AMBIGUITY` record if ambiguity persists `> 3.0 s`.
- Else if `s1 >= T_candidate`:
  - Emit `CANDIDATE` (provisional link; never treated as permanent identity for dispatch proof alone).
- Else:
  - If track is stable (`age_frames >= 5`, `quality_score >= 0.55`), create a new `box_entity` in provisional state (`PRESENT`, confidence = track stability).

### 3.3 Split / Merge Protection
- Two simultaneous tracks from the **same camera** may never both hold `CONFIRMED` assignment to the same `box_entity_id`. If conflict occurs, downgrade both to `AMBIGUOUS` and record in `identity_history`.
- Cross-camera **same-frame** observations within `fusion_radius_m = 0.45 m` may share one `box_entity_id` (this is expected overlap deduplication).

## 4. Counting Engine (Spatial-Temporal Occupancy Fusion)

1. Filter to active tracks inside the zone floor polygon (`zone_id`).
2. **Cross-camera deduplication:**
   - Group observations already assigned the same `box_entity_id` into one cluster.
   - For unassociated detections across different cameras, run greedy connected-components clustering in floor space with threshold `dedup_radius_m = 0.45 m` (within the same `SyncedFrameBatch`).
   - Do **not** merge two distinct detections from the **same** camera.
3. **Temporal smoothing (anti-flicker):**
   - Maintain a sliding window of `count_window_s = 3.0 s`.
   - `observed_qty` = weighted median of fused frame counts (weighted by `coverage_ratio * mean_quality`).
4. **Occluded tracks:** tracked separately in `occluded_count` so operators know why `observed_qty` may temporarily dip.
5. **Stationary safety:** `CountingEngine` outputs occupancy snapshots only—it never emits `INBOUND` events.

## 5. Movement Engine (Virtual Boundary Crossing with Hysteresis)

For each virtual boundary `b` with segment `P1 -> P2` and unit normal `n`:

1. Project the track's smoothed world position `p(t)` to signed perpendicular distance `d(t)` from the boundary line.
2. Track enters the hysteresis band `[-h, +h]` where `h = b.hysteresis_m` (default `0.35 m`).
3. A valid crossing occurs **only** when:
   - Track had stable presence on side A (`d < -h`) for at least `min_dwell_ms` (default `500 ms`).
   - Track transitions to side B (`d > +h`) and remains on side B for at least `min_dwell_ms`.
   - Movement direction dot-product with `b.direction_vector` is `> 0.5`.
   - Covering camera(s) for the boundary are `ONLINE` (or `DEGRADED` with quality above floor).
   - Track has `age_frames >= 5` and is not a jittering stationary box.
4. **Evidence score for candidate crossing:**

```text
evidence_score = (
    0.30 * mean_crossing_det_conf
  + 0.25 * trajectory_continuity_score   # fraction of frames observed across [-h, +h]
  + 0.20 * multi_cam_agreement_score     # 1.0 if ≥2 cams agree, 0.75 if single healthy cam
  + 0.15 * identity_stability_score      # 1.0 if CONFIRMED ID, 0.65 if stable single track
  + 0.10 * direction_alignment_score     # normalized dot product
)
```

5. Emit `MovementCandidate` with deterministic `idempotency_key`.

## 6. Autonomous Event State Machine & Evidence Gate

```text
DETECTED -> VALIDATING
    |
    +-- duplicate idempotency_key ------------> REJECTED_DUPLICATE (audit log, no ledger write)
    |
    +-- hard rule violation (invalid zone) ---> REJECTED_INVALID   (audit log, no ledger write)
    |
    +-- passes all validation gates ----------> CONFIRMED -> COMMITTED (atomic ledger write)
    |
    +-- insufficient evidence ----------------> UNRESOLVED -> INVESTIGATING
                                                    |
                                                    +-- corroborating evidence found -> RESOLVED_COMMITTED (ledger write)
                                                    +-- still insufficient ----------> STILL_UNCLEAR (preserved, no ledger write)
```

### Evidence Validation Gate (Hard Rules)
A `MovementCandidate` passes to `CONFIRMED` **if and only if ALL** hold:
1. `evidence_score >= boundary.min_evidence_score` (default `0.78`).
2. `idempotency_key` not already committed.
3. For `OUTBOUND`: validated `EXIT` boundary crossing observed AND no conflicting active track of same `box_entity_id` inside warehouse.
4. For `INBOUND`: validated `ENTRY` boundary crossing observed AND zone health is not `UNAVAILABLE`.
5. For `TRANSFER`: `destination_zone_id` is in `source_zone.adjacent_zone_ids` AND crossing continuity is valid.
6. No unresolved same-camera identity conflict on the crossing track.

Otherwise the event transitions to `UNRESOLVED` and opens an `uncertainty_records` row.

## 7. Uncertainty Investigation & Autonomous Reconciliation

### 7.1 Disappearance Without Exit Evidence
When a track/entity transitions to `LOST`:
1. **Check occlusion:** Is it inside a known static occluder or overlapping another active track/pallet? If yes, extend grace window up to `max_occlusion_extend_s = 15.0 s`.
2. **Check other cameras:** Query `GlobalIdentityEngine` for matching detections within `10.0 s` across adjacent cameras.
3. **Check expected path:** Evaluate whether the box was near a valid `TRANSFER` or `EXIT` boundary before disappearing.
4. **Check exit crossing:** Search `movement_events` for a validated `EXIT` crossing involving the same `box_entity_id` or nearby `session_id` within `[-5 s, +10 s]`.
5. **Decision:**
   - Validated exit found -> link disappearance, no extra stock change.
   - Matching track found on another camera -> stitch identity, resume tracking.
   - Otherwise -> open `DISAPPEARANCE_NO_EXIT` in `uncertainty_records` (`severity = HIGH`). **Do NOT decrement stock.**

### 7.2 Camera Outage & Reconnect Reconciliation
- On camera `OFFLINE`:
  - Mark camera `OFFLINE`.
  - Recompute `zone_health`: `UNAVAILABLE` if 0 online cameras cover the zone, `STALE` if partial coverage remains.
  - Suppress disappearance-triggered `DISAPPEARANCE_NO_EXIT` alerts during the outage window (replace with a single `CAMERA_OUTAGE_GAP` record covering `[offline_at, reconnect_at]`).
- On camera `RECONNECT`:
  1. Wait for `stabilize_s = 5.0 s` of valid frames.
  2. Capture a fresh `ZoneOccupancySnapshot`.
  3. Compare `observed_qty` vs `confirmed_qty`:
     - If equal and confidence `>= 0.80`: close outage gap as `CLEAN`.
     - If mismatch (`|observed_qty - confirmed_qty| > 0`): open `COUNT_MISMATCH` discrepancy with before/after snapshot refs. **Never silently adjust ledger.**

### 7.3 Periodic Count Conflict Check
- Every `reconcile_interval_s = 60 s` (per `HEALTHY` zone):
  - If `|observed_qty - confirmed_qty| >= 1` persists for `persistence_windows = 3` consecutive snapshots (3 min) AND `observed_confidence >= 0.80` AND `coverage_ratio >= 0.85`:
    - Open `COUNT_MISMATCH` discrepancy (deduplicated per active zone mismatch so it doesn't spam alerts).
    - Trigger targeted evidence review (recent events, unresolved disappearances, occluded count).

## 8. Independent Inventory Initialization (Commissioning Baseline)

1. Discover all configured cameras and verify stream health & homography calibration.
2. Load warehouse zone polygons, ROIs, and virtual boundaries.
3. For each zone, collect multi-frame fused snapshots over `baseline_scan_s = 30.0 s`.
4. Compute `baseline_qty` = weighted median `observed_qty`, `baseline_confidence`, and `coverage_ratio`.
5. Classify each zone:
   - `coverage_ratio >= 0.85` AND `baseline_confidence >= zone.min_baseline_conf` -> auto-commit `BASELINE` event (`+baseline_qty`) into `inventory_ledger`.
   - Below threshold -> record `PARTIAL` baseline status and flag unobservable/low-visibility regions for optional one-time physical baseline entry.
6. After baseline completion, transition system to autonomous steady-state operation.
