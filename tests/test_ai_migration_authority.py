"""An assistant submission stays bound to its approved target until commit."""

import json
from contextlib import contextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from schemii.common.admin_config import AdminConfig
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.common.postgres.errors import PostgresCommitUncertainError
from schemii.schemii.ai.actions import MigrationApplyAction
from schemii.schemii.ai.models import AiCapabilities, SchemiiProposalExecutionCreate
from schemii.schemii.ai.repository import AiConflictError, InMemoryAiRepository
from schemii.schemii.ai.service import AiService
from schemii.schemii.migrations.models import (
    MigrationExecutionCreate,
    MigrationReconciliationRequest,
    MigrationStep,
)
from schemii.schemii.migrations.repository import PostgresMigrationRepository
from schemii.schemii.migrations.service import MigrationServiceError
from tests.test_migration_execution import (
    OWNER_ID,
    TARGET_IDENTITY,
    WORKER_ID,
    WORKSPACE_ID,
    _SuccessfulGateway,
    _catalog,
    _managed_review,
)
from tests.test_postgres_gateway import FakeConnection, _migration_target


def assistant_apply(service, actor, plan):
    return _submission(
        service,
        actor,
        plan.workspace_id,
        "schemii_apply_migration",
        {"plan_id": plan.id, "review_digest": plan.review_digest},
    )


def _submission(service, actor, workspace, name, arguments):
    services = SimpleNamespace(
        admin_config=AdminConfig(),
        connections=service._connections._connections,
        workspaces=service._workspaces,
        designs=service._designs,
        migrations=service,
    )
    repo = InMemoryAiRepository()
    ai = AiService(repo, None, services)
    chat = repo.create_chat(
        actor,
        workspace,
        "Migration",
        "provider",
        "model",
        AiCapabilities(migration_apply=True),
    )
    turn, _ = repo.create_turn(actor, chat.id, "Apply", None, 4, 2, 100)
    proposal = ai._save_tool_proposal(actor, chat, turn.id, name, arguments)
    approval = SchemiiProposalExecutionCreate(
        expected_chat_revision=chat.revision,
        expected_proposal_revision=proposal.revision,
        proposal_digest=proposal.digest,
        confirmed=True,
    )
    return SimpleNamespace(
        execute=lambda: ai.execute(actor, chat.id, proposal.id, approval),
        receipts=lambda: repo.list_operations(actor, chat.id),
        proposal=proposal,
    )


def _disable(monkeypatch, operation):
    monkeypatch.setattr(
        PostgresAdapter, "operations", PostgresAdapter.operations - {operation}
    )


@pytest.mark.parametrize(
    "operation", [TargetOperation.AI_WRITE, TargetOperation.AI_READ]
)
@pytest.mark.parametrize("when", ["entry", "workspace_lock"])
def test_lost_assistant_access_during_reservation_never_claims_plan(
    monkeypatch, operation, when
):
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    approved = assistant_apply(service, OWNER_ID, plan)

    if when == "entry":
        reserve = service.execution_coordinator.reserve

        def revoke_then_reserve(*args, **kwargs):
            _disable(monkeypatch, operation)
            return reserve(*args, **kwargs)

        monkeypatch.setattr(
            service.execution_coordinator, "reserve", revoke_then_reserve
        )
        monkeypatch.setattr(
            repository,
            "reserve_execution",
            Mock(side_effect=AssertionError("entered writer")),
        )
    else:

        @contextmanager
        def wait_for_workspace(*_):
            _disable(monkeypatch, operation)
            yield

        repository.set_workspace_claim_guard(wait_for_workspace)

    with pytest.raises(MigrationServiceError) as denied:
        approved.execute()
    assert denied.value.code == "target_operation_unsupported"
    assert repository.get_plan(OWNER_ID, plan.id).plan.status == "reviewable"
    assert not repository.list_executions(OWNER_ID, WORKSPACE_ID, 1)
    assert service.execution_coordinator.claim_next(WORKER_ID) is None
    assert gateway.execution_calls == 0
    (receipt,) = approved.receipts()
    assert receipt.status == "failed" and receipt.result_summary is None


