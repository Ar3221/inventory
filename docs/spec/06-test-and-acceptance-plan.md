# 06 — Test & Acceptance Plan

## 1. Acceptance Matrix (Mapped to v1.0 Requirements)

| # | Acceptance Requirement | Test Scenario | Pass Criterion |
| --- | --- | --- | --- |
| A1 | Does not repeatedly count stationary boxes | Box stays stationary in `zone_recv_01` for 30 min (incl. mild jitter & lighting shift) | `0` duplicate `INBOUND` events; `confirmed_qty` delta = `0` |
| A2 | Does not double-count across cameras | 10 boxes placed in overlap region of 2–3 calibrated cameras | Fused `observed_qty == 10` (±0 on clean visibility); `0` duplicate ledger commits |
| A3 | Correctly handles internal transfers | Box moves `zone_recv_01 -> zone_storage_01` across validated transfer boundary | Single `TRANSFER` event; ledger has `-1` src, `+1` dst; total warehouse qty unchanged |
| A4 | Does not interpret every disappearance as dispatch | Box disappears in mid-zone (no exit crossing) or is occluded for 20 s | `0` `OUTBOUND` events; `DISAPPEARANCE_NO_EXIT` opened after occlusion grace window |
| A5 | Preserves uncertain identities | Two visually identical boxes cross paths behind a brief occluder | Identity marked `AMBIGUOUS` with both candidates saved; `0` forced permanent merges |
| A6 | Continues operating without internet | Block all outbound WAN/DNS traffic during 4-hour replay run | Pipeline, DB, FastAPI, and React dashboard operate at 100% continuity |
| A7 | Survives camera outages & DB retries | Kill 1 camera feed for 60 s; pause PostgreSQL for 15 s during active movements | Zone marked `STALE`/`UNAVAILABLE`; outage gap logged; reconnect reconciles; outbox replays with `0` lost and `0` duplicate ledger rows |
| A8 | Reconstructs why every inventory change occurred | Select any random sample of 100 `inventory_ledger` rows | 100% trace back to `movement_events`, `audit_logs`, rule list, scores, and `evidence_refs` |
| A9 | Distinguishes observed vs confirmed quantities | Induce a 2-box unconfirmed disappearance and query `/zones` | Response explicitly shows `confirmed_qty` unchanged, `observed_qty` lower by 2, `open_discrepancies >= 1` |
| A10 | Measures accuracy vs verified ground truth | Run evaluation suite over annotated multi-camera benchmark clips | Counting MAE/MAPE, MOTA, IDF1, false-dispatch rate, and duplicate rate reported & archived |

## 2. Quantitative Ground-Truth Metrics & Initial Targets

*(Site-finalized during commissioning; below are v1.0 pilot gates.)*

| Metric | Definition | Pilot Target |
| --- | --- | --- |
| **Zone Count MAE** | Mean absolute error between `observed_qty` and manual count | `≤ 0.5 boxes` (clear zones) |
| **Zone Count Accuracy** | Exact-match frame ratio (smoothed `observed_qty == GT`) | `≥ 95%` |
| **False Dispatch Rate** | Spurious `OUTBOUND` ledger commits / total true events | `≤ 0.5%` |
| **Duplicate Event Rate** | Double-counted `INBOUND`/`OUTBOUND`/`TRANSFER` / total | `0.0%` (idempotency enforced) |
| **IDF1 (Local + Global)** | Identity F1 score against annotated box trajectories | `≥ 85%` (non-heavily occluded) |
| **MOTA** | Multi-object tracking accuracy | `≥ 80%` |
| **Audit Completeness** | Ledger rows with full evidence chain & audit log | `100%` |

## 3. Test Pyramid & Replay Harness

### 3.1 Unit Tests (`tests/unit/`)
- Homography projection accuracy & border clipping.
- Virtual boundary crossing hysteresis (jitter rejection, dwell time, direction dot product).
- Composite identity scoring & ambiguity margin rule (`T_confirm`, `T_candidate`, `T_margin`).
- Deterministic `idempotency_key` generation & duplicate rejection.
- Evidence Validation Gate truth table (every rule pass/fail combination).

### 3.2 Integration Tests (`tests/integration/`)
- Run against real PostgreSQL 16 (migration `001_initial_schema.sql`).
- Verify `trg_inventory_ledger_immutable` rejects `UPDATE` and `DELETE` on `inventory_ledger` and `audit_logs`.
- Verify concurrent duplicate `MovementCandidate` submissions commit exactly once.
- Verify `TRANSFER` atomically writes both `-1` and `+1` legs sharing one `event_id`.
- Verify `v_zone_status_summary` keeps `confirmed_qty` and `observed_qty` distinct.
- Verify FastAPI endpoints and WebSocket message envelopes.

### 3.3 Deterministic Replay Harness (`tests/replay/`)
- Feeds recorded multi-camera RTSP clips **or** serialized `Observation` JSONL streams through the real `Tracking -> Identity -> Counting -> Movement -> InventoryEngine -> Reconciliation` pipeline with simulated clock control.
- Enables repeatable regression testing whenever model weights, thresholds, or tracker algorithms (ByteTrack vs. DeepSORT vs. BoT-SORT) change.

### 3.4 Fault-Injection Tests (`tests/acceptance/`)
- Drop single camera mid-transfer and verify suppression of false disappearance alerts.
- Reconnect camera with mismatched box count and verify `COUNT_MISMATCH` opened (no silent stock edit).
- Inject PostgreSQL connection failures during bursts of movements and verify durable outbox drains cleanly with zero duplicates.
- Disable network/DNS and assert zero external sockets opened.

## 4. Implementation Readiness Checklist

Before moving from specification to coding Phase 1:
- [x] Architecture v1.0 frozen (`00-architecture-v1.md`)
- [x] Module interfaces & data contracts defined (`01-module-interfaces.md`)
- [x] PostgreSQL schema & executable DDL written (`02-database-schema.md`, `001_initial_schema.sql`)
- [x] Algorithms, thresholds & state machine specified (`03-algorithms-and-state-machine.md`)
- [x] FastAPI & WebSocket contracts defined (`04-api-contracts.md`)
- [x] Performance, VRAM & fault-tolerance budgets set (`05-performance-and-reliability.md`)
- [x] Acceptance test matrix & ground-truth metrics defined (`06-test-and-acceptance-plan.md`)
