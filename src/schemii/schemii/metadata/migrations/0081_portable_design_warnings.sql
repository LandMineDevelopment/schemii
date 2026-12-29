ALTER TABLE schemii.workspaces
    ADD COLUMN portable_warnings jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(portable_warnings) = 'array'
           AND jsonb_array_length(portable_warnings) <= 128
           AND octet_length(portable_warnings::text) <= 65536);

COMMENT ON COLUMN schemii.workspaces.portable_warnings IS
    'Informational file warnings only. No source binding, grants or migration safety evidence.';

-- Retain only the consumed destination, independent of the copy's lifetime.
CREATE TABLE schemii.design_import_receipts (
    owner_id text NOT NULL REFERENCES metadata.users(id) ON DELETE CASCADE,
    destination_id text NOT NULL CHECK (destination_id ~ '^ws_[0-9a-f]{32}$'),
    PRIMARY KEY (owner_id, destination_id)
);
