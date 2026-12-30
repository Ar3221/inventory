-- Autonomous Drum Tilt Detection & Daily Counting System
-- PostgreSQL 16+ Schema Migration (Timezone: Asia/Kolkata)

CREATE TABLE IF NOT EXISTS drum_configuration (
    drum_id                 TEXT PRIMARY KEY,
    camera_id               TEXT NOT NULL,
    display_name            TEXT NOT NULL,
    roi_coordinates         JSONB NOT NULL,      -- Normalized [x1,y1,x2,y2] or pixel polygon
    pivot_coordinates       JSONB NOT NULL,      -- [px, py]
    upright_reference_angle DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    tilt_threshold          DOUBLE PRECISION NOT NULL CHECK (tilt_threshold > 0),
    reset_threshold         DOUBLE PRECISION NOT NULL CHECK (reset_threshold >= 0 AND reset_threshold < tilt_threshold),
    enabled                 BOOLEAN NOT NULL DEFAULT true,
    calibration_version     TEXT NOT NULL,
    metadata                JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS drum_tracking_state (
    drum_id                 TEXT PRIMARY KEY REFERENCES drum_configuration(drum_id),
    current_state           TEXT NOT NULL CHECK (current_state IN (
                                'UPRIGHT', 'TILT_CANDIDATE', 'ROTATING', 'TILTED_CONFIRMED',
                                'RETURNING', 'UPRIGHT_CONFIRMED', 'OCCLUDED', 'UNKNOWN'
                            )),
    current_orientation     DOUBLE PRECISION,
    angular_displacement    DOUBLE PRECISION,
    last_observed_timestamp TIMESTAMPTZ,
    confidence              DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (confidence BETWEEN 0 AND 1),
    active_track_id         TEXT,
    last_confirmed_event_id TEXT,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS drum_tilt_events (
    event_id                      TEXT PRIMARY KEY,     -- Globally unique ID
    idempotency_key               TEXT NOT NULL UNIQUE, -- Guarantees exactly-once counting
    drum_id                       TEXT NOT NULL REFERENCES drum_configuration(drum_id),
    event_date                    DATE NOT NULL,        -- Local date in Asia/Kolkata
    event_start_timestamp         TIMESTAMPTZ NOT NULL,
    event_confirmation_timestamp  TIMESTAMPTZ NOT NULL,
    event_end_timestamp           TIMESTAMPTZ,
    maximum_angular_displacement  DOUBLE PRECISION NOT NULL,
    confidence                    DOUBLE PRECISION NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    evidence_image_path           TEXT,
    evidence_video_path           TEXT,
    calibration_version           TEXT NOT NULL,
    model_version                 TEXT NOT NULL,
    event_status                  TEXT NOT NULL CHECK (event_status IN ('CONFIRMED', 'COMPLETED', 'DISPUTED', 'VOIDED')),
    created_at                    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_drum_events_date_drum ON drum_tilt_events(event_date, drum_id);
CREATE INDEX IF NOT EXISTS idx_drum_events_confirm_ts ON drum_tilt_events(event_confirmation_timestamp DESC);

CREATE TABLE IF NOT EXISTS drum_daily_summary (
    date            DATE PRIMARY KEY,     -- Local date in Asia/Kolkata
    drum_01_count   INT NOT NULL DEFAULT 0 CHECK (drum_01_count >= 0),
    drum_02_count   INT NOT NULL DEFAULT 0 CHECK (drum_02_count >= 0),
    drum_03_count   INT NOT NULL DEFAULT 0 CHECK (drum_03_count >= 0),
    combined_count  INT NOT NULL DEFAULT 0 CHECK (combined_count = drum_01_count + drum_02_count + drum_03_count),
    last_updated    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS camera_health (
    camera_id            TEXT PRIMARY KEY,
    connection_status    TEXT NOT NULL CHECK (connection_status IN ('ONLINE', 'DEGRADED', 'OFFLINE', 'RECONNECTING')),
    last_frame_timestamp TIMESTAMPTZ,
    frame_rate           DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    dropped_frames       BIGINT NOT NULL DEFAULT 0,
    health_status        TEXT NOT NULL CHECK (health_status IN ('HEALTHY', 'STALE', 'UNAVAILABLE')),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id        BIGSERIAL PRIMARY KEY,
    action          TEXT NOT NULL,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_id        TEXT,
    previous_value  JSONB,
    new_value       JSONB,
    reason          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drum_audit_ts ON audit_logs(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_drum_audit_event ON audit_logs(event_id) WHERE event_id IS NOT NULL;
