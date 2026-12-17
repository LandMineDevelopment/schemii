"""Approved profile edits must survive the actual writer wait with full authority."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest
from tests.test_ai_app_lifecycle import approve
from tests.test_ai_migration_sources import add_peer
from tests.test_connection_repository import RecordingConnection, postgres_repository
from tests.test_metadata_target_checks import ACTOR, _service

from schemii.common.admin_config import AdminConfig
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetChangedError, TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import WriteCancelledError
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.schemii.ai.app_actions import OPERATIONS, inventory
from schemii.schemii.ai.models import AiCapabilities
from schemii.schemii.ai.repository import InMemoryAiRepository, PostgresAiRepository
from schemii.schemii.ai.service import AiService
from schemii.schemii.ai.source_decision import ApprovedSource, check_mutation_sources
from schemii.schemii.workspaces.models import WorkspaceCreateRecord


def approved_mutation(service, actor, name, arguments, peer=None, *, repo=None):
    services = SimpleNamespace(
        admin_config=AdminConfig(),
        connections=service._connections._connections,
        workspaces=service._workspaces,
        designs=service._designs,
    )
    workspace = services.workspaces.create(
        actor, WorkspaceCreateRecord(name="Assistant")
    )
    if repo is None:
        repo = InMemoryAiRepository()
    ai = AiService(repo, None, services)
    modes = {OPERATIONS[name].permission: "ask", "connection.inspect": "automatic"}
    chat = repo.create_chat(
        actor,
        workspace.id,
        "Mutation",
        "provider",
        "model",
        AiCapabilities(action_modes=modes),
    )
    turn, _ = repo.create_turn(actor, chat.id, "Apply", None, 4, 2, 100)
    sources = set()
    if peer:
        evidence, result = inventory(services, actor, "list_connections")
        assert peer.id in {item["id"] for item in result["connections"]}
        sources.add(evidence)
    proposal = ai._save_tool_proposal(
        actor,
        chat,
        turn.id,
        "schemii_app_action",
        {"operation": name, "args": arguments},
        sources=sources,
    )
    if peer:
        assert peer.id not in proposal.model_dump_json()
    return SimpleNamespace(
        execute=lambda: ai.execute(
            actor, chat.id, proposal.id, approve(chat, proposal)
        ),
        operations=lambda: repo.list_operations(actor, chat.id),
        policy=lambda: ai.update_chat_policy(
            actor, chat.id, chat.revision, AiCapabilities()
        ),
        cancel=lambda: ai.cancel_turn(actor, chat.id, turn.id),
        chat=chat,
        turn=turn,
    )


def profile_action(service, actor, action, peer, *, repo=None):
    connections = service._connections._connections
    profile = None
    if action == "create":
        args = {
            "body": {
                "host": "application-postgres",
                "username": "reader",
                "database": "demo",
                "name": "New",
            }
        }
    else:
        profile = connections.create(
            actor,
            PostgresConnectionCreate(
                host="application-postgres",
                username="reader",
                database="demo",
                name="Original",
            ),
        )
        args = {"connectionId": profile.id}
        if action == "update":
            args["body"] = {"expectedRevision": profile.revision, "name": "Edited"}
        else:
            args["expectedRevision"] = profile.revision
    return profile, approved_mutation(
        service, actor, action + "_connection", args, peer, repo=repo
    )


def change_authority(connections, peer, change):
    if change == "revision":
        connections.update_schemii_owned(
            peer.id,
            PostgresConnectionUpdate(expected_revision=peer.revision, name=peer.name),
        )
    elif change in {"disabled", "grant"}:
        with connections._auth.store.transaction(write=True) as state:
            if change == "disabled":
                state["users"][ACTOR]["disabled"] = True
            else:
                state["roles"]["author"]["connections"].pop()


def change_review(review, connections, peer, loss):
    if loss in {"policy", "cancel"}:
        getattr(review, loss)()
    else:
        change_authority(connections, peer, loss)


def after_service_wait(monkeypatch, connections, profile, action, change):
    # Observe actual contention on the normal striped lock before changing authority.
    lock_for = connections._lock_for
    lock = lock_for(ACTOR, profile.id)
    blocked = Event()

    @contextmanager
    def observed():
        if lock.acquire(blocking=False):
            lock.release()
            pytest.fail("Writer did not wait for the connection lock")
        blocked.set()
        with lock:
            yield

    def observe(owner, key):
        if (owner, key) == (ACTOR, profile.id):
            return observed()
        return lock_for(owner, key)

    monkeypatch.setattr(connections, "_lock_for", observe)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with lock:
            pending = executor.submit(action)
            assert blocked.wait(timeout=5)
            change()
        return pending.result(timeout=5)


@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize(
    "loss", ["grant", "disabled", "revision", "write_policy", "unchanged"]
)
def test_approved_profile_mutation_waits_on_service_lock(monkeypatch, action, loss):
    service, _ = _service(managed=True)
    connections = service._connections._connections
    peer = add_peer(service, connections._auth, "author")
    profile, review = profile_action(
        service,
        ACTOR,
        action,
        peer if loss in {"grant", "revision", "unchanged"} else None,
    )

    def change():
        if loss == "write_policy":
            monkeypatch.setattr(
                PostgresAdapter,
                "operations",
                PostgresAdapter.operations - {TargetOperation.AI_WRITE},
            )
        else:
            change_authority(connections, peer, loss)

    def execute():
        return after_service_wait(
            monkeypatch, connections, profile, review.execute, change
        )

    if loss == "unchanged":
        receipt = execute()
        assert receipt.status == "succeeded" and review.operations() == [receipt]
        if action == "update":
            assert connections.get(ACTOR, profile.id).name == "Edited"
        else:
            assert not connections.list(ACTOR)
        return
    with pytest.raises(ApiProblem) as denied:
        execute()
    assert denied.value.code in {
        "target_changed",
        "connection_not_found",
        "target_operation_unsupported",
    }
    assert connections.get(ACTOR, profile.id) == profile
    assert review.operations()[0].status == "failed"


@pytest.mark.parametrize("action", ["create", "update", "delete"])
@pytest.mark.parametrize("loss", ["grant", "disabled", "policy", "cancel", "unchanged"])
def test_profile_writer_wait(monkeypatch, action, loss):
    service, _ = _service(managed=True)
    connections = service._connections._connections
    peer = add_peer(service, connections._auth, "author")
    _, review = profile_action(
        service, ACTOR, action, None if loss == "disabled" else peer
    )
    before = connections.list(ACTOR)
    repository = connections._repository
    original = getattr(repository, action)

    def waited(*args, **kwargs):
        change_review(review, connections, peer, loss)
        return original(*args, **kwargs)

    monkeypatch.setattr(repository, action, waited)
    if loss == "unchanged":
        assert review.execute().status == "succeeded"
        assert connections.list(ACTOR) != before
        return
    with pytest.raises(ApiProblem) as denied:
        review.execute()
    if loss in {"policy", "cancel"}:
        assert denied.value.code == "ai_request_cancelled"
    assert connections.list(ACTOR) == before
    assert review.operations()[0].status == "failed"


@pytest.mark.parametrize("loss", ["grant", "turn", "unchanged"])
def test_postgres_writer_uses_original_cursor_after_dependency_check(monkeypatch, loss):
    db = RecordingConnection()
    cursor = db.cursor_instance
    repo = postgres_repository(db)
    connections = ConnectionService(repo, ())
    ai = PostgresAiRepository(lambda: pytest.fail("Nested assistant checkout"))
    profile = repo.profile_from_row({**cursor.row, "credential_stored": False})
    binding = connections.check_profile_operation(
        "owner", "schemii", profile, TargetOperation.AI_WRITE
    )
    source = ApprovedSource.capture(
        binding, profile.created_at, [TargetOperation.AI_READ]
    )
    stages = []
    execute = cursor.execute

    def waiting_dependency(current, *args):
        assert current is cursor and cursor.statements[-1].endswith("FOR UPDATE")
        stages.append("dependency")

    def decision(sql, params):
        if "WITH roles AS" in sql:
            assert params["ids"] == [profile.id] and params["actor"] == "owner"
            stages.append("profile")
        elif "FROM schemii.ai_chats" in sql:
            assert params == ("owner", "chat", "turn", 3)
            stages.append("turn")
            cursor._result = None if loss == "turn" else {"current": True}
        else:
            execute(sql, params)

    def authorize(current):
        assert current is cursor
        check_mutation_sources(
            connections,
            "owner",
            (source,),
            cursor=current,
            target=binding,
            operations=(TargetOperation.AI_WRITE,),
        )
        if not ai.mutation_current("owner", "chat", "turn", 3, cursor=current):
            raise WriteCancelledError()

    def acquire():
        assert not stages, "Nested connection checkout"
        return db

    connections.register_dependency_provider(
        SimpleNamespace(
            dependency_name="workspaces", guard_connection_mutation=waiting_dependency
        )
    )
    monkeypatch.setattr(repo, "_connection_factory", acquire)
    monkeypatch.setattr(cursor, "execute", decision)
    rows = [] if loss == "grant" else [{**cursor.row, "credential_stored": False}]
    monkeypatch.setattr(cursor, "fetchall", lambda: rows, raising=False)
    if loss == "unchanged":
        repo.delete("owner", profile.id, 1, authorize=authorize)
        assert cursor.deleted and db.commits == 1
    else:
        with pytest.raises(
            TargetChangedError if loss == "grant" else WriteCancelledError
        ):
            repo.delete("owner", profile.id, 1, authorize=authorize)
        assert not cursor.deleted and db.rollbacks == 1 and db.commits == 0
    assert stages == (
        ["dependency", "profile"]
        if loss == "grant"
        else ["dependency", "profile", "turn"]
    )
