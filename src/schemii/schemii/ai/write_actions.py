"""Explicitly authorized SQL batches use the Console's transaction boundary."""
import logging
from secrets import token_hex
from pydantic import Field

from schemii.common.api.models import ApiModel
from schemii.common.api.errors import ApiProblem
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.backends.console import (
    ConsoleTransactionCreate, ConsoleTransactionExecutionCreate, ConsoleTransactionCommand,
)


class WriteBatch(ApiModel):
    statements: list[str] = Field(min_length=1, max_length=1000)


def execute_write(services, owner, workspace_id, workspace_revision, action, *, expected, is_authorized, sources):
    def check():
        if not is_authorized():
            raise ApiProblem(409, "ai_permission_changed", "The request was stopped or its permissions changed")

    check()
    console = services.console
    settings = console.settings(owner)
    transaction = console.create_transaction(owner, workspace_id, ConsoleTransactionCreate(
        console_id="con_" + token_hex(16), expected_workspace_revision=workspace_revision,
        expected_settings_revision=settings.revision), expected=expected, check_session=check)
    commit_attempted = False
    try:
        execution = console.reserve_transaction_execution(owner, workspace_id, transaction.id,
            ConsoleTransactionExecutionCreate(expected_revision=transaction.revision,
                statements=action["statements"]), approved_sources=sources, check_session=check)
        try:
            check()
        except Exception:
            # Rollback leaves an unclaimed execution blocking the workspace.
            # The owner can cancel this receipt even after losing target access.
            try:
                console.cancel_owned(owner, execution.id)
            except Exception:
                logging.getLogger(__name__).warning("Could not cancel the reserved assistant write")
            raise
        console.run_transaction(owner, execution.id, check_session=check)
        execution = console.get(owner, workspace_id, execution.id, check_session=check)
        current = console.get_transaction(owner, workspace_id, transaction.id, check_session=check)
        if execution.status != "succeeded":
            from .service import AiServiceError
            raise AiServiceError(422, "ai_write_failed", "The SQL batch failed; no commit was requested. Check the Console execution receipt.")
        check()
        commit_attempted = True
        result = console.commit_transaction(owner, workspace_id, transaction.id,
            ConsoleTransactionCommand(expected_revision=current.revision), check_session=check)
        return {"transactionId": transaction.id, "executionId": execution.id,
                "commitOutcome": result.status, "liveDatabaseChanged": True if result.status == "committed" else None}
    except Exception as error:
        # Only roll back an open transaction; never retry an uncertain commit.
        # The shared commit boundary emits this only before COMMIT dispatch.
        if getattr(error, "code", None) == ConsoleCancelledError.code:
            commit_attempted = False
        if not commit_attempted:
            try:
                current = console.get_transaction(owner, workspace_id, transaction.id)
                if current.status in {"open", "failed"}:
                    console.rollback_transaction(owner, workspace_id, transaction.id,
                        ConsoleTransactionCommand(expected_revision=current.revision))
            except Exception:
                # Preserve the initiating failure; Console owns recovery state.
                pass
        raise
