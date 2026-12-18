-- Keep the existing owner/id key, references, PostgreSQL defaults and 0048
-- backend guard. Only managed file profiles may omit the network settings.
ALTER TABLE metadata.postgres_connections
    ADD COLUMN snapshot_id text,
    ADD COLUMN generation bigint,
    ADD COLUMN snapshot_sha256 text,
    ALTER COLUMN host DROP NOT NULL,
    ALTER COLUMN port DROP NOT NULL,
    ALTER COLUMN database_name DROP NOT NULL,
    ALTER COLUMN username DROP NOT NULL,
    ALTER COLUMN ssl_mode DROP NOT NULL,
    ALTER COLUMN connect_timeout DROP NOT NULL,
    DROP CONSTRAINT postgres_connections_id_check,
    DROP CONSTRAINT postgres_connections_supported_profile,
    ADD CONSTRAINT postgres_connections_supported_profile CHECK (
        profile_version = 1 AND (
            (
                backend = 'postgresql' AND id ~ '^pg_[0-9a-f]{32}$'
                AND host IS NOT NULL AND port IS NOT NULL
                AND database_name IS NOT NULL AND username IS NOT NULL
                AND ssl_mode IS NOT NULL AND connect_timeout IS NOT NULL
                AND snapshot_id IS NULL AND generation IS NULL AND snapshot_sha256 IS NULL
            ) OR (
                backend = 'sqlite' AND ownership = 'schemii'
                AND id COLLATE "C" ~ '^sqlite_[0-9a-f]{32}$'
                AND host IS NULL AND port IS NULL
                AND database_name IS NULL AND username IS NULL
                AND ssl_mode IS NULL AND connect_timeout IS NULL
                AND snapshot_id IS NOT NULL
                AND snapshot_id COLLATE "C" ~ '^snapshot_[0-9a-f]{32}$'
                AND generation IS NOT NULL AND generation > 0
                AND snapshot_sha256 IS NOT NULL
                AND snapshot_sha256 COLLATE "C" ~ '^[0-9a-f]{64}$'
                AND name = btrim(name) AND name !~ '[[:cntrl:]]'
                AND normalize(name, NFKC) NOT IN ('.', '..')
                AND normalize(name, NFKC) !~ '[:/]'
                AND strpos(normalize(name, NFKC), chr(92)) = 0
            )
        )
    );

-- The original composite FK still binds the owner and profile. The disjoint
-- ID namespaces also prevent attaching a credential directly to a snapshot.
ALTER TABLE metadata.postgres_connection_credentials
    ADD CONSTRAINT postgres_credentials_require_postgres
    CHECK (connection_id ~ '^pg_[0-9a-f]{32}$');

CREATE FUNCTION metadata.prevent_snapshot_rebinding()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'A snapshot replacement requires a new connection'
        USING ERRCODE = '23514';
END;
$$;

CREATE TRIGGER snapshot_binding_immutable
BEFORE UPDATE ON metadata.postgres_connections
FOR EACH ROW WHEN (
    OLD.backend = 'sqlite' AND (
        NEW.id IS DISTINCT FROM OLD.id
        OR NEW.snapshot_id IS DISTINCT FROM OLD.snapshot_id
        OR NEW.generation IS DISTINCT FROM OLD.generation
        OR NEW.snapshot_sha256 IS DISTINCT FROM OLD.snapshot_sha256
    )
)
EXECUTE FUNCTION metadata.prevent_snapshot_rebinding();

COMMENT ON TABLE metadata.postgres_connections IS
    'Owner-scoped PostgreSQL and managed read-only snapshot profiles.';
COMMENT ON COLUMN metadata.postgres_connections.snapshot_sha256 IS
    'Internal digest pinned at registration. Never returned as public metadata.';
