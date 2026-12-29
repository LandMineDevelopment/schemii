ALTER TABLE schemii.workspaces
    ADD COLUMN portable_warnings jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(portable_warnings) = 'array'
           AND jsonb_array_length(portable_warnings) <= 128
           AND octet_length(portable_warnings::text) <= 65536);

COMMENT ON COLUMN schemii.workspaces.portable_warnings IS
    'Informational file warnings only. No source binding, grants or migration safety evidence.';