@pytest.mark.parametrize(
    "operation", [TargetOperation.AI_WRITE, TargetOperation.AI_READ]
)
@pytest.mark.parametrize("when", ["queue", "resolution", "writer_lock", "commit"])
def test_worker_rechecks_assistant_before_target_ddl_and_commit(
    monkeypatch, operation, when
):
    gateway, factory, _ = _migration_target()
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, repository, _, plan = _managed_review(gateway)
    record = repository.get_plan(OWNER_ID, plan.id)
    step = MigrationStep(
        index=1,
        object_kind="table",
        object_path="table",
        operation="check",
        sql="/* reviewed */ SELECT 1",
        destructive=False,
        requires_lock=True,
    )
    repository.create_plan(
        replace(record, plan=plan.model_copy(update={"steps": [step]}))
    )
    approved = assistant_apply(service, OWNER_ID, plan)
    receipt = approved.execute()
    assert receipt.result_summary["status"] == "reserved"
    with pytest.raises(AiConflictError):
        approved.execute()
    # An idempotent human lookup must not strip the original assistant requirement.
    request = MigrationExecutionCreate(review_digest=plan.review_digest)
    assert (
        service.create_execution(OWNER_ID, plan.id, request).id == receipt.resource_id
    )
    before = len(factory.connections)
    if when == "queue":
        _disable(monkeypatch, operation)
    elif when == "resolution":
        profiles = service._connections._connections._repository
        resolve = profiles.resolve

        def waited(*args):
            resolved = resolve(*args)
            _disable(monkeypatch, operation)
            return resolved

        monkeypatch.setattr(profiles, "resolve", waited)
    else:
        rows_for = FakeConnection.rows_for

        def revoke(connection, query):
            if (when == "writer_lock" and "pg_advisory_xact_lock" in query) or (
                when == "commit" and query == step.sql
            ):
                _disable(monkeypatch, operation)
            return rows_for(connection, query)

        monkeypatch.setattr(FakeConnection, "rows_for", revoke)

    worker = service.execution_coordinator
    work = worker.claim_next(WORKER_ID)
    assert work.kind == "execute"
    terminal = worker.process(work)
    assert (terminal.status, terminal.commit_outcome) == ("failed", "rolled_back")
    assert terminal.error_code == "target_operation_unsupported"
    assert worker.claim_next(WORKER_ID) is None
    if when in {"queue", "resolution"}:
        assert len(factory.connections) == before
    else:
        connection = factory.connections[-1]
        assert (
            connection.closed and connection.rollbacks == 1 and not connection.commits
        )
        assert any(q == step.sql for q, _ in connection.executed) == (when == "commit")


@pytest.mark.parametrize(
    "operation",
    [
        TargetOperation.AI_READ,
        TargetOperation.AI_WRITE,
        TargetOperation.MIGRATION_APPLY,
    ],
)
def test_loss_at_submission_delivery_withholds_receipt_and_worker_refuses_apply(
    monkeypatch,
    operation,
):
    gateway = _SuccessfulGateway()
    service, _, _, plan = _managed_review(gateway)
    approved = assistant_apply(service, OWNER_ID, plan)
    service.set_execution_waker(lambda: _disable(monkeypatch, operation))
    with pytest.raises(ApiProblem) as denied:
        approved.execute()
    assert denied.value.code == "target_operation_unsupported"
    (receipt,) = approved.receipts()
    assert (
        receipt.status == "failed"
        and receipt.result_summary is None
        and receipt.resource_id is None
    )
    worker = service.execution_coordinator
    assert worker.process(worker.claim_next(WORKER_ID)).status == "failed"
    assert gateway.execution_calls == 0


def test_human_migration_needs_no_assistant_permissions(monkeypatch):
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    _disable(monkeypatch, TargetOperation.AI_READ)
    _disable(monkeypatch, TargetOperation.AI_WRITE)
    request = MigrationExecutionCreate(review_digest=plan.review_digest)
    execution = service.create_execution(OWNER_ID, plan.id, request)
    assert repository.get_execution(OWNER_ID, execution.id).assistant_target is None
    worker = service.execution_coordinator
    terminal = worker.process(worker.claim_next(WORKER_ID))
    assert (terminal.status, terminal.commit_outcome) == ("succeeded", "committed")
    assert gateway.execution_calls == 1


