"""PostgreSQL receipts shared by every writer of a managed working file."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

from schemii.common.backends import TargetOperation
from schemii.common.backends.files import WorkingError
from schemii.common.backends.working import WorkingFile
from schemii.common.connections.operations import TargetBinding
from schemii.common.metadata.database import METADATA_FAILURES

from .workspaces import snapshot_store
from .workspaces.snapshot_models import valid_diagram_binding

if TYPE_CHECKING:
    from schemii.common.metadata.custody import CustodyPin

Outcome = Literal[
    "committed", "uncertain", "busy", "validation", "stale", "revoked", "rolled_back"
]
Factory = Callable[[], Any] | None


class ReservationBusy(Exception):
    """A different claim blocked this write and its rejection is durable."""


@dataclass(slots=True)
class WorkingAttempt:
    """One approval starts outside the writer. Only a fresh claim can restore that proof."""

    operation_id: UUID
    unreserved: bool = True


def _digest(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


@dataclass(frozen=True, slots=True, repr=False)
class Receipt:
    binding: TargetBinding
    operation_id: UUID
    operation: TargetOperation
    workspace_id: str | None
    review_digest: str | None

    def __post_init__(self) -> None:
        if (
            not valid_diagram_binding(self.binding.actor_id, self.binding)
            or self.binding.identity.role != "working"
            or type(self.operation_id) is not UUID
        ):
            raise WorkingError("working_denied")
        if self.operation is TargetOperation.UPDATE_ROW:
            if self.workspace_id is not None or self.review_digest is not None:
                raise WorkingError("working_denied")
        elif (
            self.operation
            not in (TargetOperation.MIGRATION_APPLY, TargetOperation.BULK_IMPORT)
            or type(self.workspace_id) is not str
            or not re.fullmatch(r"sw_[0-9a-f]{32}", self.workspace_id)
            or not _digest(self.review_digest)
        ):
            raise WorkingError("working_denied")

    def values(self) -> tuple[object, ...]:
        identity = self.binding.identity
        return (
            self.operation_id,
            self.binding.actor_id,
            identity.profile_id,
            identity.revision,
            self.operation.value,
            self.workspace_id,
            self.review_digest,
        )

    def lookup(
        self, factory: Factory, fingerprint: bytes | None = None
    ) -> Outcome | None:
        """The caller checked today's grant. A replay need not open a retired file."""
        with _cursor(factory, reading=True) as cursor:
            cursor.execute(
                """
                SELECT request_fingerprint, outcome,
                       (actor_id = %s AND profile_id = %s AND revision = %s
                        AND operation = %s AND workspace_id IS NOT DISTINCT FROM %s
                        AND review_digest IS NOT DISTINCT FROM %s) AS matches
                FROM schemii.working_outcomes WHERE operation_id = %s
                """,
                (*self.values()[1:], self.operation_id),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        if fingerprint is not None and (
            not row["matches"] or row["request_fingerprint"] != fingerprint
        ):
            raise WorkingError("working_stale")
        return row["outcome"] if row["matches"] else None


@contextmanager
def _cursor(factory: Factory, *, reading: bool = False) -> Iterator[Any]:
    if factory is None:
        raise WorkingError("working_unavailable")
    try:
        with factory() as connection, connection.cursor() as cursor:
            if connection.autocommit:
                raise WorkingError("working_unavailable")
            yield cursor
    except METADATA_FAILURES:
        code = "working_unavailable" if reading else "working_uncertain"
        raise WorkingError(code) from None


def require_clear(cursor: Any, files: tuple[WorkingFile, ...]) -> None:
    """Check the whole retiring store, including unrelated aliases and legacy rows."""
    cursor.execute(
        """
        SELECT 1 FROM schemii.working_outcomes o
         WHERE o.outcome='uncertain' AND (
               o.nonce IS NULL OR o.writable_id = ANY(%s)
               OR EXISTS (
                   SELECT FROM unnest(%s::numeric[],%s::numeric[],%s::text[]) f(device,inode,birth)
                    WHERE (o.device,o.inode,o.birth)=(f.device,f.inode,f.birth)
               )
         ) LIMIT 1
        """,
        (
            [f.resource for f in files], [f.device for f in files],
            [f.inode for f in files], [f.birth for f in files],
        ),
    )
    if cursor.fetchone():
        raise WorkingError("working_uncertain")


class WorkingClaim:
    """One synchronous invocation. The provider owns native transaction proof."""

    def __init__(
        self,
        factory: Factory,
        receipt: Receipt,
        fingerprint: bytes,
        expected_file: WorkingFile | None,
        pin_review: Callable[[Any], None] | None,
    ):
        if receipt.workspace_id is not None:
            if type(expected_file) is not WorkingFile or not callable(pin_review):
                raise WorkingError("working_denied")
        elif pin_review is not None:
            raise WorkingError("working_denied")
        self._factory = factory
        self._receipt = receipt
        self._fingerprint = fingerprint
        self._expected = expected_file
        self._pin_review = pin_review
        self._nonce = uuid4()
        self._file: WorkingFile | None = None
        self._custody: CustodyPin | None = None
        self._start: str | None = None
        self._intent: str | None = None
        self._phase = "new"

    @property
    def reserved(self) -> bool:
        return self._file is not None

    def close(self, attempt: WorkingAttempt | None = None) -> None:
        # A missing reservation acknowledgement can hide a metadata commit.
        # Only the initial phase proves we never even attempted the INSERT.
        if attempt is not None:
            attempt.unreserved = (
                self._phase == "new" and self._receipt.operation_id == attempt.operation_id
            )
        self._phase = "closed"

    def reserve(
        self, binding: TargetBinding, operation: TargetOperation, file: WorkingFile,
        *, custody: CustodyPin | None = None,
    ) -> UUID:
        request = self._receipt
        request.binding.require_current(binding)
        if self._phase != "new" or request.operation is not operation:
            raise WorkingError("working_denied")
        self._phase = "reserving"
        if (
            type(file) is not WorkingFile
            or binding.identity.resource.parts != (file.resource,)
            or (self._expected is not None and file != self._expected)
        ):
            raise WorkingError("working_stale")
        with _cursor(self._factory) as cursor:
            if custody is not None:
                custody.pin(cursor, file, existing=False)
            snapshot_store.lock_profile(cursor, binding)
            if request.workspace_id is not None:
                workspace = snapshot_store.summary(
                    cursor, binding.actor_id, request.workspace_id, lock="share"
                )
                binding.require_current(workspace.binding)
            # Only the uncertain insert participates in the two file indexes.
            # A busy receipt must still clear the same ID, nonce and legacy
            # checks. It cannot replace another invocation or open a writer.
            for outcome in ("uncertain", "busy"):
                cursor.execute(
                    """
                    INSERT INTO schemii.working_outcomes
                        (operation_id, actor_id, profile_id, revision, operation, workspace_id,
                         review_digest, request_fingerprint, nonce, store_id, writable_id,
                         device, inode, birth, outcome, storage_authority, custody_generation)
                    SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    WHERE NOT EXISTS (
                        SELECT FROM schemii.working_outcomes
                        WHERE nonce IS NULL AND outcome = 'uncertain'
                    )
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        *request.values(),
                        self._fingerprint,
                        self._nonce,
                        file.store,
                        file.resource,
                        file.device,
                        file.inode,
                        file.birth,
                        outcome,
                        custody.holder.stamp.authority if custody else None,
                        custody.holder.stamp.generation if custody else None,
                    ),
                )
                if cursor.rowcount == 1:
                    break
                if cursor.rowcount != 0:
                    raise WorkingError("working_uncertain")
            else:
                raise WorkingError("working_uncertain")
        # Neither result is definitive until PostgreSQL acknowledges commit.
        if outcome == "busy":
            raise ReservationBusy()
        self._file = file
        self._custody = custody
        self._phase = "reserved"
        return self._nonce

    def _lock(self, cursor: Any) -> None:
        file = self._file
        if file is None or cursor is None or cursor.connection.autocommit:
            raise WorkingError("working_uncertain")
        if self._custody is not None:
            self._custody.pin(cursor, file)
        cursor.execute(
            """
            SELECT 1 FROM schemii.working_outcomes
            WHERE operation_id = %s AND nonce = %s AND outcome = 'uncertain'
              AND store_id = %s AND writable_id = %s AND device = %s AND inode = %s AND birth = %s
              AND storage_authority IS NOT DISTINCT FROM %s
              AND custody_generation IS NOT DISTINCT FROM %s
              AND started_digest IS NOT DISTINCT FROM %s
              AND intended_digest IS NOT DISTINCT FROM %s
            FOR UPDATE SKIP LOCKED
            """,
            (
                self._receipt.operation_id,
                self._nonce,
                file.store,
                file.resource,
                file.device,
                file.inode,
                file.birth,
                self._custody.holder.stamp.authority if self._custody else None,
                self._custody.holder.stamp.generation if self._custody else None,
                self._start,
                self._intent,
            ),
        )
        if cursor.fetchone() is None:
            raise WorkingError("working_uncertain")

    def _update(self, cursor: Any, sql: str, value: str) -> None:
        self._lock(cursor)
        cursor.execute(sql, (value, self._receipt.operation_id, self._nonce))
        if cursor.rowcount != 1:
            raise WorkingError("working_uncertain")

    def started(self, file: WorkingFile, evidence: str) -> None:
        if self._phase != "reserved" or file != self._file or not _digest(evidence):
            raise WorkingError("working_uncertain")
        with _cursor(self._factory) as cursor:
            self._update(
                cursor,
                """UPDATE schemii.working_outcomes SET started_digest = %s
                   WHERE operation_id = %s AND nonce = %s AND outcome = 'uncertain'""",
                evidence,
            )
        self._start = evidence
        self._phase = "started"

    def committing(self, file: WorkingFile, evidence: str) -> None:
        if self._phase != "started" or file != self._file or not _digest(evidence):
            raise WorkingError("working_uncertain")
        with _cursor(self._factory) as cursor:
            self._update(
                cursor,
                """UPDATE schemii.working_outcomes SET intended_digest = %s
                   WHERE operation_id = %s AND nonce = %s AND outcome = 'uncertain'""",
                evidence,
            )
        self._intent = evidence
        self._phase = "committing"

    def pin(self, cursor: Any) -> None:
        if self._phase != "committing":
            raise WorkingError("working_denied")
        try:
            self._lock(cursor)
            # Disposition takes this same row lock. A separate statement sees
            # a decision committed after the locking statement's snapshot.
            cursor.execute(
                "SELECT 1 FROM schemii.working_dispositions WHERE operation_id = %s",
                (self._receipt.operation_id,),
            )
            if cursor.fetchone() is not None:
                raise WorkingError("working_uncertain")
            if self._pin_review is not None:
                self._pin_review(cursor)
        except METADATA_FAILURES:
            raise WorkingError("working_uncertain") from None
        self._phase = "pinned"

    def committed(self, file: WorkingFile, nonce: UUID) -> None:
        if self._phase != "pinned" or file != self._file or nonce != self._nonce:
            raise WorkingError("working_uncertain")
        self._phase = "committed"

    def rolled_back(self) -> None:
        if self._phase not in ("reserved", "started", "committing", "pinned"):
            raise WorkingError("working_uncertain")
        self._phase = "rolled_back"

    def finish(self, outcome: Outcome) -> Outcome:
        """Any missing evidence, lost acknowledgement or stale transition keeps the fence."""
        if outcome == "uncertain":
            return outcome
        required = "committed" if outcome == "committed" else "rolled_back"
        if self._phase != required:
            return "uncertain"
        with _cursor(self._factory) as cursor:
            self._update(
                cursor,
                """UPDATE schemii.working_outcomes SET outcome = %s
                   WHERE operation_id = %s AND nonce = %s AND outcome = 'uncertain'""",
                outcome,
            )
        return outcome
