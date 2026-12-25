-- Existing file grants keep only their previous browsing and row-edit rights.
ALTER TABLE metadata.auth_role_connections
    ADD COLUMN allow_analytics boolean NOT NULL DEFAULT false,
    ADD COLUMN allow_ai boolean NOT NULL DEFAULT false,
    ADD COLUMN allow_schema_changes boolean NOT NULL DEFAULT false,
    ADD COLUMN allow_import boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT analytics_and_ai_require_managed_file CHECK (
        NOT (allow_analytics OR allow_ai) OR (
            owner_id = 'user_schemii_connection_pool'
            AND connection_id COLLATE "C" ~ '^(sqlite|work|file)_[0-9a-f]{32}$'
            AND (NOT allow_ai OR allow_authoring)
        )
    ),
    ADD CONSTRAINT schema_and_import_require_working_copy CHECK (
        NOT (allow_schema_changes OR allow_import) OR (
            allow_authoring AND owner_id = 'user_schemii_connection_pool'
            AND connection_id COLLATE "C" ~ '^work_[0-9a-f]{32}$'
        )
    );
