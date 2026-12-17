"""Queued assistant migrations keep their proposal's other disclosed profiles."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tests.test_metadata_target_checks import ACTOR, _service, import_workspace, review
from tests.test_migration_drift_resolution import _catalog as drift_catalog
from tests.test_migration_execution import (
    OWNER_ID,
    TARGET_IDENTITY,
    WORKER_ID,
    _catalog,
    _managed_review,
    _MutableClock,
    _SuccessfulGateway,
)
from tests.test_postgres_gateway import FakeConnection, _migration_target

from schemii.common.admin_config import AdminConfig
from schemii.common.ai.targets import fingerprint
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
)
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetChangedError, TargetOperation
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import LockedConnection
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.common.postgres.errors import PostgresCommitUncertainError
from schemii.schemii.ai.action_policy import ActionReference
from schemii.schemii.ai.app_actions import inventory
from schemii.schemii.ai.models import (
    AiCapabilities,
    SchemiiChat,
    SchemiiProposal,
    SchemiiProposalExecutionCreate,
    SchemiiTurn,
)
from schemii.schemii.ai.repository import InMemoryAiRepository
from schemii.schemii.ai.service import AiService
from schemii.schemii.ai.source_decision import LiveSource
from schemii.schemii.designs.models import SchemiiDesignReplace
from schemii.schemii.migrations.execution import (
    MigrationExecutionCoordinator,
    check_assistant_target,
)
from schemii.schemii.migrations.models import (
    MigrationExecutionCreate,
    MigrationReconciliationRequest,
    MigrationStep,
)
from schemii.schemii.migrations.repository import (
    MigrationStorageUnavailableError,
    PostgresMigrationRepository,
    _reservation_identity,
)
from schemii.schemii.migrations.service import MigrationServiceError


@dataclass
class Approval:
    ai: AiService
    actor: str
    chat: SchemiiChat
    turn: SchemiiTurn
    proposal: SchemiiProposal

    def __call__(self):
        approval = SchemiiProposalExecutionCreate(
            expected_chat_revision=self.chat.revision,
            expected_proposal_revision=self.proposal.revision,
            proposal_digest=self.proposal.digest,
            confirmed=True,
        )
        return self.ai.execute(self.actor, self.chat.id, self.proposal.id, approval)

    def change(self, reason):
        if reason == "cancel":
            self.ai.cancel_turn(self.actor, self.chat.id, self.turn.id)
        elif reason == "policy":
            self.ai.update_chat_policy(
                self.actor, self.chat.id, self.chat.revision, AiCapabilities()
            )
        else:
            assert reason == "unchanged"

    def receipt(self):
        return self.ai.repository.list_operations(self.actor, self.chat.id)[0]


def submission(
    service, actor, plan, secondary, *, reconcile=None, catalog=False, repo=None
):
    name = "schemii_apply_migration"
    arguments = {"plan_id": plan.id, "review_digest": plan.review_digest}
    if reconcile is not None:
        name = "schemii_reconcile_migration"
        arguments = {
            "execution_id": reconcile.id,
            "expected_execution_revision": reconcile.revision,
        }
    return approval_for(
        service,
        actor,
        plan.workspace_id,
        secondary,
        name,
        arguments,
        catalog=catalog,
        repo=repo,
    )


def approval_for(
    service,
    actor,
    workspace_id,
    secondary,
    name,
    arguments,
    *,
    catalog=False,
    repo=None,
):
    services = SimpleNamespace(
        admin_config=AdminConfig(),
        postgres=service._postgres,
        connections=service._connections._connections,
        workspaces=service._workspaces,
        designs=service._designs,
        migrations=service,
    )
    if repo is None:
        repo = InMemoryAiRepository()
    ai = AiService(repo, None, services)
    chat = repo.create_chat(
        actor,
        workspace_id,
        "Migration",
        "provider",
        "model",
        AiCapabilities(
            live_catalog=catalog,
            action_modes={
                "migration.apply": "ask",
                "migration.review": "ask",
                "migration.resolve": "ask",
                "connection.catalog": "automatic",
                "migration.reconcile": "ask",
                "workspace.open": "ask",
                "layout.update": "ask",
                "connection.inspect": "automatic",
            },
        ),
    )
    turn, _ = repo.create_turn(actor, chat.id, "Apply", None, 4, 2, 100)
    sources = set()
    if secondary is not None:
        source, selection = inventory(services, actor, "list_connections")
        assert secondary.id in {item["id"] for item in selection["connections"]}
        sources.add(source)

    if catalog:
        earlier = ai._save_tool_proposal(
            actor,
            chat,
            turn.id,
            "schemii_app_action",
            {"operation": "list_namespaces", "args": {"connectionId": secondary.id}},
        )
        assert Approval(ai, actor, chat, turn, earlier)().status == "succeeded"
        sources.add(ActionReference(earlier.id, earlier.digest))
        profile = service._workspaces.get(actor, workspace_id).connection_id
        binding = service._connections.check_operation(
            actor, profile, TargetOperation.INSPECT_CATALOG
        )
        sources.add(LiveSource(fingerprint(binding)))
    proposal = ai._save_tool_proposal(
        actor, chat, turn.id, name, arguments, sources=sources
    )
    if secondary is not None:
        assert secondary.id not in proposal.model_dump_json()
    return Approval(ai, actor, chat, turn, proposal)


def reopen(service, repository):
    return MigrationExecutionCoordinator(
        repository=repository,
        connection_access=service._connections,
        postgres=service._postgres,
        workspaces=service._workspaces,
        designs=service._designs,
        clock=service._clock,
    )


def add_peer(service, auth, role="readers"):
    connections = service._connections._connections
    secondary = connections.create(
        POOL,
        PostgresConnectionCreate(
            name="Inventory peer",
            host="secondary",
            database="analytics",
            username="reader",
        ),
    )
    with auth.store.transaction(write=True) as state:
        state["roles"][role].setdefault("dashboards", [])
        state["roles"][role]["connections"].append(
            dict(owner_id=POOL, connection_id=secondary.id, allow_authoring=True)
        )
    return secondary


@pytest.mark.parametrize(
    "when", ["reservation", "queue", "resolution", "before_ddl", "commit", "unchanged"]
)
@pytest.mark.parametrize("loss", ["grant", "revision"])
def test_approval_includes_earlier_inventory(monkeypatch, when, loss):
    gateway, factory, _ = _migration_target()
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, repo, auth, plan = _managed_review(gateway)
    connections = service._connections._connections
    secondary = add_peer(service, auth)
    record = repo.get_plan(OWNER_ID, plan.id)
    step = MigrationStep(
        index=1,
        object_kind="table",
        object_path="table",
        operation="check",
        sql="/* reviewed */ SELECT 1",
        destructive=False,
        requires_lock=True,
    )
    repo.create_plan(replace(record, plan=plan.model_copy(update={"steps": [step]})))
    approve = submission(service, OWNER_ID, plan, secondary)

    def change():
        if loss == "grant":
            with auth.store.transaction(write=True) as state:
                state["roles"]["readers"]["connections"].pop()
        else:
            connections.update_schemii_owned(
                secondary.id,
                PostgresConnectionUpdate(
                    expected_revision=secondary.revision, name=secondary.name
                ),
            )

    before = len(factory.connections)
    if when == "reservation":

        @contextmanager
        def waited(*_):
            change()
            yield

        repo.set_workspace_claim_guard(waited)
        with pytest.raises(MigrationServiceError) as denied:
            approve()
        assert denied.value.code == "connection_changed"
        assert repo.get_plan(OWNER_ID, plan.id).plan.status == "reviewable"
        assert not service.list_executions(OWNER_ID, plan.workspace_id, 1)
        assert len(factory.connections) == before
        return
    receipt = approve()
    assert secondary.id not in receipt.model_dump_json()
    assert (
        service.create_execution(
            OWNER_ID,
            plan.id,
            MigrationExecutionCreate(review_digest=plan.review_digest),
        ).id
        == receipt.resource_id
    )
    if when == "queue":
        change()
    elif when == "resolution":
        resolve = connections._repository.resolve

        def waited(*args):
            result = resolve(*args)
            change()
            return result

        monkeypatch.setattr(connections._repository, "resolve", waited)
    elif when in {"before_ddl", "commit"}:
        rows_for = FakeConnection.rows_for

        def waited(connection, query):
            if (
                "pg_advisory_xact_lock" in query
                if when == "before_ddl"
                else query == step.sql
            ):
                change()
            return rows_for(connection, query)

        monkeypatch.setattr(FakeConnection, "rows_for", waited)
    worker = reopen(service, repo)
    work = worker.claim_next(WORKER_ID)
    assert worker.renew(work)
    terminal = worker.process(work)
    assert worker.claim_next(WORKER_ID) is None
    assert secondary.id not in terminal.model_dump_json()
    if when == "unchanged":
        assert terminal.commit_outcome == "committed"
        assert factory.connections[-1].commits == 1
        return
    assert (terminal.status, terminal.commit_outcome, terminal.error_code) == (
        "failed",
        "rolled_back",
        "connection_changed",
    )
    if when in {"queue", "resolution"}:
        assert len(factory.connections) == before
    else:
        writer = factory.connections[-1]
        assert writer.closed and writer.rollbacks == 1 and not writer.commits
        assert any(q == step.sql for q, _ in writer.executed) == (when == "commit")


def test_secondary_revoked_during_approved_cancellation_still_allows_manual_recovery(
    monkeypatch,
):
    gateway = _SuccessfulGateway()
    service, repo, auth, plan = _managed_review(gateway)
    secondary = add_peer(service, auth)
    receipt = submission(service, OWNER_ID, plan, secondary)()
    queued = repo.get_execution(OWNER_ID, receipt.resource_id)
    approve = submission(service, OWNER_ID, plan, secondary, reconcile=queued.execution)
    transition = repo.transition_execution

    def after_wait(*args, **kwargs):
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"].pop()
        return transition(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "transition_execution", after_wait)
        with pytest.raises(MigrationServiceError) as denied:
            approve()
        assert denied.value.code == "connection_changed"
    assert repo.get_execution(OWNER_ID, receipt.resource_id) == queued
    manual = service.reconcile_execution(
        OWNER_ID,
        receipt.resource_id,
        MigrationReconciliationRequest(
            expected_execution_revision=queued.execution.revision
        ),
    )
    assert manual.error_code == "migration_never_started"
    assert not repo.get_execution(OWNER_ID, receipt.resource_id).assistant_sources
    assert gateway.status_calls == gateway.execution_calls == 0


@pytest.mark.parametrize(
    "disabled", [TargetOperation.INSPECT_CATALOG, TargetOperation.LIST_NAMESPACES]
)
def test_original_catalog_permission_is_rechecked_without_relisting(
    monkeypatch, disabled
):
    gateway = _SuccessfulGateway()
    service, repo, auth, plan = _managed_review(gateway)
    secondary = add_peer(service, auth)
    gateway.list_namespaces = Mock(return_value=())
    receipt = submission(service, OWNER_ID, plan, secondary, catalog=True)()
    queued = repo.get_execution(OWNER_ID, receipt.resource_id)
    assert len(queued.assistant_sources) == 2
    assert any(
        TargetOperation.INSPECT_CATALOG.value in source.operations
        for source in queued.assistant_sources
    )
    profiles = service._connections._connections._repository
    monkeypatch.setattr(
        profiles,
        "list_for_picker",
        lambda *_: pytest.fail("worker relisted all connections"),
    )
    monkeypatch.setattr(
        PostgresAdapter,
        "operations",
        PostgresAdapter.operations - {disabled},
    )
    worker = reopen(service, repo)
    terminal = worker.process(worker.claim_next(WORKER_ID))
    assert terminal.error_code == "target_operation_unsupported"
    assert gateway.execution_calls == 0
    gateway.list_namespaces.assert_called_once()


@pytest.mark.parametrize("revoke", [True, False])
def test_serialized_approval_survives_expired_worker_lease(revoke):
    clock = _MutableClock()
    gateway = _SuccessfulGateway()
    service, repo, auth, plan = _managed_review(gateway, clock=clock)
    secondary = add_peer(service, auth)
    gateway.list_namespaces = Mock(return_value=())
    receipt = submission(service, OWNER_ID, plan, secondary, catalog=True)()
    claimed = service.execution_coordinator.claim_next(WORKER_ID).record
    storage = PostgresMigrationRepository(Mock())
    cursor = Mock()
    cursor.fetchone.return_value = None
    row = dict(
        claimed.execution.model_dump(),
        owner_id=OWNER_ID,
        confirmed_review_digest=plan.review_digest,
        destructive_confirmed=False,
        external_changes_confirmed=False,
        target_xid=None,
        error_detail=None,
        intended_result=None,
        lease_owner=claimed.lease_owner,
        lease_expires_at=claimed.lease_expires_at,
        target_identity=storage._json_dump(
            _reservation_identity(claimed.assistant_target, claimed.assistant_sources)
        ),
    )
    restored = storage._execution(cursor, row)
    incomplete = storage._json_load(row["target_identity"])
    del incomplete["reservedAssistantTarget"]["sources"]
    with pytest.raises(MigrationStorageUnavailableError):
        storage._execution(cursor, dict(row, target_identity=incomplete))
    assert restored.assistant_sources == claimed.assistant_sources
    assert restored.target_identity is None
    assert secondary.id not in restored.execution.model_dump_json()
    repo._executions[OWNER_ID, receipt.resource_id] = restored
    restarted = reopen(service, repo)
    next_worker = "mls_" + "7" * 32
    assert restarted.claim_next(next_worker) is None
    if revoke:
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"].pop()
    clock.value = claimed.lease_expires_at
    terminal = restarted.process(restarted.claim_next(next_worker))
    stored = repo.get_execution(OWNER_ID, receipt.resource_id)
    assert not stored.assistant_sources and stored.assistant_target is None
    if revoke:
        assert (
            terminal.error_code == "connection_changed" and gateway.execution_calls == 0
        )
        assert stored.target_identity is None
    else:
        assert terminal.commit_outcome == "committed" and gateway.execution_calls == 1
        assert stored.target_identity == TARGET_IDENTITY


def test_approved_profile_set_is_checked_once_on_writer_cursor(monkeypatch):
    service, repo, auth, plan = _managed_review(_SuccessfulGateway())
    secondary = add_peer(service, auth)
    receipt = submission(service, OWNER_ID, plan, secondary)()
    queued = repo.get_execution(OWNER_ID, receipt.resource_id)
    binding = queued.assistant_target
    access = service._connections
    connections = access._connections
    profile = connections.get(POOL, binding.identity.profile_id)
    cursor = Mock()
    locked = LockedConnection(cursor, profile)
    rows = []
    for item in (profile, secondary):
        row = item.model_dump()
        row["database_name"] = row.pop("database")
        rows.append(row)
    cursor.fetchall.return_value = rows

    def forbidden(*_):
        pytest.fail("unexpected nested metadata checkout")

    monkeypatch.setattr(
        connections, "_repository", PostgresConnectionRepository(forbidden, Mock())
    )
    monkeypatch.setattr(auth.store, "query", forbidden)

    def validate():
        check_assistant_target(
            access,
            binding,
            binding,
            TargetOperation.AI_WRITE,
            locked=locked,
            sources=queued.assistant_sources,
        )

    validate()
    cursor.fetchall.assert_called_once_with()
    _, params = cursor.execute.call_args.args
    assert params["actor"] == OWNER_ID and set(params["ids"]) == {
        profile.id,
        secondary.id,
    }
    rows[-1]["revision"] += 1
    with pytest.raises(TargetChangedError):
        validate()
    rows[-1]["revision"] -= 1
    rows[-1]["created_at"] -= timedelta(seconds=1)
    with pytest.raises(TargetChangedError):
        validate()


def test_review_cannot_be_saved_after_losing_a_contributing_source():
    service, repo, auth, plan = _managed_review(_SuccessfulGateway())
    secondary = add_peer(service, auth)
    approve = approval_for(
        service, OWNER_ID, plan.workspace_id, secondary, "schemii_review_migration", {}
    )
    before = dict(repo._plans)

    @contextmanager
    def wait_for_writer(*_):
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"].pop()
        yield

    repo.set_workspace_claim_guard(wait_for_writer)
    with pytest.raises(MigrationServiceError) as denied:
        approve()
    assert denied.value.code == "connection_changed"
    assert repo._plans == before


@pytest.mark.parametrize("operation", ["review", "apply", "reconcile"])
@pytest.mark.parametrize("revoke", [True, False])
def test_secondary_grant_during_migration_connect(monkeypatch, operation, revoke):
    gateway, factory, _ = _migration_target()
    monkeypatch.setattr(gateway, "_introspect_connection", lambda *_: _catalog())
    service, repo, auth, plan = _managed_review(gateway)
    secondary = add_peer(service, auth)
    if operation == "review":
        approve = approval_for(
            service,
            OWNER_ID,
            plan.workspace_id,
            secondary,
            "schemii_review_migration",
            {},
        )
    else:
        submission(service, OWNER_ID, plan, secondary)()
        worker = reopen(service, repo)
        work = worker.claim_next(WORKER_ID)
        if operation == "reconcile":
            execute = gateway.execute_migration

            def uncertain(*args, **kwargs):
                execute(*args, **kwargs)
                raise PostgresCommitUncertainError()

            monkeypatch.setattr(gateway, "execute_migration", uncertain)
            original = worker.process(work)
            assert original.commit_outcome == "uncertain"
            factory.responses["pg_xact_status"] = [{"status": "committed"}]
            approve = submission(service, OWNER_ID, plan, secondary, reconcile=original)

    def connect(**parameters):
        opened = factory(**parameters)
        if revoke:
            with auth.store.transaction(write=True) as state:
                state["roles"]["readers"]["connections"].pop()
        return opened

    before = len(factory.connections)
    monkeypatch.setattr(gateway, "_connect_factory", connect)
    if operation == "apply":
        result = worker.process(work)
        if revoke:
            assert result.error_code == "connection_changed"
            assert result.commit_outcome == "rolled_back"
        else:
            assert result.commit_outcome == "committed"
    elif revoke:
        with pytest.raises(MigrationServiceError) as denied:
            approve()
        assert denied.value.code == "connection_changed"
        if operation == "reconcile":
            assert repo.get_execution(OWNER_ID, original.id).execution == original
    else:
        assert approve().status == "succeeded"
    assert len(factory.connections) == before + 1
    opened = factory.connections[-1]
    assert opened.closed
    if revoke:
        assert not opened.commits
        assert not opened.executed
    else:
        assert opened.executed


@pytest.mark.parametrize("stage", ["review", "reserve", "reconcile"])
@pytest.mark.parametrize("change", ["cancel", "policy", "unchanged"])
def test_turn_after_migration_lock(monkeypatch, stage, change):
    gateway = _SuccessfulGateway()
    service, repo, auth, plan = _managed_review(gateway)
    secondary = add_peer(service, auth)
    if stage == "review":
        approve = approval_for(
            service,
            OWNER_ID,
            plan.workspace_id,
            secondary,
            "schemii_review_migration",
            {},
        )
    elif stage == "reserve":
        approve = submission(service, OWNER_ID, plan, secondary)
    else:
        receipt = submission(service, OWNER_ID, plan, secondary)()
        queued = repo.get_execution(OWNER_ID, receipt.resource_id)
        approve = submission(
            service, OWNER_ID, plan, secondary, reconcile=queued.execution
        )

    before = dict(repo._plans)
    wake = Mock()
    service.set_execution_waker(wake)

    @contextmanager
    def waited(*_):
        approve.change(change)
        yield

    if stage == "reconcile":
        transition = repo.transition_execution

        def delayed(*args, **kwargs):
            approve.change(change)
            return transition(*args, **kwargs)

        monkeypatch.setattr(repo, "transition_execution", delayed)
    else:
        repo.set_workspace_claim_guard(waited)

    if change == "unchanged":
        receipt = approve()
        assert receipt.status == "succeeded"
        if stage == "reserve":
            wake.assert_called_once_with()
            # No chat dependency survives publication, including a reopened worker.
            approve.change("cancel")
            worker = reopen(service, repo)
            work = worker.claim_next(WORKER_ID)
            assert worker.process(work).commit_outcome == "committed"
            assert gateway.execution_calls == 1
        elif stage == "review":
            assert len(repo._plans) == len(before) + 1
        else:
            assert (
                repo.get_execution(OWNER_ID, queued.execution.id).execution.error_code
                == "migration_never_started"
            )
        return

    with pytest.raises(MigrationServiceError) as denied:
        approve()
    assert denied.value.code == "ai_request_cancelled"
    assert approve.receipt().status == "failed"
    assert repo._plans == before
    wake.assert_not_called()
    if stage == "reconcile":
        assert repo.get_execution(OWNER_ID, queued.execution.id) == queued
        monkeypatch.setattr(repo, "transition_execution", transition)
        manual = service.reconcile_execution(
            OWNER_ID,
            queued.execution.id,
            MigrationReconciliationRequest(
                expected_execution_revision=queued.execution.revision
            ),
        )
        assert manual.error_code == "migration_never_started"
    else:
        assert not service.list_executions(OWNER_ID, plan.workspace_id, 1)
    assert gateway.execution_calls == gateway.status_calls == 0


@pytest.mark.parametrize("change", ["cancel", "policy", "unchanged"])
@pytest.mark.parametrize("wait", ["workspace", "design"])
def test_turn_after_drift_lock(change, wait, monkeypatch):
    service, profile = _service(managed=True)
    secondary = add_peer(service, service._connections._connections._auth, "author")
    workspace = import_workspace(service, ACTOR, profile)
    design = service._designs.get(ACTOR, workspace.id)
    desired = design.content.model_copy(deep=True)
    desired.tables[0].columns[0].data_type = "character varying(80)"
    edited = service._designs.replace(
        ACTOR,
        workspace.id,
        SchemiiDesignReplace(expected_design_revision=design.revision, content=desired),
    )
    service._postgres.introspect.return_value = drift_catalog("character varying(40)")
    plan = review(service, ACTOR, workspace, edited.revision)
    assert plan.conflicts
    approve = approval_for(
        service,
        ACTOR,
        workspace.id,
        secondary,
        "schemii_resolve_migration",
        {
            "plan_id": plan.id,
            "review_digest": plan.review_digest,
            "expected_design_revision": edited.revision,
            "resolutions": [
                {"conflict_id": c.id, "resolution": "pull_live"} for c in plan.conflicts
            ],
        },
    )
    repo = service._repository
    baseline = repo.current_baseline(ACTOR, workspace.id)

    design_lock = service._designs._lock

    @contextmanager
    def after_design_wait():
        assert not repo._lock._is_owned()
        with design_lock:
            # Restore the actual reentrant lock before the checkpoint runs.
            monkeypatch.setattr(service._designs, "_lock", design_lock)
            approve.change(change)
            yield

    @contextmanager
    def waited(*key):
        with service._workspaces.execution_claim_guard(*key):
            if wait == "workspace":
                approve.change(change)
            else:
                monkeypatch.setattr(service._designs, "_lock", after_design_wait())
            yield

    repo.set_workspace_claim_guard(waited)
    if change == "unchanged":
        assert approve().status == "succeeded"
        assert (
            repo.current_baseline(ACTOR, workspace.id).revision == baseline.revision + 1
        )
        return
    with pytest.raises(MigrationServiceError) as denied:
        approve()
    assert denied.value.code == "ai_request_cancelled"
    assert approve.receipt().status == "failed"
    assert repo.current_baseline(ACTOR, workspace.id) == baseline
    assert service._designs.get(ACTOR, workspace.id) == edited
    assert service.get_plan(ACTOR, plan.id) == plan


@pytest.mark.parametrize("when", ["waiting", "published"])
def test_destination_only_approval_stops_at_reservation_boundary(when):
    gateway = _SuccessfulGateway()
    service, repo, _, plan = _managed_review(gateway)
    approve = submission(service, OWNER_ID, plan, None)
    assert not approve.proposal.source_evidence
    if when == "waiting":

        @contextmanager
        def waited(*_):
            approve.change("cancel")
            yield

        repo.set_workspace_claim_guard(waited)
        with pytest.raises(MigrationServiceError) as denied:
            approve()
        assert denied.value.code == "ai_request_cancelled"
        assert not service.list_executions(OWNER_ID, plan.workspace_id, 1)
        return

    # Cancellation after the transaction returns cannot undo the reservation.
    service.set_execution_waker(lambda: approve.change("cancel"))
    assert approve().status == approve.receipt().status == "succeeded"
    worker = reopen(service, repo)
    work = worker.claim_next(WORKER_ID)
    assert work.record.execution.id == approve.receipt().resource_id
    assert worker.process(work).commit_outcome == "committed"
    assert gateway.execution_calls == 1
