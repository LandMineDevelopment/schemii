"""The owner's control lane contains no SQL text, rows or native identifiers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal
from uuid import UUID

from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.metadata.database import METADATA_FAILURES
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import Owner
from schemii.common.query_executions.commands import Commands
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.common.query_executions.watcher import Handle, Intent, Observation

StopStatus = Literal["active", "requested", "confirmed", "completed", "unconfirmed"]


class ManagedControls:
    """One runtime incarnation plus a separately provisioned control factory."""

    def __init__(
        self, owner: Owner, ordinary: Callable[[], Any], control: Callable[[], Any]
    ):
        if owner.ref is None:
            raise MembershipLost("Managed execution requires a serving member")
        self.owner, self.ref = owner, owner.ref
        self.ordinary, self.control = ordinary, control
        self.runtime_id = self.ref.incarnation

    def guard(self, cursor: Any, *, existing: bool) -> None:
        if self.owner.ref != self.ref:
            raise MembershipLost("Managed execution owner changed")
        self.owner.guard(cursor, role="api", existing=existing)

    @contextmanager
    def _open(self, factory: Callable[[], Any]) -> Iterator[Any]:
        try:
            with factory() as db, db.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '200ms'")
                self.guard(cursor, existing=True)
                yield cursor
                self.guard(cursor, existing=True)
        except METADATA_FAILURES as error:
            raise ConsoleServiceError(
                503,
                "execution_control_unavailable",
                "Could not confirm the operation. Check its status.",
            ) from error

    def commands(self, watcher) -> Commands:
        return Commands(
            transaction=lambda: self._open(self.control),
            runtime_id=self.runtime_id,
            epoch=self.ref.epoch,
            watcher=watcher,
        )

    def assert_live(self) -> None:
        """Recheck ownership after other blocking work, immediately before commit."""
        with self._open(self.ordinary):
            pass

    def checkpoint(
        self, key: str, generation: UUID | None, *, claim: str | None = None
    ) -> None:
        """Close excludes new claims. A Stop fences even previously claimed data."""
        with self._open(self.ordinary) as cursor:
            cursor.execute(
                """
                SELECT e.cancel_requested, r.id AS result
                  FROM schemii.console_executions e
                  LEFT JOIN schemii.console_results r
                    ON r.execution_id = e.id AND r.id = %s
                   AND r.closed_at IS NULL AND r.expires_at > clock_timestamp()
                 WHERE e.id = %s AND e.generation = %s AND e.runtime_id = %s
                   AND e.owner_lost_at IS NULL AND e.delivery_finished_at IS NULL
            """,
                (claim, key, generation, self.runtime_id),
            )
            row = cursor.fetchone()
            if not row or row["cancel_requested"]:
                raise ConsoleCancelledError()
            if claim is not None and not row["result"]:
                raise ConsoleServiceError(
                    410, "console_result_gone", "This result is closed or expired."
                )

    def status(self, actor: str, key: str) -> tuple[str | None, StopStatus]:
        """Internal ownership lookup. Keep the workspace out of viewer responses."""
        with self._open(self.control) as cursor:
            cursor.execute(
                """
                SELECT workspace_id, status, error_code, cancel_requested, stop_requested_at,
                       stop_observed_at, coalesce(delivery_finished_at,
                           CASE WHEN runtime_id IS NULL AND status IN ('succeeded','failed','cancelled')
                                THEN updated_at END) AS delivery_finished_at,
                       owner_lost_at IS NOT NULL OR (
                           delivery_finished_at IS NULL AND runtime_id IS NOT NULL
                           AND NOT EXISTS (
                               SELECT 1 FROM metadata.app_members m
                                WHERE m.incarnation = e.runtime_id AND m.epoch = %s
                                  AND m.state IN ('ready', 'draining')
                                  AND m.expires_at > clock_timestamp()
                           )
                       ) AS lost
                  FROM schemii.console_executions e
                 WHERE owner_id = %s AND id = %s
            """,
                (self.ref.epoch, actor, key),
            )
            row = cursor.fetchone()
        if not row:
            raise ConsoleServiceError(
                404, "console_execution_not_found", "Console execution was not found"
            )
        outcome: StopStatus
        if row["lost"] or row["error_code"] == "console_execution_interrupted":
            outcome = "unconfirmed"
        elif row["status"] == "cancelled" and row["delivery_finished_at"] is not None:
            outcome = "confirmed"
        elif row["delivery_finished_at"] is not None:
            if not row["cancel_requested"] or (
                row["stop_requested_at"] is not None
                and row["delivery_finished_at"] < row["stop_requested_at"]
            ):
                outcome = "completed"
            elif row["stop_observed_at"] is not None:
                outcome = "confirmed"
            else:
                outcome = "unconfirmed"
        elif row["cancel_requested"]:
            outcome = "requested"
        else:
            outcome = "active"
        return row["workspace_id"], outcome

    def poll(self, handles: tuple[Handle, ...]) -> dict[Handle, Intent]:
        # One indexed batch. A deleted receipt or different generation is a
        # missing handle. The caller shuts down that exact local operation.
        ids = [key.id for key in handles]
        with self._open(self.control) as cursor:
            cursor.execute(
                """
                SELECT id, generation, cancel_requested AND stop_observed_at IS NULL AS pending,
                       ARRAY(SELECT r.id FROM schemii.console_results r
                              WHERE r.execution_id=e.id AND r.closed_at IS NOT NULL
                                AND r.close_observed_at IS NULL) AS closed
                  FROM schemii.console_executions e
                 WHERE e.runtime_id=%s AND e.id=ANY(%s)
                   AND e.owner_lost_at IS NULL
                UNION ALL
                SELECT id, generation, requested_at IS NOT NULL, ARRAY[]::text[]
                  FROM metadata.query_controls
                 WHERE runtime_id=%s AND id=ANY(%s)
                   AND finished_at IS NULL AND expires_at>clock_timestamp()
            """,
                (self.runtime_id, ids, self.runtime_id, ids),
            )
            return {
                Handle(row["id"], row["generation"]): Intent(
                    row["pending"], tuple(row["closed"])
                )
                for row in cursor.fetchall()
            }

    def publish(self, changes: dict[Handle, Observation]) -> None:
        """A signal only records observation. Finish waits for consumers to join."""
        with self._open(self.control) as cursor:
            cursor.execute(
                """
                UPDATE schemii.console_executions e
                   SET -- Only reconcile after native work and its receipt writer have joined.
                       status = CASE WHEN v.finished AND e.status IN ('reserved','running')
                                     THEN 'failed' ELSE e.status END,
                       error_code = CASE WHEN v.finished AND e.status IN ('reserved','running')
                                     THEN 'console_execution_interrupted' ELSE e.error_code END,
                       error_message = CASE WHEN v.finished AND e.status IN ('reserved','running')
                                     THEN CASE WHEN e.status = 'reserved' THEN 'The query was not dispatched.'
                                               ELSE 'Execution ended without a confirmed result.' END
                                     ELSE e.error_message END,
                       revision = e.revision + (v.finished AND e.status IN ('reserved','running'))::int,
                       updated_at = CASE WHEN v.finished AND e.status IN ('reserved','running')
                                     THEN clock_timestamp() ELSE e.updated_at END,
                       stop_observed_at = CASE WHEN v.stopped AND e.cancel_requested
                          THEN coalesce(e.stop_observed_at,clock_timestamp()) ELSE e.stop_observed_at END,
                       delivery_finished_at = CASE WHEN v.finished
                          THEN coalesce(e.delivery_finished_at,clock_timestamp()) ELSE e.delivery_finished_at END
                  FROM unnest(%s::text[],%s::uuid[],%s::boolean[],%s::boolean[])
                       AS v(id,generation,stopped,finished)
                 WHERE e.runtime_id=%s AND e.id=v.id AND e.generation=v.generation
                   AND e.owner_lost_at IS NULL AND
                     ((v.stopped AND e.cancel_requested AND e.stop_observed_at IS NULL)
                      OR (v.finished AND e.delivery_finished_at IS NULL))
            """,
                (
                    [k.id for k in changes],
                    [k.generation for k in changes],
                    [c.stopped for c in changes.values()],
                    [c.finished for c in changes.values()],
                    self.runtime_id,
                ),
            )
            closed = [
                (k.id, k.generation, result)
                for k, c in changes.items()
                for result in c.closed
            ]
            if closed:
                cursor.execute(
                    """
                    UPDATE schemii.console_results r SET close_observed_at=clock_timestamp()
                      FROM schemii.console_executions e,
                           unnest(%s::text[],%s::uuid[],%s::text[]) AS v(id,generation,result)
                     WHERE e.id=v.id AND e.generation=v.generation AND e.runtime_id=%s
                       AND r.execution_id=e.id AND r.id=v.result
                       AND r.closed_at IS NOT NULL AND r.close_observed_at IS NULL
                """,
                    (*map(list, zip(*closed)), self.runtime_id),
                )
