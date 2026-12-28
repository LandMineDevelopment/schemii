-- Archive-only disposition. Neither a workspace cascade nor removing a
-- visible job erases the unresolved attempt. No SQL or row data is copied.
CREATE TABLE schemii.bulk_archives (
    job_id text PRIMARY KEY,
    owner_id text NOT NULL,
    workspace_id text NOT NULL,
    archived_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    checkpoint jsonb NOT NULL CHECK (checkpoint->>'status' = 'reconciliation_required')
);
