# 02 — Database Schema (PostgreSQL 16+)

The executable DDL lives in [001_initial_schema.sql](../../db/migrations/001_initial_schema.sql).

## 1. Design Principles

1. **Standalone Ownership:** No foreign keys or sync requirements pointing to external ERP/WMS tables.
2. **Append-Only Ledger:** `inventory_ledger` blocks `UPDATE` and `DELETE` via PostgreSQL triggers. Every correction creates a new row with `corrects_entry_id` or `reverses_entry_id`.
3. **Exactly-Once Semantics:** `movement_events.idempotency_key` and `inventory_ledger.idempotency_key` enforce `UNIQUE` constraints so retries and duplicate observations cannot double-count.
4. **Confirmed vs. Observed Separation:** Views compute `confirmed_qty` strictly from `inventory_ledger`, while `observed_qty` comes from the latest `inventory_snapshots`, and open uncertainty comes from `uncertainty_records`.
5. **Full Auditability:** Every state transition and inventory decision links back to `evidence_refs` (observation IDs, snapshot IDs, clip paths) and writes an immutable row in `audit_logs`.

## 2. Table Overview

| Table | Purpose | Retention Policy |
| --- | --- | --- |
| `cameras` | Camera config, RTSP URI ref (secret env key, not plaintext creds), homography calibration, health | Permanent |
| `zones` | Warehouse spatial polygons, zone type, expected connectivity, coverage ratio | Permanent |
| `camera_zones` | Many-to-many mapping of cameras to zones + ROI polygon & observability weight | Permanent |
| `virtual_boundaries` | Entry/exit/transfer line segments with allowed direction vectors & validation thresholds | Permanent |
| `box_entities` | Persistent global box identities where established (confidence, last known zone, status) | Permanent |
| `tracking_sessions` | Local per-camera ByteTrack lifecycles linked to global entities | 90 days (archivable) |
| `observations` | Timestamped visual evidence (world point, bbox, quality, occlusion, optional clip ref) | 30 days hot, partition monthly |
| `identity_history` | All identity associations, ambiguous candidate sets, splits, merges, corrections | Permanent |
| `movement_events` | Candidate & validated inventory events with state machine status + `idempotency_key` | Permanent |
| `inventory_ledger` | **Append-only** immutable stock mutations (`delta_qty`, zone, event link, hash/key) | Permanent |
| `inventory_snapshots` | Periodic & reconnect zone occupancy snapshots (`observed_qty`, confidence, missing cams) | 90 days hot |
| `baseline_runs` | Initial commissioning scan runs, coverage report, baseline confidence | Permanent |
| `uncertainty_records` | Open & resolved discrepancies (`DISAPPEARANCE_NO_EXIT`, `COUNT_MISMATCH`, etc.) | Permanent |
| `reconciliation_runs` | Autonomous reconciliation attempts (reconnect, count conflict, periodic) | Permanent |
| `audit_logs` | **Append-only** immutable decision log for every inventory-changing or rejected decision | Permanent |

## 3. Core Integrity Views

- `v_zone_confirmed_inventory`: `SUM(delta_qty)` from `inventory_ledger` grouped by `zone_id`.
- `v_zone_status_summary`: Joins `zones`, `v_zone_confirmed_inventory`, latest `inventory_snapshots` (`observed_qty`, `confidence`, `zone_health`), and open `uncertainty_records` counts. Never merges confirmed and observed into a single ambiguous number.

## 4. Partitioning & Indexing Guidance

- Partition `observations` by range on `observed_at` (monthly) once deployment exceeds ~5M rows/month.
- Use `BRIN` indexes on high-volume append-only timestamp columns (`observations.observed_at`, `audit_logs.created_at`) in addition to targeted B-tree indexes for lookup keys.
- Run `VACUUM ANALYZE` schedules tuned for append-heavy tables; never `TRUNCATE` `inventory_ledger` or `audit_logs` in production.

## 5. Transaction Rules for `InventoryEngine`

Commits MUST execute in a single database transaction (`READ COMMITTED` or `SERIALIZABLE` for correction paths):

1. Insert or transition `movement_events` row guarded by `idempotency_key`.
   - On unique conflict with an already `COMMITTED` row: rollback mutation path, insert `REJECTED_DUPLICATE` audit log, return duplicate result.
2. Insert row(s) into `inventory_ledger`:
   - `INBOUND`: 1 row (`+qty` to `destination_zone_id`)
   - `OUTBOUND`: 1 row (`-qty` from `source_zone_id`)
   - `TRANSFER`: 2 rows sharing the same `event_id` (`-qty` from `source_zone_id`, `+qty` to `destination_zone_id`)
   - `BASELINE`: 1 row (`+qty` to `zone_id`, referencing `baseline_run_id`)
   - `CORRECTION`: 1 row (`delta_qty` referencing `corrects_entry_id`)
3. Update `box_entities.current_zone_id` / `status` (if `box_entity_id` is confirmed).
4. Append row to `audit_logs` capturing rule checks, scores, and `evidence_refs`.
5. Commit atomically.

## 6. Backup & Recovery

- Local PostgreSQL runs continuous WAL archiving or scheduled `pg_dump` snapshots to local secondary storage.
- Optional cloud backup ships encrypted WAL/dumps asynchronously without affecting core availability.
