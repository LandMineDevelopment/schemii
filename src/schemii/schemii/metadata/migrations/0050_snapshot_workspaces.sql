-- A separate ID space keeps saved SQLite sources out of editable designs,
-- execution queues and every PostgreSQL workspace foreign key.
CREATE TABLE schemii.snapshot_workspaces (
    id text PRIMARY KEY CHECK (id COLLATE "C" ~ '^sw_[0-9a-f]{32}$'),
    owner_id text NOT NULL REFERENCES metadata.users(id) ON DELETE CASCADE,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 128),
    connection_owner_id text NOT NULL CHECK (connection_owner_id = 'user_schemii_connection_pool'),
    connection_id text NOT NULL CHECK (connection_id COLLATE "C" ~ '^sqlite_[0-9a-f]{32}$'),
    connection_revision integer NOT NULL CHECK (connection_revision > 0),
    snapshot_id text NOT NULL CHECK (snapshot_id COLLATE "C" ~ '^snapshot_[0-9a-f]{32}$'),
    generation bigint NOT NULL CHECK (generation > 0),
    fingerprint text NOT NULL CHECK (fingerprint COLLATE "C" ~ '^[0-9a-f]{64}$'),
    -- json preserves the exact serialized document, including source and order.
    catalog json NOT NULL CHECK (
        octet_length(catalog::text) <= 16777216
        AND (catalog ->> 'namespace') IS NOT DISTINCT FROM 'main'
        AND (catalog ->> 'fingerprint') IS NOT DISTINCT FROM fingerprint
    ),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    tables jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(tables) = 'array'),
    position_count integer GENERATED ALWAYS AS (jsonb_array_length(tables)) STORED
        CHECK (position_count <= 10000),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (owner_id, connection_id, connection_revision, fingerprint),
    FOREIGN KEY (connection_owner_id, connection_id)
        REFERENCES metadata.postgres_connections(owner_id, id) ON DELETE RESTRICT
);

CREATE INDEX snapshot_workspaces_profile_idx
ON schemii.snapshot_workspaces (connection_owner_id, connection_id);

-- Only presentation state, its revision and timestamp may change in place.
CREATE FUNCTION schemii.prevent_snapshot_workspace_rewrite()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'A saved snapshot source is immutable'
        USING ERRCODE = '23514';
END;
$$;

CREATE TRIGGER snapshot_workspace_source_immutable
BEFORE UPDATE OF id, owner_id, name, connection_owner_id, connection_id,
    connection_revision, snapshot_id, generation, fingerprint, catalog, created_at
ON schemii.snapshot_workspaces
FOR EACH ROW EXECUTE FUNCTION schemii.prevent_snapshot_workspace_rewrite();
