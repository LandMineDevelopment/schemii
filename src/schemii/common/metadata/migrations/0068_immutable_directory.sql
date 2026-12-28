-- One immutable head per provider key. Keep this row when the last owner leaves.
-- A lower generation or a second proof for the same generation can never win.
CREATE TABLE metadata.immutable_sources (
    source uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    deployment_id uuid NOT NULL,
    backend text NOT NULL CHECK (length(backend) BETWEEN 1 AND 64),
    profile_version integer NOT NULL CHECK (profile_version > 0),
    resource_id text NOT NULL CHECK (length(resource_id) BETWEEN 1 AND 128),
    generation bigint NOT NULL CHECK (generation > 0),
    proof bytea NOT NULL CHECK (octet_length(proof) = 32),
    label text NOT NULL CHECK (length(label) BETWEEN 1 AND 128),
    refreshed_at text NOT NULL CHECK (length(refreshed_at) BETWEEN 1 AND 64),
    UNIQUE (deployment_id, backend, profile_version, resource_id)
);

-- The membership heartbeat renews unchanged offers. Stale incarnations, drains
-- and replaced generations never match the directory join. Publication numbers
-- cannot be recycled on withdrawal, even for the same resource and member.
CREATE TABLE metadata.immutable_offers (
    publication bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    source uuid NOT NULL REFERENCES metadata.immutable_sources,
    generation bigint NOT NULL CHECK (generation > 0),
    epoch bigint NOT NULL CHECK (epoch > 0),
    route_id uuid NOT NULL,
    incarnation uuid NOT NULL,
    operations text[] NOT NULL CHECK (cardinality(operations) > 0),
    traits text[] NOT NULL,
    UNIQUE (source, route_id)
);
CREATE INDEX immutable_offers_owner ON metadata.immutable_offers (route_id, incarnation);

-- Each new handoff binds one actor, intent and publication. No path, SQL,
-- password, host, request body or bearer secret is part of the directory.
CREATE TABLE metadata.immutable_requests (
    operation uuid PRIMARY KEY,
    generation uuid NOT NULL DEFAULT gen_random_uuid(),
    publication bigint NOT NULL,
    actor text NOT NULL,
    product text NOT NULL,
    profile_id text,
    role_id text,
    grant_revision bigint NOT NULL CHECK (grant_revision >= 0),
    binding_revision bigint NOT NULL CHECK (binding_revision > 0),
    actions text[] NOT NULL,
    traits text[] NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '60 seconds',
    dispatched_at timestamptz,
    CHECK (
        (product = 'admin' AND profile_id IS NULL AND role_id IS NULL AND cardinality(actions) = 0)
        OR (product IN ('schemii', 'schemoo', 'schemer') AND profile_id IS NOT NULL
            AND role_id IS NOT NULL AND cardinality(actions) > 0)
    )
);
CREATE INDEX immutable_requests_expiry ON metadata.immutable_requests (expires_at);
