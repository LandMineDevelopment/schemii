-- Existing diagrams start without desired edits. The workspace owns the
-- revision, source binding and deletion lifecycle. json preserves exact text.
ALTER TABLE schemii.snapshot_workspaces
    ADD COLUMN desired_design json CHECK (
        desired_design IS NULL OR (
            octet_length(desired_design::text) <= 16777216
            AND (desired_design -> 'version')::text = '1'
            AND desired_design ->> 'engine' = 'sqlite'
            AND desired_design ->> 'namespace' = 'main'
            AND json_typeof(desired_design -> 'objects') = 'array'
            AND json_typeof(desired_design -> 'warnings') = 'array'
            AND (desired_design ->> 'fingerprint') COLLATE "C" ~ '^[0-9a-f]{64}$'
            AND desired_design -> 'identity' IS NULL
            AND desired_design -> 'binding' IS NULL
            AND desired_design -> 'eligibility' IS NULL
        ) IS TRUE
    );
