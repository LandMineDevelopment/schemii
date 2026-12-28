-- Installed only by trusted cluster provisioning. Missing policy is not unlimited.
CREATE TABLE metadata.permit_policy (
    lane text PRIMARY KEY CHECK (lane ~ '^[a-z][a-z0-9_-]{0,63}$'),
    revision bigint NOT NULL CHECK (revision > 0),
    deployment integer CHECK (deployment >= 0),
    actor integer CHECK (actor >= 0),
    resource integer CHECK (resource >= 0),
    CHECK (num_nonnulls(deployment, actor, resource) > 0)
);

-- No foreign key to current membership. A dead or replaced member cannot
-- release a potentially live session by dropping or expiring its lease.
CREATE TABLE metadata.permit_grants (
    operation uuid PRIMARY KEY,
    generation uuid UNIQUE NOT NULL,
    lane text NOT NULL REFERENCES metadata.permit_policy,
    deployment_id uuid NOT NULL,
    epoch bigint NOT NULL,
    route_id uuid NOT NULL,
    incarnation uuid NOT NULL,
    acquired_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    blocked boolean NOT NULL DEFAULT false
);
CREATE INDEX permit_owner ON metadata.permit_grants (epoch, route_id, incarnation);
CREATE INDEX permit_lane ON metadata.permit_grants (lane, operation);

-- Slots are materialized per subject on first demand. No shared counter,
-- connection held during work, or per-node division of a deployment limit.
CREATE TABLE metadata.permit_slots (
    lane text NOT NULL REFERENCES metadata.permit_policy,
    kind text NOT NULL CHECK (kind IN ('deployment', 'actor', 'resource')),
    subject bytea NOT NULL CHECK (octet_length(subject) = 32),
    slot integer NOT NULL CHECK (slot > 0),
    generation uuid REFERENCES metadata.permit_grants(generation) ON DELETE SET NULL,
    PRIMARY KEY (lane, kind, subject, slot)
);
CREATE INDEX permit_vacancy ON metadata.permit_slots (lane, kind, subject, slot)
    WHERE generation IS NULL;
CREATE INDEX permit_holders ON metadata.permit_slots (generation)
    WHERE generation IS NOT NULL;
