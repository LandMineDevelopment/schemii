-- Only installed provider registrations may enroll another managed-file shape.
-- Existing profiles keep their ID namespaces, owner and credential restrictions.
CREATE TABLE metadata.target_profile_versions (
    backend text COLLATE "C" NOT NULL CHECK (backend ~ '^[a-z][a-z0-9_]{0,31}$'),
    profile_version smallint NOT NULL CHECK (profile_version > 0),
    PRIMARY KEY (backend, profile_version)
);
INSERT INTO metadata.target_profile_versions VALUES ('postgresql', 1), ('sqlite', 1);

ALTER TABLE metadata.postgres_connections
    ADD COLUMN resource_id text,
    ADD FOREIGN KEY (backend, profile_version)
        REFERENCES metadata.target_profile_versions (backend, profile_version),
    DROP CONSTRAINT postgres_connections_supported_profile,
    ADD CONSTRAINT postgres_connections_supported_profile CHECK (
        profile_version = 1 AND (
            (
                backend = 'postgresql' AND id ~ '^pg_[0-9a-f]{32}$'
                AND host IS NOT NULL AND port IS NOT NULL
                AND database_name IS NOT NULL AND username IS NOT NULL
                AND ssl_mode IS NOT NULL AND connect_timeout IS NOT NULL
                AND snapshot_id IS NULL AND generation IS NULL AND snapshot_sha256 IS NULL
                AND writable_id IS NULL AND resource_id IS NULL
            ) OR (
                ownership = 'schemii'
                AND host IS NULL AND port IS NULL
                AND database_name IS NULL AND username IS NULL
                AND ssl_mode IS NULL AND connect_timeout IS NULL
                AND name = btrim(name) AND name !~ '[[:cntrl:]]'
                AND normalize(name, NFKC) NOT IN ('.', '..')
                AND normalize(name, NFKC) !~ '[:/]'
                AND strpos(normalize(name, NFKC), chr(92)) = 0
                AND (
                    (
                        backend = 'sqlite' AND resource_id IS NULL
                        AND id COLLATE "C" ~ '^sqlite_[0-9a-f]{32}$'
                        AND snapshot_id IS NOT NULL
                        AND snapshot_id COLLATE "C" ~ '^snapshot_[0-9a-f]{32}$'
                        AND generation IS NOT NULL AND generation > 0
                        AND snapshot_sha256 IS NOT NULL
                        AND snapshot_sha256 COLLATE "C" ~ '^[0-9a-f]{64}$'
                        AND writable_id IS NULL
                    ) OR (
                        backend = 'sqlite' AND resource_id IS NULL
                        AND id COLLATE "C" ~ '^work_[0-9a-f]{32}$'
                        AND writable_id IS NOT NULL
                        AND writable_id COLLATE "C" ~ '^writable_[0-9a-f]{32}$'
                        AND snapshot_id IS NULL AND generation IS NULL AND snapshot_sha256 IS NULL
                    ) OR (
                        backend NOT IN ('sqlite', 'postgresql')
                        AND id COLLATE "C" ~ '^file_[0-9a-f]{32}$'
                        AND resource_id IS NOT NULL
                        AND resource_id COLLATE "C" ~ '^resource_[0-9a-f]{32}$'
                        AND generation IS NOT NULL AND generation > 0
                        AND writable_id IS NULL AND snapshot_id IS NULL AND snapshot_sha256 IS NULL
                    )
                )
            )
        )
    );

-- 0048 prevents backend changes, 0049 restricts credentials to pg_ profiles,
-- 0050 keeps its snapshot-only references and 0052 only grants edits on work_.
CREATE TRIGGER managed_file_binding_immutable
BEFORE UPDATE ON metadata.postgres_connections
FOR EACH ROW WHEN (
    OLD.resource_id IS NOT NULL AND (
        NEW.id IS DISTINCT FROM OLD.id
        OR NEW.resource_id IS DISTINCT FROM OLD.resource_id
        OR NEW.generation IS DISTINCT FROM OLD.generation
        OR NEW.profile_version IS DISTINCT FROM OLD.profile_version
    )
)
EXECUTE FUNCTION metadata.prevent_snapshot_rebinding();

COMMENT ON COLUMN metadata.postgres_connections.resource_id IS
    'Immutable opaque resource, resolved only by the registered provider.';
