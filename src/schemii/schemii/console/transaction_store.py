"""Store explicit transaction outcomes only on the admitting runtime."""

import secrets

from schemii.common.backends.console import ConsoleTransaction
from .receipts import (
    ConsoleConflictError,
    ConsoleNotFoundError,
    ConsoleTarget,
    ConsoleTransactionRecord,
    ReceiptStore,
)


class TransactionStore(ReceiptStore):
    def create_transaction(
        self,
        owner_id,
        workspace_id,
        console_id,
        workspace_revision,
        target,
        created_at,
        expires_at,
        maximum_expires_at,
    ):
        identifier = f"ctx_{secrets.token_hex(16)}"
        with self._transaction(existing=False) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO schemii.console_transactions (
                        id, owner_id, workspace_id, console_id, workspace_revision,
                        connection_owner_id, connection_id, connection_revision, database_name, namespace,
                        status, created_at, updated_at, expires_at,
                        maximum_expires_at, runtime_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                              'open', %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        identifier,
                        owner_id,
                        workspace_id,
                        console_id,
                        workspace_revision,
                        target.connection_owner_id or owner_id,
                        target.connection_id,
                        target.connection_revision,
                        target.database,
                        target.namespace,
                        created_at,
                        created_at,
                        expires_at,
                        maximum_expires_at,
                        self._runtime_id,
                    ),
                )
                return self._transaction_from_row(cursor, cursor.fetchone())

    def get_transaction(self, owner_id, transaction_id):
        with self._transaction(existing=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT * FROM schemii.console_transactions
                    WHERE owner_id = %s AND id = %s
                    """,
                    (owner_id, transaction_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise ConsoleNotFoundError()
                return self._transaction_from_row(cursor, row)

    def set_commit_pending(
        self, owner_id, workspace_id, transaction_id, expected_revision, pending
    ):
        with self._transaction(existing=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE schemii.console_transactions SET commit_pending = %s
                    WHERE owner_id = %s AND workspace_id = %s AND id = %s AND revision = %s
                      AND status = 'open' AND commit_pending <> %s AND runtime_id IS NOT DISTINCT FROM %s
                    RETURNING id
                    """,
                    (
                        pending,
                        owner_id,
                        workspace_id,
                        transaction_id,
                        expected_revision,
                        pending,
                        self._runtime_id,
                    ),
                )
                if cursor.fetchone() is None:
                    raise ConsoleConflictError(
                        "console_transaction_changed", "The Console transaction changed"
                    )

    def finish_transaction(
        self,
        owner_id,
        workspace_id,
        transaction_id,
        expected_revision,
        terminal_status,
        now,
    ):
        if terminal_status not in {"committed", "rolled_back", "uncertain"}:
            raise ValueError("Unsupported Console transaction terminal status")
        with self._transaction(existing=True) as connection:
            with connection.cursor() as cursor:
                row = self._locked_transaction(cursor, owner_id, transaction_id)
                if row["workspace_id"] != workspace_id:
                    raise ConsoleNotFoundError()
                if (
                    int(row["revision"]) != expected_revision
                    or row["status"] not in {"open", "failed"}
                    or row["commit_pending"] != (terminal_status != "rolled_back")
                ):
                    raise ConsoleConflictError(
                        "console_transaction_changed",
                        "The Console transaction changed after the confirmation opened",
                    )
                cursor.execute(
                    """
                    UPDATE schemii.console_transactions
                    SET status = %s, commit_pending = false, revision = revision + 1,
                        updated_at = %s, expires_at = LEAST(%s, maximum_expires_at)
                    WHERE owner_id = %s AND id = %s AND revision = %s
                    RETURNING *
                    """,
                    (
                        terminal_status,
                        now,
                        now,
                        owner_id,
                        transaction_id,
                        expected_revision,
                    ),
                )
                updated = cursor.fetchone()
                if updated is None:
                    raise ConsoleConflictError(
                        "console_transaction_changed",
                        "The Console transaction changed while it was closing",
                    )
                return self._transaction_from_row(cursor, updated)

    def fail_transaction(self, owner_id, transaction_id, now):
        with self._transaction(existing=True) as connection:
            with connection.cursor() as cursor:
                row = self._locked_transaction(cursor, owner_id, transaction_id)
                if row["status"] != "open" or row["commit_pending"]:
                    return self._transaction_from_row(cursor, row)
                cursor.execute(
                    """
                    UPDATE schemii.console_transactions
                    SET status = 'failed', revision = revision + 1, updated_at = %s
                    WHERE owner_id = %s AND id = %s AND status = 'open'
                    RETURNING *
                    """,
                    (now, owner_id, transaction_id),
                )
                return self._transaction_from_row(cursor, cursor.fetchone())

    def expire_transaction(self, owner_id, transaction_id, now, *, rolled_back=False):
        with self._transaction(existing=True) as connection:
            with connection.cursor() as cursor:
                row = self._locked_transaction(cursor, owner_id, transaction_id)
                if row["status"] not in {"open", "failed"}:
                    return self._transaction_from_row(cursor, row)
                cursor.execute(
                    """
                    UPDATE schemii.console_transactions
                    SET status = CASE WHEN commit_pending AND NOT %s THEN 'uncertain' ELSE 'expired' END,
                        commit_pending = false, revision = revision + 1,
                        updated_at = %s, expires_at = LEAST(%s, maximum_expires_at)
                    WHERE owner_id = %s AND id = %s
                    RETURNING *
                    """,
                    (rolled_back, now, now, owner_id, transaction_id),
                )
                return self._transaction_from_row(cursor, cursor.fetchone())

    def _locked_transaction(self, cursor, owner_id, transaction_id):
        cursor.execute(
            """
            SELECT * FROM schemii.console_transactions
            WHERE owner_id = %s AND id = %s FOR UPDATE
            """,
            (owner_id, transaction_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise ConsoleNotFoundError()
        self._require_local(row)
        return row

    def _transaction_from_row(self, cursor, row):
        cursor.execute(
            """
            SELECT id FROM schemii.console_executions
            WHERE transaction_id = %s ORDER BY created_at, id
            """,
            (row["id"],),
        )
        execution_ids = [item["id"] for item in cursor.fetchall()]
        return ConsoleTransactionRecord(
            owner_id=row["owner_id"],
            transaction=ConsoleTransaction(
                id=row["id"],
                workspace_id=row["workspace_id"],
                console_id=row["console_id"],
                revision=int(row["revision"]),
                status=row["status"],
                execution_ids=execution_ids,
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                expires_at=row["expires_at"],
            ),
            workspace_revision=int(row["workspace_revision"]),
            target=ConsoleTarget(
                connection_id=row["connection_id"],
                connection_revision=int(row["connection_revision"]),
                database=row["database_name"],
                namespace=row["namespace"],
                connection_owner_id=(
                    row.get("connection_owner_id")
                    if row.get("connection_owner_id") != row["owner_id"]
                    else None
                ),
            ),
            maximum_expires_at=row["maximum_expires_at"],
            commit_pending=row["commit_pending"],
            local=row["runtime_id"] == self._runtime_id,
        )
