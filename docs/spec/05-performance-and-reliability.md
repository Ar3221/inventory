# 05 — Performance Budgets & Reliability

## 1. Reference Deployment Envelope (v1.0 Baseline)

- **Cameras:** 8–16 existing RTSP IP cameras @ 1080p, 15 FPS inference rate (camera native may be 25–30 FPS; ingest subsamples cleanly).
- **Compute:** 1× local NVIDIA GPU workstation/server (e.g., RTX 4090 / RTX A5000 / L4, 24 GB VRAM), 16+ CPU cores, 64 GB RAM, NVMe SSD for PostgreSQL & rolling evidence clips.
- **Network:** Local LAN gigabit switch between CCTV NVR/cameras and compute node. Zero internet requirement.

## 2. Per-Stage Latency & Throughput Budgets (p95)

| Pipeline Stage | Target Budget (p95) | Notes |
| --- | --- | --- |
| RTSP Decode (NVDEC / FFmpeg) | `≤ 25 ms` / frame | Hardware decode strongly preferred |
| Frame Sync Buffer Wait | `≤ 120 ms` | Hard cap (`max_wait_ms`) before emitting partial batch |
| YOLO26 + YOLO26-seg Inference | `≤ 35 ms` / batch (8 frames) | FP16 TensorRT, native NMS-free; ONNX Runtime fallback `≤ 90 ms` |
| Homography + ROI + Quality | `≤ 5 ms` / batch | Vectorized NumPy |
| ByteTrack Local Update | `≤ 8 ms` / batch | CPU per-camera tracker instances |
| Global Identity Association | `≤ 15 ms` / batch | Bounded window (`max_assoc_gap_s = 10 s`) |
| Counting + Movement Eval | `≤ 10 ms` / batch | Spatial polygon + segment hysteresis |
| Inventory Engine + PG Commit | `≤ 35 ms` / event | Single ACID transaction with idempotency key |
| **End-to-end Observation -> Ledger** | **`≤ 1.5 s` (incl. `min_dwell_ms`)** | Fast enough for real-time local dashboard |
| Dashboard API Reads (p95) | `≤ 100 ms` | Served from indexed views / Redis cache |

## 3. VRAM & Memory Budgets

| Component | Budget (16 cameras @ 1080p) |
| --- | --- |
| NVDEC decode surfaces + ring buffers | `≤ 4.0 GB` VRAM |
| TensorRT YOLO26 + YOLO26-seg (FP16) | `≤ 3.5 GB` VRAM |
| Optional Re-ID embedding model (on-demand) | `≤ 1.5 GB` VRAM |
| Headroom for batch spikes / fragmentation | `≥ 4.0 GB` VRAM |
| Host RAM (frame refs, queues, PG buffers) | `≤ 32 GB` RAM |

> **Rule:** Never copy raw RGB frames through JSON, Redis, or Python IPC queues. Pass lightweight ring-buffer handles (`image_ref`).

## 4. Backpressure & Drop Policy

- **Bounded queues** at every stage:
  - Ingest ring buffer: latest 3 seconds per camera (overwrite oldest on overflow).
  - Perception batch queue: max depth `4` batches; if full, drop oldest **non-keyframe** batch and increment `perception_batches_dropped_total`.
  - Inventory event queue: **never silently drop**. Spool to local SQLite/file-backed durable WAL outbox if PostgreSQL is temporarily unavailable.

## 5. Resilience & Fault Tolerance

| Failure Scenario | Mitigation | Recovery |
| --- | --- | --- |
| Camera RTSP disconnect | Exponential backoff reconnect (`1s, 2s, 4s ... 30s`); mark camera `OFFLINE`, zone `STALE`/`UNAVAILABLE` | On reconnect, wait `5s` stabilization, run `reconcile_camera_reconnect()` |
| Clock drift between cameras | Periodically compare RTSP timestamps vs host UTC; clamp skew > `500 ms` to host-adjusted timestamp & warn | Flag camera `DEGRADED` if persistent |
| PostgreSQL restart / transient failure | Retry writes (`5` attempts, jittered backoff); buffer committed-candidate events in durable local outbox | Drain outbox in order; `idempotency_key` guarantees zero double-counting |
| Process crash / power loss | Docker `restart: unless-stopped`; Postgres WAL durability (`synchronous_commit = on`) | On startup, restore active `box_entities`, run reconnect reconciliation |
| Disk full (evidence clips) | Ring-buffer retention policy deletes oldest non-pinned clips first; **never** deletes DB files or pinned discrepancy clips | Critical local alert at 85% disk usage |
| Internet unplugged | Zero external runtime calls; local NTP/RTC fallback; local Docker image cache | Continues autonomous operation indefinitely |

## 6. Observability (Local-First)

Expose Prometheus metrics on local `/metrics`:
- `wh_camera_status{camera_id}` (enum gauge)
- `wh_camera_fps{camera_id}`, `wh_decode_latency_ms{camera_id}`
- `wh_inference_latency_ms`, `wh_perception_batches_dropped_total`
- `wh_zone_confirmed_qty{zone_id}`, `wh_zone_observed_qty{zone_id}`
- `wh_events_total{event_type, state}`
- `wh_discrepancies_open{zone_id, discrepancy_type, severity}`
- `wh_db_commit_latency_ms`, `wh_outbox_pending_events`

Structured JSON logs rotate locally (max 500 MB per service, 14 days retention).
