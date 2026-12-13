-- Older workspace-free receipts could be either Schemoo reads or reports.
-- Keep them private until normal retention removes them. Every new reservation
-- must explicitly record its origin, independently of the credential owner.
ALTER TABLE schemii.console_executions ADD COLUMN report_only boolean;
UPDATE schemii.console_executions SET report_only = (workspace_id IS NULL);
ALTER TABLE schemii.console_executions ALTER COLUMN report_only SET NOT NULL;
