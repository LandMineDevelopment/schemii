"""The contributing source must remain current inside writers and query runners."""

from types import SimpleNamespace as NS

import pytest

import test_ai_approval_sources as approvals
import test_ai_inventory_conversations as inventory
import test_ai_secondary_conversations as secondary
import test_schemoo_target_dispatch as dispatch
from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetChangedError
from schemii.common.connections.service import LockedConnection
from schemii.common.query_executions.cancellation import check_query_authority
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemoo import ai_tools
from schemii.schemoo.models import ModelUpdate, PreviewCreate
from schemii.schemoo.service import AssistantModelAccess
from schemii.schemoo.store import PostgresModelRepository
from test_schemoo_ai_conversations import call

model_chat = inventory.model_chat
library = inventory.library
source = dispatch.source


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("change", ["model", "grant", "profile", "none"])
def test_preview_rechecks_contributors_after_parent_wait(
    library, monkeypatch, restart, change
):
    case = library
    approvals._propose(case)
    if restart:
        approvals._restart(case)
    models = case.services.models
    original = models.list_previews
    checks = []

    def after_parent(*args):
        current = original(*args)
        checks.append(args)
        case.change(change)
        return current

    monkeypatch.setattr(models, "list_previews", after_parent)
    saved = inventory.decide(case, True)
    assert checks == [("alice", case.model.id)]
    previews = original("alice", case.model.id)
    if change == "none":
        assert [item.name for item in previews] == [case.other.name]
        assert saved["status"] == "idle"
    else:
        assert not previews
        assert saved["status"] == "failed" and len(case.runtime.requests) == 2
        assert saved["activity"][-1]["status"] == "failed"


@pytest.fixture
def configured(library, source):
    case = library
    services = case.services
    services.postgres, services.model_catalogs = (
        source[0].postgres,
        source[0].model_catalogs,
    )
    services.console = ConsoleService(
        repository=InMemoryConsoleRepository(),
        connection_access=services.connections.for_product("schemii"),
        postgres=services.postgres,
        workspaces=None,
    )
    case.model = services.models.update(
        "alice",
        case.model.id,
        ModelUpdate(
            expected_revision=1,
            name="People",
            definition=source[1].definition,
            catalog_fingerprint="native",
        ),
    )
    return case


@pytest.fixture
def compiled(configured):
    case = configured
    services = case.services
    case.query = dispatch.action("execute_model")
    case.query["args"]["expectedRevision"] = case.model.revision
    case.peer = ai_tools.execute_action(services, "alice", case.model.id, case.query)[
        "execution"
    ]
    assert case.peer["status"] == "succeeded"
    services.postgres.executed.clear()
    secondary._disable_lists(case, execute_model="ask")
    case.runtime.replies = [
        secondary._read(case.other),
        call(case.query),
        PiReply("Ready", ()),
    ]
    case.run()
    return case


def _peer_only(case):
    console = case.services.console
    assert set(console._transient_results) == {case.peer["results"][0]["id"]}
    assert (
        console.read_owned(
            "alice", case.peer["id"], case.services.connections
        ).execution.status
        == "succeeded"
    )


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("change", ["grant", "model", "none"])
@pytest.mark.parametrize(
    "boundary", ["claim", "publish_backend", "succeed", "get_owned"]
)
def test_compiled_read_rechecks_contributors_at_each_wait(
    compiled, monkeypatch, restart, change, boundary
):
    case = compiled
    if restart:
        approvals._restart(case)
    console = case.services.console
    target = console if boundary == "get_owned" else console._repository
    original = getattr(target, boundary)
    observed = []

    def wait(*args, **kwargs):
        value = original(*args, **kwargs)
        observed.append(args[1])
        case.change(change)
        return value

    monkeypatch.setattr(target, boundary, wait)
    saved = inventory.decide(case, True)
    assert len(observed) == 1
    executed = change == "none" or boundary in {"succeed", "get_owned"}
    assert len(case.services.postgres.executed) == int(executed)
    if change == "none":
        assert saved["status"] == "idle" and len(console._transient_results) == 2
        assert saved["activity"][-1]["executionId"] == observed[0]
    else:
        _peer_only(case)
        assert saved["status"] == "failed" and len(case.runtime.requests) == 2
        assert "executionId" not in saved["activity"][-1]


