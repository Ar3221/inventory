-- Standalone Autonomous Warehouse Inventory System
-- PostgreSQL 16+ Initial Schema Migration (Architecture v1.0)
-- Policy: Autonomous with uncertainty protection

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- 1. Enum Types
-- ---------------------------------------------------------------------------

CREATE TYPE camera_status AS ENUM (
    'ONLINE', 'DEGRADED', 'OFFLINE', 'RECONNECTING', 'MAINTENANCE'
);

CREATE TYPE zone_health AS ENUM (
    'HEALTHY', 'STALE', 'UNAVAILABLE', 'UNOBSERVABLE'
);

CREATE TYPE zone_type AS ENUM (
    'RECEIVING', 'STORAGE', 'STAGING', 'DISPATCH', 'TRANSIT', 'EXCLUDED'
);

CREATE TYPE boundary_type AS ENUM (
    'ENTRY', 'EXIT', 'TRANSFER'
);

CREATE TYPE track_state AS ENUM (
    'TENTATIVE', 'ACTIVE', 'OCCLUDED', 'LOST', 'EXITED'
);

CREATE TYPE association_status AS ENUM (
    'CONFIRMED', 'CANDIDATE', 'AMBIGUOUS', 'SPLIT', 'MERGED', 'REJECTED'
);

CREATE TYPE event_type AS ENUM (
    'INBOUND', 'OUTBOUND', 'TRANSFER', 'BASELINE', 'CORRECTION', 'COUNT_SNAPSHOT'
);

CREATE TYPE event_state AS ENUM (
    'DETECTED',
    'VALIDATING',
    'CONFIRMED',
    'COMMITTED',
    'UNRESOLVED',
    'INVESTIGATING',
    'RESOLVED_COMMITTED',
    'STILL_UNCLEAR',
    'REJECTED_DUPLICATE',
    'REJECTED_INVALID'
);

CREATE TYPE discrepancy_type AS ENUM (
    'DISAPPEARANCE_NO_EXIT',
    'APPEARANCE_NO_ENTRY',
    'IDENTITY_AMBIGUITY',
    'COUNT_MISMATCH',
    'CAMERA_OUTAGE_GAP',
    'UNEXPECTED_PATH',
    'LOW_CONFIDENCE_CROSSING'
);

CREATE TYPE discrepancy_status AS ENUM (
    'OPEN', 'INVESTIGATING', 'RESOLVED_COMMITTED', 'RESOLVED_NO_CHANGE', 'STILL_UNCLEAR', 'DISMISSED'
);

CREATE TYPE box_status AS ENUM (
    'PRESENT', 'IN_TRANSIT', 'OCCLUDED', 'EXITED', 'MISSING_UNRESOLVED'
);

-- ---------------------------------------------------------------------------
-- 2. Spatial & Camera Topology
-- ---------------------------------------------------------------------------

