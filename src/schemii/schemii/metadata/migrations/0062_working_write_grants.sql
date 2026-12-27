-- 0057 allowed schema review only. Its working-copy and authoring constraints
-- remain in force for review and therefore for the new apply permission.
ALTER TABLE metadata.auth_role_connections
    ADD COLUMN allow_schema_apply boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT schema_apply_requires_review CHECK (NOT allow_schema_apply OR allow_schema_changes);

-- Import was unavailable when these choices were saved. Require a fresh grant.
UPDATE metadata.auth_role_connections SET allow_import = false WHERE allow_import;
