"""Durable one-shot SQLite edits. Only the initial claimant may run the update."""

from collections.abc import Callable
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from schemii.common.auth.sessions import SessionEndedError
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.sqlite.errors import WorkingError
from schemii.common.sqlite.reader import SnapshotReadError

Outcome = Literal[
    "committed", "uncertain", "busy", "validation", "stale", "revoked", "rolled_back"
]

_FAILURES: dict[str, Outcome] = {
    "working_busy": "busy",
    "working_invalid": "validation",
    "working_limit": "validation",
    "working_stale": "stale",
    "working_denied": "revoked",
    "working_cancelled": "rolled_back",
    "working_rolled_back": "rolled_back",
    "working_timeout": "rolled_back",
}


class WorkingOutcomes:
    """Never hold a metadata transaction open while waiting for a SQLite writer."""

    def __init__(self, factory: Callable[[], Any] | None):
        self.factory = factory

    def _connection(self) -> Any:
        # An in-process fallback would forget the claim on restart.
        if self.factory is None:
            raise WorkingError("working_unavailable")
        return self.factory()

    def status(
        self,
        binding: TargetBinding,
        operation_id: UUID,
        *,
        fingerprint: bytes | None = None,
    ) -> Outcome:
        with self._connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT request_fingerprint, outcome FROM schemii.working_outcomes
                WHERE operation_id = %s AND actor_id = %s AND profile_id = %s AND revision = %s
                """,
                (
                    operation_id,
                    binding.actor_id,
                    binding.identity.profile_id,
                    binding.identity.revision,
                ),
            )
            record = cursor.fetchone()
        if fingerprint is not None and (
            record is None or record["request_fingerprint"] != fingerprint
        ):
            raise WorkingError("working_stale")
        return record["outcome"] if record else "uncertain"

    def save(
        self,
        binding: TargetBinding,
        operation_id: UUID,
        request: bytes,
        update: Callable[[], object],
    ) -> Outcome:
        fingerprint = sha256(request).digest()
        with self._connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO schemii.working_outcomes
                    (operation_id, actor_id, profile_id, revision, request_fingerprint)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (operation_id) DO NOTHING
                """,
                (
                    operation_id,
                    binding.actor_id,
                    binding.identity.profile_id,
                    binding.identity.revision,
                    fingerprint,
                ),
            )
            claimed = cursor.rowcount == 1
        if not claimed:
            return self.status(binding, operation_id, fingerprint=fingerprint)

        # A crash or an unclassified failure at any point leaves the durable
        # outcome uncertain. Matching row values can never prove a commit.
        outcome: Outcome
        try:
            update()
        except TargetChangedError:
            outcome = "stale"
        except (ConnectionNotFoundError, SessionEndedError):
            outcome = "revoked"
        except (WorkingError, SnapshotReadError) as error:
            code = error.code.replace("snapshot_", "working_")
            outcome = _FAILURES.get(code, "uncertain")
        else:
            outcome = "committed"

        if outcome != "uncertain":
            with self._connection() as connection, connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE schemii.working_outcomes SET outcome = %s WHERE operation_id = %s",
                    (outcome, operation_id),
                )
        return outcome
