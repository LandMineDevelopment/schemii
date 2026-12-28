-- Short-lived Stop coordination only. No query, request body, result or target.
CREATE TABLE metadata.query_controls (
    id text PRIMARY KEY,
    actor text NOT NULL,
    action text NOT NULL,
    runtime_id uuid,
    generation uuid,
    requested_at timestamptz,
    observed_at timestamptz,
    finished_at timestamptz,
    outcome text CHECK (outcome IN ('confirmed','completed','unconfirmed')),
    expires_at timestamptz NOT NULL,
    CHECK ((runtime_id IS NULL) = (generation IS NULL)),
    CHECK ((finished_at IS NULL) = (outcome IS NULL)),
    CHECK (observed_at IS NULL OR requested_at IS NOT NULL)
);
CREATE INDEX query_control_expiry ON metadata.query_controls(expires_at);
CREATE INDEX query_control_actor ON metadata.query_controls(actor) WHERE finished_at IS NULL;
CREATE INDEX query_control_runtime ON metadata.query_controls(runtime_id, generation)
    WHERE runtime_id IS NOT NULL AND finished_at IS NULL;