@pytest.mark.parametrize("mismatch", ["actor", "role"])
def test_queue_rejects_binding_for_another_actor_or_source(mismatch):
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    receipt = assistant_apply(service, OWNER_ID, plan).execute()
    worker = service.execution_coordinator
    work = worker.claim_next(WORKER_ID)
    assert worker.renew(work)
    binding = repository.get_execution(OWNER_ID, receipt.resource_id).assistant_target
    assert binding == repository.get_plan(OWNER_ID, plan.id).authority.target_binding
    if mismatch == "actor":
        stale = replace(binding, actor_id="other")
    else:
        stale = replace(binding, identity=replace(binding.identity, role="other"))
    terminal = worker.process(
        replace(work, record=replace(work.record, assistant_target=stale))
    )
    assert (
        terminal.error_code == "connection_changed"
        and terminal.commit_outcome == "rolled_back"
    )
    assert gateway.execution_calls == 0


@pytest.mark.parametrize("uncertain", [False, True])
def test_post_commit_loss_preserves_outcome_and_never_replays(monkeypatch, uncertain):
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    execute = gateway.execute_migration

    def after_commit(*args, **kwargs):
        result = execute(*args, **kwargs)
        _disable(monkeypatch, TargetOperation.AI_WRITE)
        if uncertain:
            raise PostgresCommitUncertainError()
        return result

    monkeypatch.setattr(gateway, "execute_migration", after_commit)
    submitted = assistant_apply(service, OWNER_ID, plan).execute()
    worker = service.execution_coordinator
    terminal = worker.process(worker.claim_next(WORKER_ID))
    stored = repository.get_execution(OWNER_ID, submitted.resource_id)
    assert stored.assistant_target is None and stored.target_identity == TARGET_IDENTITY
    assert worker.claim_next(WORKER_ID) is None
    if uncertain:
        assert terminal.commit_outcome == "uncertain"
        approved = _submission(
            service,
            OWNER_ID,
            WORKSPACE_ID,
            "schemii_reconcile_migration",
            {
                "execution_id": terminal.id,
                "expected_execution_revision": terminal.revision,
            },
        )
        assert approved.execute().result_summary["commitOutcome"] == "committed"
        terminal = service.get_execution(OWNER_ID, terminal.id)
    assert (terminal.status, terminal.commit_outcome, terminal.sync_status) == (
        "succeeded",
        "committed",
        "succeeded",
    )
    assert gateway.execution_calls == 1 and gateway.status_calls == int(uncertain)
    assert worker.claim_next(WORKER_ID) is None


@pytest.mark.parametrize(
    "operation", [TargetOperation.AI_READ, TargetOperation.MIGRATION_REVIEW]
)
def test_reconcile_lost_during_lookup_leaves_uncertainty_for_http_recovery(
    monkeypatch, operation
):
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    execute = gateway.execute_migration
    status = gateway.transaction_status

    def uncertain(*args, **kwargs):
        execute(*args, **kwargs)
        raise PostgresCommitUncertainError()

    def lose_authority(*args):
        recovery = status(*args)
        _disable(monkeypatch, operation)
        return recovery

    monkeypatch.setattr(gateway, "execute_migration", uncertain)
    assistant_apply(service, OWNER_ID, plan).execute()
    worker = service.execution_coordinator
    terminal = worker.process(worker.claim_next(WORKER_ID))
    assert terminal.commit_outcome == "uncertain"
    approved = _submission(
        service,
        OWNER_ID,
        WORKSPACE_ID,
        "schemii_reconcile_migration",
        {
            "execution_id": terminal.id,
            "expected_execution_revision": terminal.revision,
        },
    )
    monkeypatch.setattr(gateway, "transaction_status", lose_authority)
    with pytest.raises(MigrationServiceError) as denied:
        approved.execute()
    assert denied.value.code == "target_operation_unsupported"
    assert repository.get_execution(OWNER_ID, terminal.id).execution == terminal
    recovered = service.reconcile_execution(
        OWNER_ID,
        terminal.id,
        MigrationReconciliationRequest(expected_execution_revision=terminal.revision),
    )
    assert recovered.commit_outcome == "committed" and gateway.execution_calls == 1
    assert gateway.status_calls == 2 and worker.claim_next(WORKER_ID) is None


