"""Replay durable outcomes before opening a working file, including after retirement."""

from collections.abc import Callable
from hashlib import sha256
from typing import Any
from uuid import UUID

from schemii.common.auth.sessions import SessionEndedError
from schemii.common.backends import TargetOperation
from schemii.common.backends.files import SnapshotReadError, WorkingError
from schemii.common.backends.working import WorkingIdentity, WorkingWrite
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemii.working_claims import Factory, Outcome, Receipt, ReservationBusy, WorkingAttempt, WorkingClaim

_FAILURES: dict[str, Outcome] = {
    "working_busy": "busy",
    "working_invalid": "validation",
    "working_limit": "validation",
    "working_stale": "stale",
    "working_backup_required": "stale",
    "working_denied": "revoked",
    "working_cancelled": "rolled_back",
    "working_rolled_back": "rolled_back",
    "working_timeout": "rolled_back",
}


class WorkingOutcomes:
    """The callback owns one complete authorized operation, including provider exit."""

    def __init__(self, factory: Factory):
        self.factory = factory

    def status(
        self,
        binding: TargetBinding,
        operation_id: UUID,
        *,
        operation: TargetOperation = TargetOperation.UPDATE_ROW,
        workspace_id: str | None = None,
        review_digest: str | None = None,
    ) -> Outcome:
        receipt = Receipt(binding, operation_id, operation, workspace_id, review_digest)
        return receipt.lookup(self.factory) or "uncertain"

    def save(
        self,
        binding: TargetBinding,
        operation_id: UUID,
        request: bytes,
        update: Callable[[WorkingWrite], object],
        *,
        operation: TargetOperation = TargetOperation.UPDATE_ROW,
        workspace_id: str | None = None,
        review_digest: str | None = None,
        expected_file: WorkingIdentity | None = None,
        pin_review: Callable[[Any], None] | None = None,
        attempt: WorkingAttempt | None = None,
    ) -> Outcome:
        receipt = Receipt(binding, operation_id, operation, workspace_id, review_digest)
        fingerprint = sha256(request).digest()
        previous = receipt.lookup(self.factory, fingerprint)
        if previous is not None:
            return previous

        claim = WorkingClaim(self.factory, receipt, fingerprint, expected_file, pin_review)
        try:
            outcome = self._run(claim, update)
            if not claim.reserved:
                raise WorkingError("working_denied")
            return claim.finish(outcome)
        except ReservationBusy:
            return "busy"
        except WorkingError as error:
            if error.code != "working_uncertain":
                raise
            if claim.reserved:
                return "uncertain"
            # Another invocation may have won between lookup and INSERT.
            previous = receipt.lookup(self.factory, fingerprint)
            if previous is not None:
                return previous
            raise
        finally:
            claim.close(attempt)

    @staticmethod
    def _run(
        claim: WorkingClaim, update: Callable[[WorkingWrite], object]
    ) -> Outcome:
        try:
            update(claim)
        except TargetChangedError:
            if not claim.reserved:
                raise
            return "stale"
        except (ConnectionNotFoundError, SessionEndedError):
            if not claim.reserved:
                raise
            return "revoked"
        except (WorkingError, SnapshotReadError) as error:
            if not claim.reserved:
                raise
            code = error.code.replace("snapshot_", "working_")
            return _FAILURES.get(code, "uncertain")
        return "committed"
