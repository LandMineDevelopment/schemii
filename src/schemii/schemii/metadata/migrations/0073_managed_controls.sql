-- Runtime incarnations are immutable, unique within the deployment and never
-- carried forward when a route is replaced. NULL denotes exclusive single mode.
ALTER TABLE schemii.console_executions
    ADD COLUMN runtime_id uuid,
    ADD COLUMN generation uuid,
    ADD COLUMN stop_requested_at timestamptz,
    ADD COLUMN stop_observed_at timestamptz,
    ADD COLUMN delivery_finished_at timestamptz,
    ADD COLUMN owner_lost_at timestamptz;

-- Install the volatile default separately to avoid rewriting historical scripts.
ALTER TABLE schemii.console_executions
    ALTER COLUMN generation SET DEFAULT gen_random_uuid(),
    ADD CONSTRAINT console_runtime_generation CHECK (runtime_id IS NULL OR generation IS NOT NULL);

ALTER TABLE schemii.console_transactions ADD COLUMN runtime_id uuid;
ALTER TABLE schemii.console_results ADD COLUMN close_observed_at timestamptz;

CREATE INDEX console_execution_runtime ON schemii.console_executions(runtime_id, generation)
    WHERE runtime_id IS NOT NULL AND delivery_finished_at IS NULL AND owner_lost_at IS NULL;
CREATE INDEX console_transaction_runtime ON schemii.console_transactions(runtime_id)
    WHERE status IN ('open','failed');
CREATE INDEX console_requested_close ON schemii.console_results(execution_id, id)
    WHERE closed_at IS NOT NULL AND close_observed_at IS NULL;
