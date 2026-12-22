-- An operation ID outlives its profile. Removing a profile must neither prevent
-- removal of a working file nor make an old operation eligible to execute again.
CREATE TABLE schemii.working_outcomes (
    operation_id uuid PRIMARY KEY,
    actor_id text NOT NULL,
    profile_id text NOT NULL CHECK (profile_id COLLATE "C" ~ '^work_[0-9a-f]{32}$'),
    revision integer NOT NULL CHECK (revision > 0),
    request_fingerprint bytea NOT NULL CHECK (octet_length(request_fingerprint) = 32),
    outcome text NOT NULL DEFAULT 'uncertain' CHECK (outcome IN (
        'uncertain', 'committed', 'busy', 'validation', 'stale', 'revoked', 'rolled_back'
    ))
);
