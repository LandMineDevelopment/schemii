-- The row lock, one limited repair page and its counters share a transaction.
-- There is no timer after which a second process can execute that same page.
CREATE TABLE metadata.maintenance_tasks (
    task text PRIMARY KEY,
    due_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    last_completed_at timestamptz,
    last_duration_ms integer CHECK (last_duration_ms >= 0),
    completions bigint NOT NULL DEFAULT 0,
    affected bigint NOT NULL DEFAULT 0 CHECK (affected >= 0)
);
INSERT INTO metadata.maintenance_tasks(task)
VALUES ('credentials'), ('console'), ('schemii'), ('schemoo'), ('schemer');

-- Maintenance runs only indexed pages. Observation is opt-in and includes
-- one logical operation once, regardless of how many permit dimensions it uses.
CREATE INDEX maintenance_chat_expiry ON schemii.ai_chats (updated_at, id)
    WHERE status <> 'working';
CREATE INDEX maintenance_chat_deleted ON schemii.ai_chats (id) WHERE status = 'deleted';
CREATE INDEX maintenance_product_expiry ON metadata.ai_conversations (product, updated_at, id)
    WHERE document->>'status' IS DISTINCT FROM 'working';
CREATE INDEX maintenance_query_repair ON schemii.console_executions (runtime_id, id)
    WHERE owner_lost_at IS NULL AND
          (status IN ('reserved', 'running') OR
           (runtime_id IS NOT NULL AND status = 'succeeded' AND delivery_finished_at IS NULL));
CREATE INDEX maintenance_unclaimed ON schemii.console_executions (created_at, id)
    WHERE status = 'reserved';
CREATE INDEX maintenance_query_expiry ON schemii.console_executions (updated_at, id)
    WHERE status NOT IN ('reserved', 'running')
      AND (runtime_id IS NULL OR delivery_finished_at IS NOT NULL OR owner_lost_at IS NOT NULL);
CREATE INDEX maintenance_transaction_expiry ON schemii.console_transactions (updated_at, id)
    WHERE status NOT IN ('open', 'failed', 'uncertain');

CREATE VIEW metadata.maintenance_capacity AS
    SELECT p.lane, p.deployment AS capacity,
           count(g.operation) AS occupied,
           count(g.operation) >= p.deployment AS deployment_full,
           count(DISTINCT m.incarnation) AS active_owners,
           count(g.operation) FILTER (WHERE m.incarnation IS NULL) AS stranded,
           count(g.operation) FILTER (WHERE g.blocked) AS quarantined,
           count(g.operation) FILTER (WHERE m.state = 'draining') AS draining,
           max(statement_timestamp() - g.acquired_at) AS oldest
      FROM metadata.permit_policy p
      LEFT JOIN metadata.permit_grants g ON g.lane = p.lane
      CROSS JOIN metadata.deployment d
      LEFT JOIN metadata.app_members m ON d.epoch = g.epoch AND d.deployment_id = g.deployment_id
            AND m.epoch = g.epoch AND m.route_id = g.route_id
            AND m.incarnation = g.incarnation AND m.state IN ('ready', 'draining')
            AND m.expires_at > statement_timestamp()
     GROUP BY p.lane;

-- Preserve the start through renewals, clear both on replacement. A missing
-- end is not a completed drain, even after the last heartbeat expires.
ALTER TABLE metadata.app_members
    ADD COLUMN drain_started_at timestamptz,
    ADD COLUMN retired_at timestamptz;

CREATE VIEW metadata.maintenance_members AS
    SELECT count(*) FILTER (WHERE state = 'ready' AND expires_at > statement_timestamp()) AS ready,
           count(*) FILTER (WHERE state <> 'retired' AND expires_at <= statement_timestamp()) AS stale,
           count(*) FILTER (WHERE state = 'draining' AND expires_at > statement_timestamp()) AS draining,
           max(statement_timestamp() - drain_started_at)
               FILTER (WHERE state = 'draining' AND expires_at > statement_timestamp()) AS longest_drain,
           max(retired_at - drain_started_at) AS longest_completed_drain
      FROM metadata.app_members m JOIN metadata.deployment d USING (epoch);