def test_gateway_cancellation_callback_checks_contributors(compiled, monkeypatch):
    case = compiled
    approvals._restart(case)
    gateway = case.services.postgres
    checks = []

    def dispatch_after_wait(connection, namespace, statements, *, on_started):
        assert on_started(4321)
        checks.append(True)
        case.change("grant")
        check_query_authority()
        gateway.executed.append(statements)
        return ()

    monkeypatch.setattr(gateway, "execute_console", dispatch_after_wait)
    saved = inventory.decide(case, True)
    assert checks == [True] and not gateway.executed
    assert saved["status"] == "failed"
    _peer_only(case)


def test_retained_read_still_requires_original_sources(compiled):
    case = compiled
    approvals._restart(case)
    saved = inventory.decide(case, True)
    key = saved["activity"][-1]["executionId"]
    console = case.services.console
    read = console.read_owned("alice", key, case.services.connections)
    case.change("grant")
    with pytest.raises((ApiProblem, ConsoleServiceError)):
        read.page(read.execution.results[0].id, None, page_size=None)
    _peer_only(case)


@pytest.mark.parametrize(
    "operation",
    [
        "create_model",
        "duplicate_model",
        "update_model",
        "patch_model",
        "delete_model",
        "update_layout",
        "update_explore",
        "update_preview",
        "delete_preview",
    ],
)
def test_all_model_writers_recheck_contributing_grant(
    configured, monkeypatch, operation
):
    case = configured
    models = case.services.models
    original = case.model
    preview = models.create_preview(
        "alice", original.id, PreviewCreate(name="Existing", explore={})
    )
    args = {
        "create_model": dict(
            name="New", connectionId=original.connection_id, namespace="public"
        ),
        "duplicate_model": dict(
            name="Copy",
            expectedRevision=2,
            expectedLayoutRevision=1,
            expectedExploreRevision=1,
        ),
        "update_model": dict(
            name="Edited", expectedRevision=2, definition=dispatch.RULES
        ),
        "patch_model": dict(name="Edited", expectedRevision=2),
        "delete_model": dict(expectedRevision=2),
        "update_layout": dict(expectedRevision=1, layout={}),
        "update_explore": dict(expectedRevision=1, explore={"limit": 3}),
        "update_preview": dict(
            previewId=preview.id, expectedRevision=1, name="Edited", explore={}
        ),
        "delete_preview": dict(previewId=preview.id, expectedRevision=1),
    }
    case.runtime.replies = [
        call(dict(operation=operation, args=args[operation])),
        PiReply("Saved", ()),
    ]
    case.run()
    assert case.other.id in str(case.runtime.requests[0])
    approvals._restart(case)
    checks = []
    check = AssistantModelAccess.check_write

    def after_wait(self, *args, **kwargs):
        checks.append(True)
        case.change("grant")
        return check(self, *args, **kwargs)

    monkeypatch.setattr(AssistantModelAccess, "check_write", after_wait)
    saved = inventory.decide(case, True)
    assert checks == [True] and saved["status"] == "failed"
    assert saved["activity"][-1]["status"] == "failed"
    assert len(case.runtime.requests) == 1
    assert models.get("alice", original.id) == original
    assert models.list_previews("alice", original.id) == [preview]
    assert {m.id for m in models.list("alice")} == {original.id, case.other.id}
    # Ordinary user edits do not inherit an assistant's unrelated dependencies.
    assert (
        models.update_layout(
            "alice", original.id, dict(expectedRevision=1, layout={})
        ).layout_revision
        == 2
    )


