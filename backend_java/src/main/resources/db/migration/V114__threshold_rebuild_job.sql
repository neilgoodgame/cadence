-- The athlete-wide threshold-ledger/TSS rebuild a merge triggers, run as a job after the merge
-- commits instead of inside the merge request. On an activity months old it reads every later
-- activity's stream and can take minutes - longer than CloudFront's 120s origin timeout, so the
-- merge saved but the client saw a 504. The frontend polls this row for progress.
-- Mirrors backend's athletes/models.py ThresholdRebuildJob.
CREATE TABLE threshold_rebuild_job (
    id              VARCHAR(40)  PRIMARY KEY,
    athlete_id      VARCHAR(40)  NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    -- The merge target the rebuild was queued for. SET NULL: the job stays a valid record of
    -- the rebuild if the activity is later deleted.
    activity_id     VARCHAR(40)  REFERENCES activity (id) ON DELETE SET NULL,
    fields          JSONB        NOT NULL,
    from_date       DATE         NOT NULL,
    status          VARCHAR(12)  NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    -- Which step is running: a threshold field's ledger, then 'tss'. Null until started.
    phase           VARCHAR(20)  CHECK (phase IN ('ftp', 'critical_run_power', 'threshold_pace', 'tss')),
    processed_items INTEGER      NOT NULL DEFAULT 0,
    total_items     INTEGER,
    error_message   VARCHAR(500) NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ
);

CREATE INDEX threshold_rebuild_job_athlete_idx ON threshold_rebuild_job (athlete_id, created_at);
CREATE INDEX threshold_rebuild_job_unfinished_idx ON threshold_rebuild_job (status)
    WHERE status IN ('queued', 'processing');
