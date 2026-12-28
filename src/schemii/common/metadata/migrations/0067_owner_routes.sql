-- A handoff is neither a capability nor an execution receipt. One use of a
-- server-issued request ID, pinned to the original placement and principal.
CREATE TABLE metadata.owner_routes (
    reservation uuid PRIMARY KEY,
    operation uuid NOT NULL UNIQUE,
    actor text NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
    deployment_id uuid NOT NULL,
    epoch bigint NOT NULL CHECK (epoch > 0),
    route_id uuid NOT NULL,
    incarnation uuid NOT NULL,
    resource_operation uuid NOT NULL,
    generation uuid NOT NULL,
    publication bigint NOT NULL CHECK (publication > 0),
    grant_revision bigint NOT NULL CHECK (grant_revision >= 0),
    binding_revision bigint NOT NULL CHECK (binding_revision > 0),
    lane text CHECK (length(lane) BETWEEN 1 AND 96),
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '30 seconds',
    consumed_at timestamptz
);

CREATE INDEX owner_routes_expiry ON metadata.owner_routes (expires_at);

-- Short-lived operation selectors for product routing. No request body, SQL,
-- credential, endpoint, path, or storage location is retained. The issuer
-- supplies a bounded purpose and opaque resource IDs after authorization.
CREATE TABLE metadata.owner_intents (
    operation uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor text NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
    purpose text NOT NULL CHECK (purpose COLLATE "C" ~ '^[a-z][a-z0-9_.-]{0,63}$'),
    resource_id text NOT NULL CHECK (length(resource_id) BETWEEN 1 AND 256),
    item_id text CHECK (length(item_id) BETWEEN 1 AND 256),
    evidence bytea NOT NULL CHECK (octet_length(evidence) = 32),
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '60 seconds',
    dispatched_at timestamptz
);
CREATE INDEX owner_intents_expiry ON metadata.owner_intents (expires_at);