@pytest.mark.parametrize("change", ["grant", "model", "none"])
def test_guard_uses_the_writer_cursor_without_locking_contributors(library, change):
    case = library
    models, connections = case.services.models, case.services.connections
    profile = connections.get("alice", case.model.connection_id)
    scope = ai_tools.target_binding(case.services, "alice", case.model.id, None)
    expected = ai_tools.inventory_evidence(
        case.services, "alice", None, [case.model.id, case.other.id]
    )
    metadata = NS(
        connections=connections,
        models=PostgresModelRepository(lambda: pytest.fail("Nested checkout")),
    )
    access = ai_tools._approved_services(
        metadata, scope, "create_preview", expected
    ).connections
    calls = []
    case.change(change)

    def as_row(profile):
        row = profile.model_dump()
        row["database_name"] = row.pop("database")
        return row

    class Cursor:
        def execute(self, sql, params):
            if "FOR SHARE" in sql:
                assert params == ("alice", "schemoo:access")
                calls.append("destination grant")
                self.result = {"one": 1}
                return
            assert "FOR UPDATE" not in sql and "FOR KEY" not in sql
            assert set(params["models"]) == {case.model.id, case.other.id}
            assert params["profiles"] == [] and params["actor"] == "alice"
            calls.append("contributors")
            profiles = [profile] if change == "grant" else [profile, case.source]
            self.result = dict(
                models=[m.model_dump() for m in models.list("alice")],
                profiles=[as_row(p) for p in profiles],
            )

        def fetchone(self):
            return self.result

    locked = LockedConnection(Cursor(), profile)
    if change == "none":
        access.check_write("alice", case.model, locked)
    else:
        with pytest.raises(TargetChangedError):
            access.check_write("alice", case.model, locked)
    assert calls == ["destination grant", "contributors"]


def test_own_batch_advances_evidence_only_after_success(configured):
    case = configured
    secondary._disable_lists(case)
    case.runtime.replies = [
        secondary._read(case.other),
        call(
            secondary._update(case.other),
            dict(operation="create_preview", args=dict(name="Saved", explore={})),
        ),
        PiReply("Saved", ()),
    ]
    case.run()
    approvals._restart(case)
    saved = inventory.decide(case, True)
    assert saved["status"] == "idle"
    assert [item["status"] for item in saved["activity"]] == ["succeeded"] * 3
    assert case.services.models.get("alice", case.other.id).explore_revision == 2
    assert len(case.services.models.list_previews("alice", case.model.id)) == 1


@pytest.mark.parametrize("boundary", ["conversation_receipt", "provider"])
def test_lost_sources_during_joined_receipt_delivery_retire_only_this_read(
    compiled, monkeypatch, boundary
):
    case = compiled
    approvals._restart(case)
    changes = []

    def revoke():
        changes.append(True)
        case.change("model")

    if boundary == "conversation_receipt":
        store = case.service.store
        write = store.update

        def after_receipt(*args, **kwargs):
            saved = write(*args, **kwargs)
            if saved["activity"][-1]["operation"] == "execute_model" and not changes:
                revoke()
            return saved

        monkeypatch.setattr(store, "update", after_receipt)
    else:

        def after_provider_wait(*args, **kwargs):
            revoke()
            if kwargs["is_authorized"]():
                pytest.fail("Stale receipt entered provider")
            return PiReply("Stale", ())

        case.runtime.replies = [after_provider_wait]
    saved = inventory.decide(case, True)
    assert changes == [True] and saved["status"] == "failed"
    assert len(case.services.postgres.executed) == 1
    _peer_only(case)


def test_unrelated_provider_failure_keeps_verified_read(compiled):
    case = compiled
    approvals._restart(case)
    case.runtime.replies = [RuntimeError("Provider unavailable")]
    saved = inventory.decide(case, True)
    assert saved["status"] == "failed"
    assert len(case.services.console._transient_results) == 2
    key = saved["activity"][-1]["executionId"]
    assert (
        case.services.console.read_owned(
            "alice", key, case.services.connections
        ).execution.status
        == "succeeded"
    )
