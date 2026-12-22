-- Keep the shared owner/profile key, 0049 credential guard, and the distinct
-- immutable snapshot ID space referenced by 0050.
ALTER TABLE metadata.postgres_connections
    ADD COLUMN writable_id text,
    DROP CONSTRAINT postgres_connections_supported_profile,
    ADD CONSTRAINT postgres_connections_supported_profile CHECK (
        profile_version = 1 AND (
            (
                backend = 'postgresql' AND id ~ '^pg_[0-9a-f]{32}$'
                AND host IS NOT NULL AND port IS NOT NULL
                AND database_name IS NOT NULL AND username IS NOT NULL
                AND ssl_mode IS NOT NULL AND connect_timeout IS NOT NULL
                AND snapshot_id IS NULL AND generation IS NULL AND snapshot_sha256 IS NULL
                AND writable_id IS NULL
            ) OR (
                backend = 'sqlite' AND ownership = 'schemii'
                AND host IS NULL AND port IS NULL
                AND database_name IS NULL AND username IS NULL
                AND ssl_mode IS NULL AND connect_timeout IS NULL
                AND name = btrim(name) AND name !~ '[[:cntrl:]]'
                AND normalize(name, NFKC) NOT IN ('.', '..')
                AND normalize(name, NFKC) !~ '[:/]'
                AND strpos(normalize(name, NFKC), chr(92)) = 0
                AND (
                    (
                        id COLLATE "C" ~ '^sqlite_[0-9a-f]{32}$'
                        AND snapshot_id IS NOT NULL
                        AND snapshot_id COLLATE "C" ~ '^snapshot_[0-9a-f]{32}$'
                        AND generation IS NOT NULL AND generation > 0
                        AND snapshot_sha256 IS NOT NULL
                        AND snapshot_sha256 COLLATE "C" ~ '^[0-9a-f]{64}$'
                        AND writable_id IS NULL
                    ) OR (
                        id COLLATE "C" ~ '^work_[0-9a-f]{32}$'
                        AND writable_id IS NOT NULL
                        AND writable_id COLLATE "C" ~ '^writable_[0-9a-f]{32}$'
                        AND snapshot_id IS NULL AND generation IS NULL AND snapshot_sha256 IS NULL
                    )
                )
            )
        )
    );

-- 0049 already protects the profile ID and snapshot columns. The working
-- copy ID is also immutable, even if two profiles refer to the same file.
CREATE TRIGGER working_binding_immutable
BEFORE UPDATE OF writable_id ON metadata.postgres_connections
FOR EACH ROW WHEN (OLD.writable_id IS DISTINCT FROM NEW.writable_id)
EXECUTE FUNCTION metadata.prevent_snapshot_rebinding();

ALTER TABLE metadata.auth_role_connections
    ADD COLUMN allow_row_updates boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT row_updates_require_working_copy CHECK (
        NOT allow_row_updates OR (
            allow_authoring AND owner_id = 'user_schemii_connection_pool'
            AND connection_id COLLATE "C" ~ '^work_[0-9a-f]{32}$'
        )
    );

COMMENT ON TABLE metadata.postgres_connections IS
    'Owner-scoped PostgreSQL and managed SQLite snapshot and working-copy profiles.';
