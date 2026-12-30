# 00 — Architecture v1.0 (Frozen)

## 1. Status & Scope

This document freezes the high-level architecture for the **Standalone Autonomous Warehouse Inventory System** under policy **Autonomous with uncertainty protection**.

- **Objectives:** Accurate confirmed inventory quantity per zone **and** individual box tracking with visual identity where evidence supports it.
- **Infrastructure:** Existing CCTV / IP cameras (RTSP) + local NVIDIA GPU workstation/server.
- **External Dependencies:** None required for core operation (no ERP, WMS, barcode, RFID, or internet/cloud).
- **Cloud:** Optional read-only replication or off-site backup only.

## 2. System Data Flow

```text
EXISTING CCTV / IP CAMERAS (RTSP)
            |
            v
VIDEO INGESTION (FFmpeg / GStreamer / OpenCV)
            |
            v
FRAME PROCESSING (Sync / ROI / Homography Calibration)
            |
            v
AI PERCEPTION (YOLO26 + YOLO26-seg, NMS-free, via TensorRT / ONNX Runtime; YOLO11 fallback)
            |
            v
LOCAL TRACKING (ByteTrack; benchmarked vs DeepSORT / BoT-SORT)
            |
            v
GLOBAL IDENTITY ENGINE (Spatial memory / Candidate matching / Ambiguity preservation)
       +----+----+
       |         |
       v         v
COUNTING ENGINE  MOVEMENT ENGINE
(Zone occupancy, (Entry / Exit,
 snapshot fusion, internal transfers,
 dedup)           trajectory validation)
       |         |
       +----+----+
            |
            v
AUTONOMOUS INVENTORY ENGINE (Single authority for stock mutations)
       +----+----+
       |         |
       v         v
INVENTORY LEDGER  UNCERTAINTY ENGINE
(Append-only)     (Open discrepancies, investigation)
       |         |
       +----+----+
            |
            v
RECONCILIATION ENGINE
            |
            v
LOCAL POSTGRESQL (Source of Truth)
            |
            v
FASTAPI BACKEND + REACT LOCAL DASHBOARD (+ Optional Cloud Sync)
```

## 3. Hard System Invariants (Non-Negotiable Constraints)

These invariants are enforced in code and PostgreSQL constraints—never left to model heuristics:

1. **Single Authority:** Only the `InventoryEngine` writes to `inventory_ledger`. Perception, tracking, counting, and movement modules emit evidence/candidate events only.
2. **No Unsupported Mutations:** A stock mutation (`INBOUND`, `OUTBOUND`, `TRANSFER`, `CORRECTION`) requires a `CONFIRMED` event that passed the Evidence Validation Gate.
3. **Append-Only Ledger:** Rows in `inventory_ledger` are immutable. Corrections append compensating entries referencing `reverses_entry_id` or `corrects_entry_id`.
4. **Exactly-Once Commit:** Every candidate event carries a deterministic `idempotency_key` enforced by a `UNIQUE` database constraint.
5. **Disappearance ≠ Dispatch:** Loss of detection without a validated exit-boundary crossing creates an `UNRESOLVED` record and triggers investigation; it never decrements stock automatically.
6. **Stationary Persistence:** A stationary box produces occupancy heartbeats, never repeated `INBOUND` events.
7. **Cross-Camera Deduplication:** Overlapping observations of the same physical box in the same time window fuse into one box observation / occupancy count.
8. **Preserved Ambiguity:** When two or more identities cannot be separated above the configured confidence margin, candidate associations are stored as `AMBIGUOUS` rather than forcing a permanent identity merge/swap.
9. **Confirmed vs. Observed Separation:** APIs and views always expose `confirmed_qty` (ledger-derived), `observed_qty` (latest fused camera count), and `uncertain_qty` / `open_discrepancies` separately.
10. **Offline Continuity:** No core runtime component may block on external DNS, internet access, or cloud endpoints.

## 4. Decision Rules Matrix

