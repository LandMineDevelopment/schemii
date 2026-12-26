-- The owner/profile FK prevents deletion and 0048 prevents changing its
-- backend. Reuse the immutable snapshot_id and generation for read-only files.
-- No existing catalog, desired definition, profile or grant needs rewriting.
COMMENT ON COLUMN schemii.snapshot_workspaces.snapshot_id IS
    'Opaque immutable snapshot_ or resource_ reference. NULL for a working copy.';

-- 0050 let PostgreSQL name its check over both catalog and fingerprint.
DO $$
DECLARE catalog_check name;
BEGIN
    SELECT c.conname INTO STRICT catalog_check
    FROM pg_constraint AS c
    JOIN pg_attribute AS a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
    WHERE c.conrelid = 'schemii.snapshot_workspaces'::regclass
      AND c.contype = 'c' AND a.attname = 'catalog';
    EXECUTE format('ALTER TABLE schemii.snapshot_workspaces DROP CONSTRAINT %I', catalog_check);
END $$;

ALTER TABLE schemii.snapshot_workspaces
    DROP CONSTRAINT snapshot_workspaces_snapshot_id_check,
    DROP CONSTRAINT diagram_source_binding,
    ADD CONSTRAINT diagram_source_binding CHECK ((
        (connection_id COLLATE "C" ~ '^sqlite_[0-9a-f]{32}$'
         AND snapshot_id COLLATE "C" ~ '^snapshot_[0-9a-f]{32}$'
         AND generation IS NOT NULL AND writable_id IS NULL)
        OR
        (connection_id COLLATE "C" ~ '^work_[0-9a-f]{32}$'
         AND snapshot_id IS NULL AND generation IS NULL AND writable_id IS NOT NULL)
        OR
        (connection_id COLLATE "C" ~ '^file_[0-9a-f]{32}$'
         AND snapshot_id COLLATE "C" ~ '^resource_[0-9a-f]{32}$'
         AND generation IS NOT NULL AND writable_id IS NULL AND desired_design IS NULL)
    ) IS TRUE),
    ADD CONSTRAINT diagram_catalog CHECK ((
        octet_length(catalog::text) <= 16777216
        AND catalog ->> 'fingerprint' = fingerprint
        AND CASE WHEN connection_id COLLATE "C" ~ '^file_' THEN
            -- The registered offline codec enforces the exact namespace.
            json_typeof(catalog -> 'namespace') = 'string'
            AND length(catalog ->> 'namespace') > 0
            AND (catalog -> 'version')::text = '1'
            AND catalog #>> '{identity,role}' = 'read_only'
            AND catalog #>> '{identity,owner_id}' = connection_owner_id
            AND catalog #>> '{identity,profile_id}' = connection_id
            AND (catalog #> '{identity,revision}')::text = connection_revision::text
            AND (catalog #> '{identity,resource,generation}')::text = generation::text
            AND json_array_length(catalog #> '{identity,resource,parts}') = 1
            AND catalog #>> '{identity,resource,parts,0}' = snapshot_id
        ELSE catalog ->> 'namespace' = 'main' END
    ) IS TRUE);
