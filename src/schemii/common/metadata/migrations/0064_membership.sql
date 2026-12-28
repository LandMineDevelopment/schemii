-- The first migration into this protocol is always a stopped, single deployment.
-- Empty membership is never authority to reset the profile or advance an epoch.
CREATE TABLE metadata.deployment (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    deployment_id uuid NOT NULL DEFAULT gen_random_uuid(),
    epoch bigint NOT NULL DEFAULT 1 CHECK (epoch > 0),
    profile text NOT NULL DEFAULT 'single' CHECK (profile IN ('single', 'cluster')),
    phase text NOT NULL DEFAULT 'open' CHECK (phase IN ('open', 'upgrading')),
    protocol integer CHECK (protocol > 0),
    schema_digest text CHECK (schema_digest ~ '^[0-9a-f]{64}$'),
    policy_version text CHECK (length(policy_version) BETWEEN 1 AND 128),
    key_version text CHECK (length(key_version) BETWEEN 1 AND 128),
    CHECK (profile = 'single' OR
           (protocol IS NOT NULL AND schema_digest IS NOT NULL
            AND policy_version IS NOT NULL AND key_version IS NOT NULL))
);
INSERT INTO metadata.deployment DEFAULT VALUES;

-- One current incarnation per opaque discovery route. Receipts keep their own
-- original owner and operation generation, even if this route is reassigned.
CREATE TABLE metadata.app_members (
    route_id uuid PRIMARY KEY,
    epoch bigint NOT NULL CHECK (epoch > 0),
    incarnation uuid NOT NULL UNIQUE,
    service_id uuid NOT NULL,
    roles text[] NOT NULL CHECK (cardinality(roles) > 0),
    state text NOT NULL CHECK (state IN ('joining', 'ready', 'draining', 'retired')),
    expires_at timestamptz NOT NULL
);
CREATE INDEX app_members_expiry ON metadata.app_members (epoch, expires_at)
    WHERE state <> 'retired';
CREATE INDEX app_members_routes ON metadata.app_members (epoch, route_id)
    WHERE state = 'ready';