| Situation | Autonomous Action | State / Ledger Effect |
| --- | --- | --- |
| New box enters receiving zone and crosses validated entry boundary | Record inbound event | `CONFIRMED` -> `INBOUND` (+1) |
| Box moves between internal zones via valid path/boundary | Record internal transfer | `CONFIRMED` -> `TRANSFER` (-1 src, +1 dst) |
| Box crosses validated warehouse exit boundary | Record outbound event | `CONFIRMED` -> `OUTBOUND` (-1) |
| Box remains stationary | Maintain occupancy heartbeat | No ledger write |
| Same box appears in multiple overlapping cameras | Fuse observations | Single `box_entity` / count |
| Box temporarily occluded | Preserve track in `OCCLUDED` state | No ledger write |
| Box disappears without exit evidence | Create discrepancy & investigate | `UNRESOLVED` (no stock change) |
| Two identities become ambiguous | Preserve candidate links | `AMBIGUOUS` association recorded |
| Camera goes offline | Mark camera/zone `OFFLINE` or `STALE` | Suppress absence-based events |
| Camera reconnects | Diff fresh snapshot vs stored state | Reconcile or open discrepancy |
| Duplicate event arrives | Reject via `idempotency_key` | No ledger write; audit logged |
| Observed count conflicts with ledger | Generate count discrepancy | `RECONCILIATION` task opened |

## 5. Frozen Technology Stack

| Layer | Selection |
| --- | --- |
| Detection | YOLO26 (NMS-free, FP16 TensorRT primary, ONNX Runtime fallback; YOLO11 benchmark fallback) |
| Segmentation | YOLO26-seg (polygon mask for footprint, overlap, occlusion; YOLO11-seg fallback) |
| Local Tracking | ByteTrack (pluggable tracker interface for DeepSORT / BoT-SORT benchmarking) |
| Video Ingestion | FFmpeg / GStreamer (NVDEC hardware decode preferred) + OpenCV |
| Global Identity | Custom confidence-based multi-camera association engine |
| Counting | Spatial-temporal occupancy fusion (ground-plane projection) |
| Movement | Trajectory smoothing + virtual boundary crossing with hysteresis |
| Backend | Python 3.12 + FastAPI + SQLAlchemy 2 (async) / psycopg 3 |
| Database | PostgreSQL 16+ (standalone, append-only ledger) |
| Cache / Queues | Redis 7 (optional for multi-process event bus & latest-state cache) |
| Frontend | React 19 + TypeScript + Vite |
| Deployment | Docker Compose (local-first, NVIDIA Container Toolkit) |

## 6. Target Repository Layout

```text
camera/
├── README.md
├── db/
│   └── migrations/
│       └── 001_initial_schema.sql
├── docs/
│   └── spec/
│       ├── 00-architecture-v1.md
│       ├── 01-module-interfaces.md
│       ├── 02-database-schema.md
│       ├── 03-algorithms-and-state-machine.md
│       ├── 04-api-contracts.md
│       ├── 05-performance-and-reliability.md
│       └── 06-test-and-acceptance-plan.md
├── config/                    # (implementation) camera, zone, threshold YAML
├── src/
│   └── wh_inv/
│       ├── contracts/         # Shared Pydantic/dataclass models & enums
│       ├── ingestion/         # RTSP readers, frame ring buffers, clock sync
│       ├── perception/        # YOLO11 / YOLO11-seg runners, ROI, homography
│       ├── tracking/          # ByteTrack / BoT-SORT / DeepSORT adapters
│       ├── identity/          # Spatial memory, cross-camera candidate matcher
│       ├── counting/          # Occupancy fusion & cross-camera deduplication
│       ├── movement/          # Virtual boundary crossing & transfer validator
│       ├── inventory/         # State machine, evidence gate, ledger writer
│       ├── uncertainty/       # Discrepancy records & investigation workflows
│       ├── reconciliation/    # Baseline, reconnect, and count-conflict reconciler
│       ├── db/                # Repositories, transactional outbox, retry logic
│       ├── api/               # FastAPI routers, WebSocket broadcasters
│       └── runtime/           # Pipeline supervisor & health monitor
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── replay/                # Deterministic video/observation replay harness
│   └── acceptance/
└── web/                       # React local dashboard
```

## 7. Non-Goals (Out of Scope for v1.0)

- Reading barcode/QR/RFID tags (optional future signal adapter only).
- Inferring exact contents inside sealed opaque containers or behind completely unobservable occlusions.
- Writing back to external ERP/WMS systems as a requirement for operation.
- Cloud-dependent inference or storage.
