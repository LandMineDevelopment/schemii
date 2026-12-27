-- Earlier AI access and manual schema apply never authorized assistant writes.
ALTER TABLE metadata.auth_role_connections
    ADD COLUMN allow_ai_write boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT ai_write_requires_schema_apply CHECK (NOT allow_ai_write OR (allow_ai AND allow_schema_apply));
