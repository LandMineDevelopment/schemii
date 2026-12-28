-- Expiry prevents further publication. It cannot release a permit or
-- demonstrate that a target transaction rolled back.
CREATE TABLE schemii.bulk_claims (
    job_id text PRIMARY KEY REFERENCES schemii.bulk_jobs ON DELETE RESTRICT,
    attempt uuid UNIQUE NOT NULL,
    generation uuid,
    batch_index integer NOT NULL CHECK (batch_index BETWEEN 0 AND 100),
    phase text NOT NULL CHECK (phase IN ('claimed', 'dispatching', 'committing')),
    expires_at timestamptz NOT NULL
);
CREATE INDEX bulk_expired ON schemii.bulk_claims(expires_at, job_id);
-- Capacity administrators configure target and optional deployment ceilings.
INSERT INTO metadata.permit_policy (lane,revision,actor) VALUES ('bulk',1,1);