def test_reconciliation_cannot_cancel_a_reservation_after_losing_access(monkeypatch):
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    execution = service.create_execution(
        OWNER_ID, plan.id, MigrationExecutionCreate(review_digest=plan.review_digest)
    )
    approved = _submission(
        service,
        OWNER_ID,
        WORKSPACE_ID,
        "schemii_reconcile_migration",
        {
            "execution_id": execution.id,
            "expected_execution_revision": execution.revision,
        },
    )
    transition = repository.transition_execution

    def after_wait(*args, **kwargs):
        _disable(monkeypatch, TargetOperation.AI_READ)
        return transition(*args, **kwargs)

    monkeypatch.setattr(repository, "transition_execution", after_wait)
    with pytest.raises(MigrationServiceError) as denied:
        approved.execute()
    assert denied.value.code == "target_operation_unsupported"
    assert service.get_execution(OWNER_ID, execution.id) == execution
    assert gateway.status_calls == gateway.execution_calls == 0


def test_reservation_evidence_cannot_be_supplied_or_exposed_as_transaction_identity():
    gateway = _SuccessfulGateway()
    service, repository, _, plan = _managed_review(gateway)
    approved = assistant_apply(service, OWNER_ID, plan)
    receipt = approved.execute()
    queued = repository.get_execution(OWNER_ID, receipt.resource_id)
    evidence = {"reservedAssistantTarget": asdict(queued.assistant_target)}
    with pytest.raises(ValidationError):
        MigrationApplyAction.model_validate(
            {"plan_id": plan.id, "review_digest": plan.review_digest, **evidence}
        )
    with pytest.raises(ValidationError):
        MigrationExecutionCreate.model_validate(
            {"review_digest": plan.review_digest, **evidence}
        )

    durable = PostgresMigrationRepository(Mock())
    cursor = Mock()
    cursor.fetchone.return_value = None
    row = dict(
        queued.execution.model_dump(),
        owner_id=OWNER_ID,
        confirmed_review_digest=plan.review_digest,
        destructive_confirmed=False,
        external_changes_confirmed=False,
        target_xid=None,
        error_detail=None,
        intended_result=None,
        lease_owner=None,
        lease_expires_at=None,
        target_identity=durable._json_dump(evidence),
    )
    loaded = durable._execution(cursor, row)
    assert (
        loaded.assistant_target == queued.assistant_target
        and loaded.target_identity is None
    )
    public = [
        approved.proposal.model_dump_json(),
        receipt.model_dump_json(),
        loaded.execution.model_dump_json(),
    ]
    # Even an interrupted transition with stale reservation data and a recorded
    # transaction must require manual attention, without copying the binding to errors.
    row.update(status="uncertain", target_xid="42", commit_outcome="uncertain")
    interrupted = durable._execution(cursor, row)
    assert interrupted.assistant_target is interrupted.target_identity is None
    repository._executions[(OWNER_ID, receipt.resource_id)] = interrupted
    terminal = service.reconcile_execution(
        OWNER_ID,
        receipt.resource_id,
        MigrationReconciliationRequest(
            expected_execution_revision=interrupted.execution.revision
        ),
    )
    assert (
        terminal.error_code == "migration_target_identity_changed"
        and terminal.commit_outcome == "uncertain"
    )
    detail = repository.get_execution(OWNER_ID, receipt.resource_id).error_detail
    assert detail["expectedTargetIdentity"] is None
    public.extend([terminal.model_dump_json(), json.dumps(detail)])
    for value in public:
        assert "reservedAssistantTarget" not in value
        assert queued.assistant_target.identity.profile_id not in value
    assert gateway.status_calls == 1 and gateway.execution_calls == 0
