-- Absent queue coordinates identify pre-admission documents. Startup pauses
-- these even if their JSON says queued. Only a new review can enqueue them.
ALTER TABLE schemii.bulk_jobs
    ADD COLUMN placement text,
    ADD COLUMN enqueued_at timestamptz,
    ADD COLUMN state text GENERATED ALWAYS AS (document->>'status') STORED NOT NULL,
    ADD CHECK ((placement IS NULL) = (enqueued_at IS NULL));

CREATE UNIQUE INDEX bulk_active_owner ON schemii.bulk_jobs(owner_id)
    WHERE state IN ('queued', 'running', 'cancelling');
CREATE INDEX bulk_eligible ON schemii.bulk_jobs(placement, enqueued_at, id)
    WHERE state = 'queued' AND enqueued_at IS NOT NULL;

-- Serialize only admission to the shared queue. Lowering this value never
-- cancels accepted work. Running work uses separate execution capacity.
CREATE TABLE schemii.bulk_queue (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    depth integer NOT NULL CHECK (depth BETWEEN 1 AND 100000)
);
INSERT INTO schemii.bulk_queue(depth) VALUES (256);

-- Outlive both job and workspace deletion. No SQL, target details or credentials.
-- A null job closes a lost request before a delayed sender can admit it.
CREATE TABLE schemii.bulk_submissions (
    owner_id text NOT NULL,
    submission_key text NOT NULL,
    workspace_id text NOT NULL,
    request_digest bytea,
    job_id text,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (owner_id, submission_key),
    CHECK ((request_digest IS NULL) = (job_id IS NULL))
);
CREATE INDEX bulk_submission_expiry ON schemii.bulk_submissions(expires_at);