CREATE TABLE cameras (
    camera_id           TEXT PRIMARY KEY,
    display_name        TEXT NOT NULL,
    stream_uri_env_key  TEXT NOT NULL,                -- Env/secret ref, avoid plaintext creds
    resolution_w        INT  NOT NULL CHECK (resolution_w > 0),
    resolution_h        INT  NOT NULL CHECK (resolution_h > 0),
    target_fps          NUMERIC(5,2) NOT NULL DEFAULT 15.0 CHECK (target_fps > 0),
    homography_matrix   JSONB,                        -- 3x3 image->floor plane matrix
    intrinsics          JSONB,                        -- Optional distortion/focal params
    status              camera_status NOT NULL DEFAULT 'OFFLINE',
    last_frame_at       TIMESTAMPTZ,
    last_health_check   TIMESTAMPTZ,
    avg_decode_ms       NUMERIC(8,2),
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE zones (
    zone_id             TEXT PRIMARY KEY,
    display_name        TEXT NOT NULL,
    zone_type           zone_type NOT NULL,
    floor_polygon_m     JSONB NOT NULL,               -- [[x,y], ...] in warehouse meters
    adjacent_zone_ids   TEXT[] NOT NULL DEFAULT '{}', -- Valid internal transfer neighbors
    coverage_ratio      NUMERIC(4,3) NOT NULL DEFAULT 1.0 CHECK (coverage_ratio BETWEEN 0 AND 1),
    health              zone_health NOT NULL DEFAULT 'UNAVAILABLE',
    min_baseline_conf   NUMERIC(4,3) NOT NULL DEFAULT 0.80 CHECK (min_baseline_conf BETWEEN 0 AND 1),
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE camera_zones (
    camera_id           TEXT NOT NULL REFERENCES cameras(camera_id) ON DELETE CASCADE,
    zone_id             TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
    roi_polygon_px      JSONB NOT NULL,               -- [[x,y], ...] in image pixels
    observability_w     NUMERIC(4,3) NOT NULL DEFAULT 1.0 CHECK (observability_w BETWEEN 0 AND 1),
    is_primary          BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (camera_id, zone_id)
);

CREATE TABLE virtual_boundaries (
    boundary_id         TEXT PRIMARY KEY,
    display_name        TEXT NOT NULL,
    boundary_type       boundary_type NOT NULL,
    from_zone_id        TEXT REFERENCES zones(zone_id), -- NULL for ENTRY
    to_zone_id          TEXT REFERENCES zones(zone_id), -- NULL for EXIT
    segment_floor_m     JSONB NOT NULL,                 -- [[x1,y1],[x2,y2]]
    direction_vector    JSONB NOT NULL,                 -- [dx,dy] unit normal for valid crossing
    hysteresis_m        NUMERIC(5,3) NOT NULL DEFAULT 0.35 CHECK (hysteresis_m > 0),
    min_dwell_ms        INT NOT NULL DEFAULT 500 CHECK (min_dwell_ms >= 0),
    min_evidence_score  NUMERIC(4,3) NOT NULL DEFAULT 0.78 CHECK (min_evidence_score BETWEEN 0 AND 1),
    camera_ids          TEXT[] NOT NULL DEFAULT '{}',
    active              BOOLEAN NOT NULL DEFAULT true,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (boundary_type = 'ENTRY'    AND from_zone_id IS NULL AND to_zone_id IS NOT NULL) OR
        (boundary_type = 'EXIT'     AND from_zone_id IS NOT NULL AND to_zone_id IS NULL) OR
        (boundary_type = 'TRANSFER' AND from_zone_id IS NOT NULL AND to_zone_id IS NOT NULL)
    )
);

-- ---------------------------------------------------------------------------
-- 3. Tracking, Global Identity & Visual Evidence
-- ---------------------------------------------------------------------------

CREATE TABLE box_entities (
    box_entity_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    class_name          TEXT NOT NULL DEFAULT 'box',
    status              box_status NOT NULL DEFAULT 'PRESENT',
    current_zone_id     TEXT REFERENCES zones(zone_id),
    last_world_x_m      NUMERIC(9,3),
    last_world_y_m      NUMERIC(9,3),
    identity_confidence NUMERIC(4,3) NOT NULL CHECK (identity_confidence BETWEEN 0 AND 1),
    first_seen_at       TIMESTAMPTZ NOT NULL,
    last_seen_at        TIMESTAMPTZ NOT NULL,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_box_entities_zone_status ON box_entities(current_zone_id, status);
CREATE INDEX idx_box_entities_last_seen   ON box_entities(last_seen_at DESC);

CREATE TABLE tracking_sessions (
    session_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    camera_id           TEXT NOT NULL REFERENCES cameras(camera_id),
    local_track_id      INT  NOT NULL,
    box_entity_id       UUID REFERENCES box_entities(box_entity_id),
    state               track_state NOT NULL DEFAULT 'TENTATIVE',
    first_seen_at       TIMESTAMPTZ NOT NULL,
    last_seen_at        TIMESTAMPTZ NOT NULL,
    total_frames        INT NOT NULL DEFAULT 1 CHECK (total_frames > 0),
    missed_frames       INT NOT NULL DEFAULT 0 CHECK (missed_frames >= 0),
    is_stationary       BOOLEAN NOT NULL DEFAULT false,
    exit_boundary_id    TEXT REFERENCES virtual_boundaries(boundary_id),
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX idx_tracking_sessions_cam_local ON tracking_sessions(camera_id, local_track_id, last_seen_at DESC);
CREATE INDEX idx_tracking_sessions_entity    ON tracking_sessions(box_entity_id) WHERE box_entity_id IS NOT NULL;
CREATE INDEX idx_tracking_sessions_state     ON tracking_sessions(state, last_seen_at DESC);

CREATE TABLE observations (
    observation_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id          UUID NOT NULL REFERENCES tracking_sessions(session_id),
    camera_id           TEXT NOT NULL REFERENCES cameras(camera_id),
    frame_seq           BIGINT NOT NULL,
    observed_at         TIMESTAMPTZ NOT NULL,
    zone_ids            TEXT[] NOT NULL DEFAULT '{}',
    confidence          NUMERIC(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    bbox_xyxy           NUMERIC(9,2)[] NOT NULL CHECK (array_length(bbox_xyxy, 1) = 4),
    world_x_m           NUMERIC(9,3),
    world_y_m           NUMERIC(9,3),
    occlusion_ratio     NUMERIC(4,3) NOT NULL DEFAULT 0 CHECK (occlusion_ratio BETWEEN 0 AND 1),
    quality_score       NUMERIC(4,3) NOT NULL CHECK (quality_score BETWEEN 0 AND 1),
    evidence_clip_ref   TEXT,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX idx_observations_session_ts ON observations(session_id, observed_at DESC);
CREATE INDEX idx_observations_observed_brin ON observations USING brin (observed_at);

CREATE TABLE identity_history (
    history_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id          UUID NOT NULL REFERENCES tracking_sessions(session_id),
    previous_box_id     UUID REFERENCES box_entities(box_entity_id),
    assigned_box_id     UUID REFERENCES box_entities(box_entity_id),
    status              association_status NOT NULL,
    confidence          NUMERIC(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    margin_to_runner_up NUMERIC(4,3),
    candidates_json     JSONB NOT NULL DEFAULT '[]'::jsonb, -- Full ranked candidate list
    reason              TEXT NOT NULL,
    recorded_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_identity_history_session ON identity_history(session_id, recorded_at DESC);
CREATE INDEX idx_identity_history_status  ON identity_history(status) WHERE status IN ('AMBIGUOUS', 'CANDIDATE');

-- ---------------------------------------------------------------------------
-- 4. Baseline, Snapshots & Autonomous Events
-- ---------------------------------------------------------------------------

CREATE TABLE baseline_runs (
    baseline_run_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    started_at          TIMESTAMPTZ NOT NULL,
    completed_at        TIMESTAMPTZ,
    status              TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')),
    zone_results        JSONB NOT NULL DEFAULT '{}'::jsonb, -- {zone_id: {qty, conf, coverage, notes}}
    unobservable_notes  TEXT,
    created_by          TEXT NOT NULL DEFAULT 'SYSTEM'
);

CREATE TABLE inventory_snapshots (
    snapshot_id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    zone_id             TEXT NOT NULL REFERENCES zones(zone_id),
    captured_at         TIMESTAMPTZ NOT NULL,
    zone_health         zone_health NOT NULL,
    observed_qty        INT NOT NULL CHECK (observed_qty >= 0),
    unassociated_count  INT NOT NULL DEFAULT 0 CHECK (unassociated_count >= 0),
    occluded_count      INT NOT NULL DEFAULT 0 CHECK (occluded_count >= 0),
    contributing_cams   TEXT[] NOT NULL DEFAULT '{}',
    missing_cams        TEXT[] NOT NULL DEFAULT '{}',
    confidence          NUMERIC(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    coverage_ratio      NUMERIC(4,3) NOT NULL CHECK (coverage_ratio BETWEEN 0 AND 1),
    box_ids_json        JSONB NOT NULL DEFAULT '[]'::jsonb
);

CREATE INDEX idx_snapshots_zone_ts ON inventory_snapshots(zone_id, captured_at DESC);

CREATE TABLE movement_events (
    event_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    idempotency_key     TEXT NOT NULL UNIQUE,
    event_type          event_type NOT NULL,
    state               event_state NOT NULL DEFAULT 'DETECTED',
    detected_at         TIMESTAMPTZ NOT NULL,
    decided_at          TIMESTAMPTZ,
    box_entity_id       UUID REFERENCES box_entities(box_entity_id),
    session_ids         UUID[] NOT NULL DEFAULT '{}',
    source_zone_id      TEXT REFERENCES zones(zone_id),
    destination_zone_id TEXT REFERENCES zones(zone_id),
    boundary_id         TEXT REFERENCES virtual_boundaries(boundary_id),
    quantity            INT NOT NULL DEFAULT 1 CHECK (quantity > 0),
    evidence_score      NUMERIC(4,3) NOT NULL CHECK (evidence_score BETWEEN 0 AND 1),
    rules_passed        TEXT[] NOT NULL DEFAULT '{}',
    rules_failed        TEXT[] NOT NULL DEFAULT '{}',
    evidence_refs       JSONB NOT NULL DEFAULT '[]'::jsonb,
    camera_ids          TEXT[] NOT NULL DEFAULT '{}',
    rationale           TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_movement_events_state_ts ON movement_events(state, detected_at DESC);
CREATE INDEX idx_movement_events_entity   ON movement_events(box_entity_id) WHERE box_entity_id IS NOT NULL;
CREATE INDEX idx_movement_events_src_dst  ON movement_events(source_zone_id, destination_zone_id, detected_at DESC);

-- ---------------------------------------------------------------------------
-- 5. Append-Only Inventory Ledger
-- ---------------------------------------------------------------------------

CREATE TABLE inventory_ledger (
    entry_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    entry_seq           BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    idempotency_key     TEXT NOT NULL UNIQUE,
    event_id            UUID NOT NULL REFERENCES movement_events(event_id),
    baseline_run_id     UUID REFERENCES baseline_runs(baseline_run_id),
    zone_id             TEXT NOT NULL REFERENCES zones(zone_id),
    event_type          event_type NOT NULL,
    delta_qty           INT NOT NULL CHECK (delta_qty <> 0 OR event_type = 'BASELINE'),
    box_entity_id       UUID REFERENCES box_entities(box_entity_id),
    corrects_entry_id   UUID REFERENCES inventory_ledger(entry_id),
    reverses_entry_id   UUID REFERENCES inventory_ledger(entry_id),
    evidence_score      NUMERIC(4,3) NOT NULL CHECK (evidence_score BETWEEN 0 AND 1),
    rationale           TEXT NOT NULL,
    committed_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_ledger_zone_seq  ON inventory_ledger(zone_id, entry_seq DESC);
CREATE INDEX idx_ledger_event     ON inventory_ledger(event_id);
CREATE INDEX idx_ledger_entity    ON inventory_ledger(box_entity_id) WHERE box_entity_id IS NOT NULL;

-- Immutability guard: inventory_ledger is strictly append-only
CREATE OR REPLACE FUNCTION forbid_row_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Table % is append-only; % is not allowed', TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_inventory_ledger_immutable
    BEFORE UPDATE OR DELETE ON inventory_ledger
    FOR EACH ROW EXECUTE FUNCTION forbid_row_mutation();

-- ---------------------------------------------------------------------------
-- 6. Uncertainty, Reconciliation & Audit Logs
-- ---------------------------------------------------------------------------

CREATE TABLE uncertainty_records (
    discrepancy_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    discrepancy_type    discrepancy_type NOT NULL,
    status              discrepancy_status NOT NULL DEFAULT 'OPEN',
    severity            TEXT NOT NULL CHECK (severity IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')),
    zone_id             TEXT REFERENCES zones(zone_id),
    box_entity_id       UUID REFERENCES box_entities(box_entity_id),
    event_id            UUID REFERENCES movement_events(event_id),
    expected_qty        INT,
    observed_qty        INT,
    summary             TEXT NOT NULL,
    investigation_notes JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_refs       JSONB NOT NULL DEFAULT '[]'::jsonb,
    opened_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at         TIMESTAMPTZ,
    resolution_event_id UUID REFERENCES movement_events(event_id)
);

CREATE INDEX idx_uncertainty_open_zone ON uncertainty_records(zone_id, status, opened_at DESC)
    WHERE status IN ('OPEN', 'INVESTIGATING', 'STILL_UNCLEAR');

CREATE TABLE reconciliation_runs (
    reconciliation_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    trigger_type        TEXT NOT NULL CHECK (trigger_type IN ('CAMERA_RECONNECT', 'COUNT_CONFLICT', 'PERIODIC', 'MANUAL')),
    camera_id           TEXT REFERENCES cameras(camera_id),
    zone_id             TEXT REFERENCES zones(zone_id),
    started_at          TIMESTAMPTZ NOT NULL,
    completed_at        TIMESTAMPTZ,
    outcome             TEXT NOT NULL CHECK (outcome IN ('CLEAN', 'DISCREPANCY_OPENED', 'AUTO_RESOLVED', 'FAILED')),
    details             JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE audit_logs (
    audit_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    actor               TEXT NOT NULL DEFAULT 'SYSTEM',
    action              TEXT NOT NULL,                -- e.g., COMMIT_EVENT, REJECT_DUPLICATE, OPEN_DISCREPANCY
    entity_type         TEXT NOT NULL,                -- e.g., movement_event, ledger_entry, discrepancy
    entity_id           TEXT NOT NULL,
    event_id            UUID REFERENCES movement_events(event_id),
    decision_payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence_refs       JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_audit_logs_entity ON audit_logs(entity_type, entity_id, created_at DESC);
CREATE INDEX idx_audit_logs_brin   ON audit_logs USING brin (created_at);

CREATE TRIGGER trg_audit_logs_immutable
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION forbid_row_mutation();

-- ---------------------------------------------------------------------------
-- 7. Read Views (Confirmed vs. Observed Separation)
-- ---------------------------------------------------------------------------

CREATE VIEW v_zone_confirmed_inventory AS
SELECT
    z.zone_id,
    z.display_name,
    z.zone_type,
    COALESCE(SUM(l.delta_qty), 0)::INT AS confirmed_qty,
    MAX(l.committed_at) AS last_ledger_at
FROM zones z
LEFT JOIN inventory_ledger l ON l.zone_id = z.zone_id
GROUP BY z.zone_id, z.display_name, z.zone_type;

CREATE VIEW v_zone_status_summary AS
WITH latest_snap AS (
    SELECT DISTINCT ON (zone_id)
        zone_id, captured_at, observed_qty, unassociated_count, occluded_count,
        confidence, coverage_ratio, missing_cams, zone_health
    FROM inventory_snapshots
    ORDER BY zone_id, captured_at DESC
),
open_disc AS (
    SELECT
        zone_id,
        COUNT(*)::INT AS open_discrepancies,
        COUNT(*) FILTER (WHERE severity IN ('HIGH', 'CRITICAL'))::INT AS critical_discrepancies
    FROM uncertainty_records
    WHERE status IN ('OPEN', 'INVESTIGATING', 'STILL_UNCLEAR')
    GROUP BY zone_id
)
SELECT
    c.zone_id,
    c.display_name,
    c.zone_type,
    c.confirmed_qty,
    s.observed_qty,
    (s.observed_qty - c.confirmed_qty) AS observation_delta,
    s.confidence AS observed_confidence,
    s.coverage_ratio,
    COALESCE(s.zone_health, z.health) AS zone_health,
    COALESCE(d.open_discrepancies, 0) AS open_discrepancies,
    COALESCE(d.critical_discrepancies, 0) AS critical_discrepancies,
    c.last_ledger_at,
    s.captured_at AS last_snapshot_at
FROM v_zone_confirmed_inventory c
JOIN zones z ON z.zone_id = c.zone_id
LEFT JOIN latest_snap s ON s.zone_id = c.zone_id
LEFT JOIN open_disc d ON d.zone_id = c.zone_id;
