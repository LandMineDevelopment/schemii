"""Stopping the owner's work and reading its result are separate permissions."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.common.connections.operations import TargetOperation
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.models import (
    LOCAL_PROTOTYPE_USER_ID,
    Principal,
    get_current_principal,
)
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemii.ai import app_actions
from schemii.schemii.console.repository import ConsoleStorageUnavailableError
from schemii.schemoo import ai_tools
from tests.test_console import BlockingConsolePostgresGateway, RetainedReadGateway
from tests.test_managed_product_connections import managed_export
from tests.test_shared_query_executions import setup_target


def _sign_in(api, owner="friend"):
    api.app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=owner, authentication_source="local_prototype"
    )


def _path(receipt):
    if receipt.workspace_id:
        return f"/api/v1/schemii/workspaces/{receipt.workspace_id}/console/executions/{receipt.id}"
    return f"/api/v1/common/query-executions/{receipt.id}"


def _revoke(auth):
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []


def _assistant_cancel(services, receipt):
    args = {"executionId": receipt.id}
    if receipt.workspace_id:
        args["workspaceId"] = receipt.workspace_id
        return app_actions.execute_action(
            services,
            "friend",
            "ws_" + "b" * 32,
            {"operation": "cancel_query", "args": args},
        )
    return ai_tools.execute_action(
        services, "friend", None, {"operation": "cancel_execution", "args": args}
    )


@pytest.mark.parametrize("product", ["schemii", "schemoo"])
@pytest.mark.parametrize("assistant", [False, True], ids=["http", "assistant"])
@pytest.mark.parametrize("change", ["none", "revision", "grant", "ai_read"])
def test_cancellation_receipt_visibility(monkeypatch, product, assistant, change):
    api, auth, _, _, profile, receipt, _ = managed_export(product)
    _sign_in(api)
    path = _path(receipt)
    original = api.get(path).json()
    assert original["results"][0]["columns"] == [
        {"name": "value", "dataType": "integer"}
    ]
    services = api.app.state.services
    if change == "revision":
        services.connections.update_schemii_owned(
            profile.id,
            PostgresConnectionUpdate(
                expected_revision=profile.revision, name="Revised"
            ),
        )
    elif change == "grant":
        _revoke(auth)
    elif change == "ai_read":
        monkeypatch.setattr(
            PostgresAdapter,
            "operations",
            PostgresAdapter.operations - {TargetOperation.AI_READ},
        )

    if assistant:
        result = _assistant_cancel(services, receipt)
    else:
        response = api.delete(path)
        assert response.status_code == 200
        result = response.json()
    if assistant or change in {"revision", "grant"}:
        assert result == {"id": receipt.id, "status": "succeeded"}
    else:
        assert result == original
    if change in {"revision", "grant"}:
        assert api.get(path).status_code in {403, 409, 410}
    else:
        assert api.get(path).json() == original


@pytest.mark.parametrize("product", ["schemii", "schemoo"])
@pytest.mark.parametrize("failure", ["grant", "outage"])
def test_delivery_checks_after_interrupt_and_leaves_peer_alone(
    monkeypatch, product, failure
):
    gateway = RetainedReadGateway()
    api, auth, console, access, profile, receipt, _ = managed_export(product, gateway)
    peer = console.reserve_read_target(
        "friend",
        connection_id=profile.id,
        database="analytics",
        namespace="public",
        console_id="con_" + "b" * 32,
        statements=["SELECT 2"],
        connection_access=access,
        protect_result=True,
    )
    console.run("friend", peer.id, connection_access=access)
    session, other = gateway.sessions

    def unavailable(*args):
        raise MetadataStorageUnavailableError("controlled connection lookup outage")

    def interrupt():
        session.cancelled.set()
        if failure == "grant":
            _revoke(auth)
        else:
            monkeypatch.setattr(api.app.state.services.connections, "get", unavailable)

    session.cancel = interrupt
    path = _path(receipt)
    _sign_in(api, "stranger")
    assert api.delete(path).status_code == 404
    _sign_in(api)
    if receipt.workspace_id:
        assert (
            api.delete(path.replace(receipt.workspace_id, "ws_" + "a" * 32)).status_code
            == 404
        )
    assert not session.cancelled.is_set()
    response = api.delete(path)
    assert session.cancelled.is_set()
    assert response.status_code == 200
    assert response.json() == {"id": receipt.id, "status": "succeeded"}
    assert peer.id in console._protected_results
    assert not other.cancelled.is_set() and not other.closed
    console.close()


@pytest.mark.parametrize("change", ["expired", "explain"])
def test_common_cancellation_cannot_recover_denied_failure_details(monkeypatch, change):
    api, _, console, args = setup_target()
    owner = LOCAL_PROTOTYPE_USER_ID
    args["statements"] = ["SELECT 1", "EXPLAIN SELECT 2"]
    receipt = console.reserve_read_target(owner, **args)
    now = console._clock()
    console._repository.fail(
        owner,
        receipt.id,
        code="private_code",
        message="private diagnostic",
        statement_index=1,
        cancelled=False,
        now=now,
    )
    path = _path(receipt)
    assert api.get(path).json()["errorMessage"] == "private diagnostic"
    if change == "expired":
        monkeypatch.setattr(console, "_clock", lambda: now + 2 * console._result_ttl)
    else:
        monkeypatch.setattr(
            PostgresAdapter,
            "operations",
            PostgresAdapter.operations - {TargetOperation.EXPLAIN},
        )
    assert api.get(path).status_code == (410 if change == "expired" else 403)
    assert api.delete(path).json() == {"id": receipt.id, "status": "failed"}


def test_revoked_owner_still_interrupts_running_backend():
    api, auth, console, access, profile, _, _ = managed_export("schemoo")
    _sign_in(api)
    gateway = console._postgres = BlockingConsolePostgresGateway()
    receipt = console.reserve_read_target(
        "friend",
        connection_id=profile.id,
        database="analytics",
        namespace="public",
        console_id="con_" + "b" * 32,
        statements=["SELECT 2"],
        connection_access=access,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(
            console.run, "friend", receipt.id, connection_access=access
        )
        assert gateway.started.wait(1)
        _revoke(auth)
        response = api.delete(_path(receipt))
        worker.result(timeout=2)
    assert gateway.cancelled.is_set()
    assert console.get_owned("friend", receipt.id).status == "cancelled"
    assert response.status_code == 200
    assert response.json() in [
        {"id": receipt.id, "status": status} for status in ("running", "cancelled")
    ]


def test_cleanup_with_no_receipt_storage_only_interrupts_exact_protected_owner(
    monkeypatch,
):
    _, _, console, args = setup_target()
    gateway = console._postgres = RetainedReadGateway()
    owner = LOCAL_PROTOTYPE_USER_ID
    receipt = console.reserve_read_target(owner, **args, protect_result=True)
    console.run(owner, receipt.id)
    (session,) = gateway.sessions

    def unavailable(*args):
        raise ConsoleStorageUnavailableError("controlled receipt outage")

    monkeypatch.setattr(console._repository, "get_receipt", unavailable)
    with pytest.raises(ConsoleServiceError, match="controlled receipt outage"):
        console.cancel("stranger", None, receipt.id)
    assert not session.cancelled.is_set() and receipt.id in console._protected_results
    with pytest.raises(ConsoleServiceError, match="controlled receipt outage"):
        console.cancel(owner, None, receipt.id)
    assert session.cancelled.is_set() and receipt.id not in console._protected_results
    console.close()
