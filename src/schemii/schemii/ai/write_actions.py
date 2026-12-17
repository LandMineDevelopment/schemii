"""Explicitly authorized SQL batches use the Console's transaction boundary."""
import logging
from secrets import token_hex
from pydantic import Field

from schemii.common.api.models import ApiModel
from schemii.common.ai.targets import check_source
from schemii.common.connections.operations import TargetOperation
from schemii.common.postgres.console.models import (
    ConsoleTransactionCreate, ConsoleTransactionExecutionCreate, ConsoleTransactionCommand,
)


class WriteBatch(ApiModel):
    statements: list[str] = Field(min_length=1, max_length=1000)


def execute_write(services, owner, workspace_id, workspace_revision, action, *, expected=None, is_authorized=lambda: True, sources=None):
    access = services.connections.for_product("schemii")

    def check(binding):
        workspace = services.workspaces.get(owner, workspace_id)
        return check_source(access, owner, workspace, TargetOperation.AI_WRITE, expected=binding)

    binding = check(expected)
    console = services.console
    settings = console.settings(owner)
    transaction = console.create_transaction(owner, workspace_id, ConsoleTransactionCreate(
        console_id="con_" + token_hex(16), expected_workspace_revision=workspace_revision,
        expected_settings_revision=settings.revision), expected=binding)
    commit_attempted = False
    try:
        execution = console.reserve_transaction_execution(owner, workspace_id, transaction.id,
            ConsoleTransactionExecutionCreate(expected_revision=transaction.revision,
                statements=action["statements"]), **({"approved_sources": sources} if sources is not None else {}))
        try:
            check(binding)
        except Exception:
            # Rollback leaves an unclaimed execution blocking the workspace.
            # The owner can cancel this receipt even after losing target access.
            try:
                console.cancel_owned(owner, execution.id)
            except Exception:
                logging.getLogger(__name__).warning("Could not cancel the reserved assistant write")
            raise
        console.run_transaction(owner, execution.id)
        execution = console.get(owner, workspace_id, execution.id)
        current = console.get_transaction(owner, workspace_id, transaction.id)
        if execution.status != "succeeded" or not is_authorized():
            from .service import AiServiceError
            raise AiServiceError(422, "ai_write_failed", "The SQL batch failed; no commit was requested. Check the Console execution receipt.")
        check(binding)
        commit_attempted = True
        result = console.commit_transaction(owner, workspace_id, transaction.id,
            ConsoleTransactionCommand(expected_revision=current.revision))
        return {"transactionId": transaction.id, "executionId": execution.id,
                "commitOutcome": result.status, "liveDatabaseChanged": True if result.status == "committed" else None}
    except Exception as error:
        # Only roll back an open transaction; never retry an uncertain commit.
        # The shared commit boundary emits this only before COMMIT dispatch.
        if getattr(error, "code", None) == "postgres_console_cancelled":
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
