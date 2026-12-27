"""Immutable, one-invocation reviews for managed working files."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import re
from typing import Any
from uuid import UUID

from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import TargetOperation
from schemii.common.backends.files import WorkingError
from schemii.common.backends.working import WorkingFile
from schemii.common.connections.operations import TargetBinding, required_grants
from schemii.common.metadata.database import METADATA_FAILURES
from schemii.schemii.working_claims import Factory, Receipt
from schemii.schemii.workspaces import snapshot_store


def _digest(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


@dataclass(frozen=True, slots=True, repr=False)
class WorkingReview:
    """The id is also the provider invocation id. Only the server builds plans."""

    id: UUID
    binding: TargetBinding
    workspace_id: str
    revision: int
    source_fingerprint: str
    design_fingerprint: str | None
    role_id: str
    operation: TargetOperation
    file: WorkingFile
    plan_digest: str
    batch_digest: str | None

    def __post_init__(self) -> None:
        if (
            type(self.operation) is not TargetOperation
            or type(self.revision) is not int
            or not 1 <= self.revision < 2**31
            or type(self.role_id) is not str
            or not 0 < len(self.role_id) <= 256
            or type(self.file) is not WorkingFile
            or self.binding.identity.resource.parts != (self.file.resource,)
            or not _digest(self.source_fingerprint)
            or not _digest(self.plan_digest)
            or (
                not _digest(self.batch_digest)
                if self.operation is TargetOperation.BULK_IMPORT
                else self.batch_digest is not None
            )
            or (
                self.design_fingerprint is not None
                and not _digest(self.design_fingerprint)
            )
            or (self.destructive and self.design_fingerprint is None)
        ):
            raise WorkingError("working_invalid")
        Receipt(self.binding, self.id, self.operation, self.workspace_id, self.digest)

    @property
    def destructive(self) -> bool:
        return self.operation is TargetOperation.MIGRATION_APPLY

    def canonical(self) -> bytes:
        # The native digest binds the exact mappings, before/after evidence,
        # capacity and backup generation or ordered typed payload. No row data.
        document = dict(
            asdict(self),
            version=1,
            id=str(self.id),
            operation=self.operation.value,
            destructive=self.destructive,
        )
        content = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        if len(content) > 4096:
            raise WorkingError("working_limit")
        return content

    @property
    def digest(self) -> str:
        return sha256(self.canonical()).hexdigest()


def _read(cursor: Any, actor_id: str, review_id: UUID) -> WorkingReview:
    cursor.execute(
        """
        SELECT workspace_id, digest, envelope::text AS content FROM schemii.working_reviews
        WHERE id = %s AND actor_id = %s
        """,
        (review_id, actor_id),
    )
    row = cursor.fetchone()
    if row is None:
        raise WorkingError("working_denied")
    # Obtain binding from the workspace's immutable source, then authenticate
    # every field against the stored canonical representation.
    current = snapshot_store.summary(cursor, actor_id, row["workspace_id"])
    try:
        doc = json.loads(row["content"])
        review = WorkingReview(
            review_id,
            current.binding,
            current.id,
            doc["revision"],
            doc["source_fingerprint"],
            doc["design_fingerprint"],
            doc["role_id"],
            TargetOperation(doc["operation"]),
            WorkingFile(**doc["file"]),
            doc["plan_digest"],
            doc["batch_digest"],
        )
    except (KeyError, TypeError, ValueError, RecursionError):
        raise WorkingError("working_unavailable") from None
    if review.canonical() != row["content"].encode() or review.digest != row["digest"]:
        raise WorkingError("working_stale")
    return review


class WorkingRepository:
    """All locks use the caller's metadata database. Never open a target here."""

    def __init__(self, factory: Factory, auth: AuthService, session: WriteSession):
        self._factory = factory
        self._auth = auth
        self._session = session

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        if (
            self._factory is None
            or not self._auth.enabled
            or self._auth.store.factory is not self._factory
            or type(self._session) is not WriteSession
        ):
            raise WorkingError("working_unavailable")
        try:
            with self._factory() as connection, connection.cursor() as cursor:
                if connection.autocommit:
                    raise WorkingError("working_unavailable")
                yield cursor
        except METADATA_FAILURES:
            raise WorkingError("working_unavailable") from None

    @contextmanager
    def _authorized(
        self,
        cursor: Any,
        review: WorkingReview,
        *,
        historical: bool = False,
        preview: bool = False,
        also: tuple[TargetOperation, ...] = (),
    ) -> Iterator[None]:
        binding = review.binding
        operation = (
            TargetOperation.MIGRATION_REVIEW
            if preview and review.destructive
            else review.operation
        )
        snapshot_store.lock_profile(cursor, binding)
        saved = snapshot_store.summary(
            cursor, binding.actor_id, review.workspace_id, lock="share"
        )
        binding.require_current(saved.binding)
        with self._session.pin_working(
            self._auth,
            cursor,
            binding,
            role_id=review.role_id,
            required=required_grants(binding.product, (operation, *also)),
        ) as recheck:
            if saved.fingerprint != review.source_fingerprint:
                raise WorkingError("working_stale")
            if not historical:
                cursor.execute(
                    """
                    SELECT 1 FROM schemii.snapshot_workspaces
                    WHERE id = %s AND owner_id = %s AND revision = %s
                      AND (desired_design ->> 'fingerprint') IS NOT DISTINCT FROM %s
                    """,
                    (
                        review.workspace_id,
                        binding.actor_id,
                        review.revision,
                        review.design_fingerprint,
                    ),
                )
                if cursor.fetchone() is None:
                    raise WorkingError("working_stale")
            yield
            recheck()

    def save(self, review: WorkingReview) -> None:
        with (
            self._transaction() as cursor,
            self._authorized(cursor, review, preview=True),
        ):
            cursor.execute(
                """
                INSERT INTO schemii.working_reviews (id, actor_id, workspace_id, digest, envelope)
                VALUES (%s, %s, %s, %s, %s::json)
                ON CONFLICT DO NOTHING
                """,
                (
                    review.id,
                    review.binding.actor_id,
                    review.workspace_id,
                    review.digest,
                    review.canonical().decode(),
                ),
            )
            if cursor.rowcount != 1:
                raise WorkingError("working_stale")

    def load(self, actor_id: str, review_id: UUID) -> WorkingReview:
        """Status survives retirement and later layout revisions. Grants must still hold."""
        with self._transaction() as cursor:
            review = _read(cursor, actor_id, review_id)
            with self._authorized(cursor, review, historical=True):
                return review

    @contextmanager
    def approval_reader(
        self, review: WorkingReview, operations: tuple[TargetOperation, ...]
    ) -> Iterator[Any]:
        """Authorize the historical review and the assistant action on the same role."""
        with (
            self._transaction() as cursor,
            self._authorized(cursor, review, historical=True, also=operations),
        ):
            yield cursor

    def pin(self, cursor: Any, review: WorkingReview, *, confirmed: bool) -> None:
        """Use only the claim's already-open final profile and authority transaction."""
        if (
            cursor is None
            or cursor.connection.autocommit
            or confirmed is not review.destructive
        ):
            raise WorkingError("working_denied")
        if _read(cursor, review.binding.actor_id, review.id) != review:
            raise WorkingError("working_stale")
        with self._authorized(cursor, review):
            cursor.execute(
                """
                INSERT INTO schemii.working_approvals (operation_id, confirmed)
                SELECT operation_id, %s FROM schemii.working_outcomes
                WHERE operation_id = %s AND review_digest = %s AND outcome = 'uncertain'
                  AND nonce IS NOT NULL AND intended_digest IS NOT NULL
                ON CONFLICT DO NOTHING
                """,
                (confirmed, review.id, review.digest),
            )
            if cursor.rowcount != 1:
                raise WorkingError("working_denied")

    def record_disposition(
        self,
        actor_id: str,
        operation_id: UUID,
        replacement_review_id: UUID,
        evidence_digest: str,
    ) -> None:
        """Audit a distinct, freshly reviewed recovery. The original stays quarantined."""
        if not _digest(evidence_digest):
            raise WorkingError("working_invalid")
        with self._transaction() as cursor:
            if not self._auth.lock_capability(cursor, actor_id, PROVISION_CAPABILITY):
                raise WorkingError("working_denied")
            self._session.require_on_cursor(cursor, actor_id, pin=True)
            fresh = _read(cursor, actor_id, replacement_review_id)
            with self._authorized(cursor, fresh):
                # Serialize against an active native commit. Read state again on
                # a fresh statement snapshot after BOTH old and new locks.
                cursor.execute(
                    "SELECT 1 FROM schemii.working_outcomes WHERE operation_id = %s FOR UPDATE",
                    (operation_id,),
                )
                if cursor.fetchone() is None:
                    raise WorkingError("working_stale")
                cursor.execute(
                    "SELECT schemii.lock_working_target(%s, %s, %s, %s)",
                    (
                        fresh.file.resource,
                        fresh.file.device,
                        fresh.file.inode,
                        fresh.file.birth,
                    ),
                )
                self._record(cursor, operation_id, fresh, evidence_digest)

    @staticmethod
    def _record(
        cursor: Any, original: UUID, fresh: WorkingReview, evidence: str
    ) -> None:
        file = fresh.file
        cursor.execute(
            """
            INSERT INTO schemii.working_dispositions
                (operation_id, replacement_review_id, actor_id, evidence_digest)
            SELECT o.operation_id, r.id, r.actor_id, %s
            FROM schemii.working_outcomes o
            JOIN schemii.working_reviews r ON r.id = %s
            JOIN schemii.snapshot_workspaces w ON w.id = r.workspace_id AND w.owner_id = r.actor_id
            JOIN metadata.postgres_connections p ON p.id = w.connection_id
                AND p.owner_id = w.connection_owner_id
            WHERE o.operation_id = %s AND o.outcome = 'uncertain' AND o.nonce IS NOT NULL
              AND r.created_at > o.claimed_at AND w.created_at > o.claimed_at
              AND p.created_at > o.claimed_at
              AND w.id IS DISTINCT FROM o.workspace_id AND p.id <> o.profile_id
              AND w.writable_id <> o.writable_id
              AND (o.device, o.inode, o.birth) <> (%s, %s, %s)
              AND NOT EXISTS (
                  SELECT FROM schemii.working_outcomes prior
                  WHERE prior.writable_id = w.writable_id
                     OR (prior.device, prior.inode, prior.birth) = (%s, %s, %s)
                     OR (prior.nonce IS NULL AND prior.outcome = 'uncertain')
              )
            ON CONFLICT DO NOTHING
            """,
            (
                evidence,
                fresh.id,
                original,
                file.device,
                file.inode,
                file.birth,
                file.device,
                file.inode,
                file.birth,
            ),
        )
        if cursor.rowcount != 1:
            raise WorkingError("working_stale")
        cursor.execute(
            """
            INSERT INTO metadata.auth_audit (actor_id, action, target_id)
            VALUES (%s, 'working_isolated_recovery', %s)
            """,
            (fresh.binding.actor_id, str(original)),
        )
