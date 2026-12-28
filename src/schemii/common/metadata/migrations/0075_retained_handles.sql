-- An opaque handle has exactly the lifetime of the resource lease. No process
-- address or target data. Keep dead owners fenced until their lease is closed.
CREATE TABLE metadata.retained_handles (
    generation uuid PRIMARY KEY REFERENCES metadata.permit_grants(generation) ON DELETE CASCADE,
    actor text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('read','session','result','transaction')),
    resource_id text NOT NULL,
    workspace_id text,
    binding_revision bigint NOT NULL CHECK (binding_revision > 0),
    grant_revision bigint NOT NULL CHECK (grant_revision >= 0),
    console_id text,
    UNIQUE (actor, kind, resource_id)
);
CREATE UNIQUE INDEX retained_console ON metadata.retained_handles(actor, console_id)
    WHERE console_id IS NOT NULL;
