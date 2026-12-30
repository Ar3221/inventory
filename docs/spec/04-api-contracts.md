# 04 — API Contracts (FastAPI + WebSocket)

## 1. Conventions

- **Base URL:** `/api/v1`
- **Content-Type:** `application/json`
- **Timestamps:** ISO-8601 UTC (`2026-12-29T09:21:23Z`)
- **Pagination:** Cursor or `limit` (default `50`, max `500`) + `offset`.
- **Auth (Local-First):** Local JWT/API-key auth (HS256 signed with local env secret) for mutating endpoints (config, manual baseline, corrections, discrepancy resolution). Read-only LAN access configurable for dashboard displays. No external IdP required.

### Standard Error Envelope

```json
{
  "error": {
    "code": "DUPLICATE_EVENT",
    "message": "Event with this idempotency key was already committed.",
    "details": { "idempotency_key": "..." },
    "request_id": "req_01J..."
  }
}
```

## 2. Endpoint Summary

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness/readiness (DB, GPU, cameras, offline status) |
| `GET` | `/cameras` | List cameras with health, FPS, decode latency |
| `GET` | `/cameras/{camera_id}` | Camera details + calibration & covering zones |
| `PATCH` | `/cameras/{camera_id}` | Update camera calibration/metadata/maintenance state |
| `GET` | `/zones` | List all zones with `confirmed_qty`, `observed_qty`, health, open discrepancies |
| `GET` | `/zones/{zone_id}` | Detailed zone state including latest snapshot & active boxes |
| `GET` | `/boxes` | Query tracked `box_entities` (filter: `zone_id`, `status`, `min_confidence`) |
| `GET` | `/boxes/{box_entity_id}` | Box detail + tracking sessions, identity history, movements |
| `GET` | `/events` | Query `movement_events` (filter: `state`, `event_type`, `zone_id`, `from`, `to`) |
| `GET` | `/events/{event_id}` | Full event record, passed/failed rules, evidence refs |
| `GET` | `/ledger` | Query append-only `inventory_ledger` entries |
| `POST` | `/ledger/corrections` | Append a compensating `CORRECTION` entry (operator override w/ rationale) |
| `POST` | `/baseline/runs` | Trigger autonomous baseline commissioning scan |
| `GET` | `/baseline/runs/{baseline_run_id}` | Baseline scan report with per-zone confidence & blind spots |
| `GET` | `/discrepancies` | List `uncertainty_records` (filter: `status`, `severity`, `zone_id`) |
| `GET` | `/discrepancies/{discrepancy_id}` | Discrepancy detail, investigation timeline, evidence refs |
| `POST` | `/discrepancies/{discrepancy_id}/resolve` | Record operator-assisted resolution (optional ledger correction) |
| `POST` | `/reconciliation/runs` | Trigger on-demand zone reconciliation |
| `GET` | `/audit-logs` | Query immutable `audit_logs` for decision reconstruction |
| `WS` | `/ws/live` | Real-time stream of zone counts, events, discrepancies, camera health |

## 3. Key Payload Schemas

### 3.1 `GET /api/v1/zones` (Response)
Always separates `confirmed_qty` from `observed_qty`.

```json
{
  "items": [
    {
      "zone_id": "zone_recv_01",
      "display_name": "Receiving Bay 1",
      "zone_type": "RECEIVING",
      "zone_health": "HEALTHY",
      "confirmed_qty": 42,
      "observed_qty": 43,
      "observation_delta": 1,
      "observed_confidence": 0.91,
      "coverage_ratio": 0.96,
      "open_discrepancies": 1,
      "critical_discrepancies": 0,
      "last_ledger_at": "2026-12-29T09:18:10Z",
      "last_snapshot_at": "2026-12-29T09:21:20Z"
    }
  ],
  "total": 1
}
```

### 3.2 `GET /api/v1/events/{event_id}` (Response)

```json
{
  "event_id": "8e1f0d90-7c4d-4d6f-9c2d-0f4e8e4a1122",
  "idempotency_key": "a3f9...",
  "event_type": "OUTBOUND",
  "state": "COMMITTED",
  "detected_at": "2026-12-29T09:15:02Z",
  "decided_at": "2026-12-29T09:15:04Z",
  "box_entity_id": "19e2c112-8b0a-4a62-9758-6e89df0b3301",
  "source_zone_id": "zone_dispatch_01",
  "destination_zone_id": null,
  "boundary_id": "bnd_exit_dock_1",
  "quantity": 1,
  "evidence_score": 0.91,
  "rules_passed": [
    "IDEMPOTENCY_UNIQUE",
    "EVIDENCE_SCORE_OK",
    "EXIT_CROSSING_VALIDATED",
    "NO_CONFLICTING_ACTIVE_TRACK"
  ],
  "rules_failed": [],
  "evidence_refs": [
    "obs:7c1d...",
    "snap:91aa...",
    "clip:cam_04/2026-12-29/09-15-00.mp4"
  ],
  "camera_ids": ["cam_04", "cam_05"],
  "rationale": "Confirmed outbound crossing at bnd_exit_dock_1 with dual-camera agreement."
}
```

### 3.3 `POST /api/v1/ledger/corrections` (Request)

```json
{
  "corrects_entry_id": "5b1c...",
  "zone_id": "zone_storage_02",
  "delta_qty": -1,
  "reason_code": "PHYSICAL_AUDIT_ADJUSTMENT",
  "rationale": "Verified hidden crate removed behind rack B3 during optional audit.",
  "evidence_refs": ["audit_note:2026-12-29-B3"]
}
```

Returns `201 Created` with the new append-only `ledger_entry` and corresponding `audit_id`.

### 3.4 `POST /api/v1/baseline/runs` (Request & Response)

```json
// Request
{
  "zone_ids": null,
  "scan_duration_s": 30,
  "auto_commit_eligible": true
}

// Response (202 Accepted)
{
  "baseline_run_id": "2c8d...",
  "status": "RUNNING",
  "started_at": "2026-12-29T09:20:00Z"
}
```

### 3.5 WebSocket `/api/v1/ws/live` Message Envelope

```json
{
  "type": "ZONE_SNAPSHOT" | "MOVEMENT_EVENT" | "DISCREPANCY_OPENED" | "CAMERA_STATUS" | "HEARTBEAT",
  "ts": "2026-12-29T09:21:23Z",
  "payload": { }
}
```

Clients can send a subscription filter frame:
```json
{ "subscribe": ["ZONE_SNAPSHOT", "MOVEMENT_EVENT", "DISCREPANCY_OPENED", "CAMERA_STATUS"] }
```

## 4. Idempotency & HTTP Status Codes

- `200 OK` / `201 Created` / `202 Accepted` for normal operations.
- `400 Bad Request` for malformed geometry/zone inputs.
- `404 Not Found` for unknown IDs.
- `409 Conflict` for duplicate `idempotency_key` on manual submissions or invalid state transition.
- `422 Unprocessable Entity` for Pydantic validation errors.
- `503 Service Unavailable` when PostgreSQL is unreachable (pipeline buffers locally via outbox; read API reports degraded status).
