"""Claim one eligible DDL receipt. Different workspaces remain independent."""


def claim(cursor, claimed_at, lease_owner, lease_expires_at):
    cursor.execute(
        """
        SELECT execution.*,
               sync.status AS sync_status,
               CASE
                   WHEN execution.status = 'applying' THEN 'reconcile'
                   WHEN execution.status = 'reserved' THEN 'execute'
                   ELSE 'sync'
               END AS work_kind
        FROM schemii.migration_executions AS execution
        LEFT JOIN schemii.migration_syncs AS sync
          ON sync.execution_id = execution.id
        WHERE (
                execution.status = 'applying'
                AND execution.lease_expires_at <= %s
              )
           OR (
                execution.status = 'reserved'
                AND (
                    execution.lease_owner IS NULL
                    OR execution.lease_expires_at <= %s
                )
              )
           OR (
                execution.status = 'succeeded'
                AND execution.commit_outcome = 'committed'
                AND sync.status IN ('pending', 'failed')
                AND (
                    execution.lease_owner IS NULL
                    OR execution.lease_expires_at <= %s
                )
              )
        ORDER BY
            CASE execution.status
                WHEN 'applying' THEN 0
                WHEN 'reserved' THEN 1
                ELSE 2
            END,
            execution.created_at,
            execution.id
        FOR UPDATE OF execution SKIP LOCKED
        LIMIT 1
        """,
        (claimed_at, claimed_at, claimed_at),
    )
    candidate = cursor.fetchone()
    if candidate is None:
        return None, None
    work_kind = candidate.pop("work_kind")
    candidate.pop("sync_status", None)
    cursor.execute(
        """
        UPDATE schemii.migration_executions
        SET revision = revision + 1,
            lease_owner = %s,
            lease_expires_at = %s,
            updated_at = %s
        WHERE id = %s AND revision = %s
        RETURNING *
        """,
        (
            lease_owner,
            lease_expires_at,
            claimed_at,
            candidate["id"],
            candidate["revision"],
        ),
    )
    return cursor.fetchone(), work_kind
