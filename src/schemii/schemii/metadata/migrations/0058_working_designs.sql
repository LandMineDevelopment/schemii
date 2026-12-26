-- A working design also has an immutable source. Keep the existing catalog,
-- layout, desired state, owner quotas and profile deletion fence together.
ALTER TABLE schemii.snapshot_workspaces
    ALTER COLUMN snapshot_id DROP NOT NULL,
    ALTER COLUMN generation DROP NOT NULL,
    ADD COLUMN writable_id text CHECK (writable_id COLLATE "C" ~ '^writable_[0-9a-f]{32}$'),
    DROP CONSTRAINT snapshot_workspaces_connection_id_check,
    ADD CONSTRAINT diagram_source_binding CHECK (
        (connection_id COLLATE "C" ~ '^sqlite_[0-9a-f]{32}$'
         AND snapshot_id IS NOT NULL AND generation IS NOT NULL AND writable_id IS NULL)
        OR
        (connection_id COLLATE "C" ~ '^work_[0-9a-f]{32}$'
         AND snapshot_id IS NULL AND generation IS NULL AND writable_id IS NOT NULL)
    );

CREATE TRIGGER working_workspace_source_immutable
BEFORE UPDATE OF writable_id ON schemii.snapshot_workspaces
FOR EACH ROW EXECUTE FUNCTION schemii.prevent_snapshot_workspace_rewrite();
