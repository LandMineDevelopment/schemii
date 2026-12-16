"""A rejected assistant write must release its workspace before dispatch."""

from datetime import timedelta

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.common.postgres.console.models import ConsoleExecutionCreate
from schemii.schemii.ai.write_actions import execute_write
from tests.test_console import FakeConsoleTransaction
from tests.test_schemii_managed_background_connections import _application, _revoke


@pytest.mark.parametrize("change", ["revoke", "replace"])
def test_denied_write_releases_workspace_and_preserves_peer(monkeypatch, change):
    app, auth, profile, workspace, postgres = _application()
    services = app.state.services
    console = services.console
    native = FakeConsoleTransaction()
    postgres.open_console_transaction = lambda *_: native
    with auth.store.transaction() as state:
        grants = state["roles"]["readers"]["connections"]

    peer = console.reserve_read_target(
        "reader",
        connection_id=profile.id,
        database=workspace.database,
        namespace=workspace.namespace,
        console_id="con_" + "a" * 32,
        statements=["SELECT 1"],
    )
    reserve = console.reserve_transaction_execution
    reserved = []

    def change_after_reservation(*args):
        receipt = reserve(*args)
        reserved.append(receipt)
        if change == "revoke":
            _revoke(auth)
        else:
            services.connections.update_schemii_owned(
                profile.id,
                PostgresConnectionUpdate(
                    expected_revision=profile.revision, name="Changed"
                ),
            )
        return receipt

    monkeypatch.setattr(
        console, "reserve_transaction_execution", change_after_reservation
    )
    with pytest.raises(ApiProblem) as denied:
        execute_write(
            services,
            "reader",
            workspace.id,
            workspace.revision,
            {"statements": ["UPDATE items SET id = 1"]},
        )
    assert denied.value.code == (
        "connection_not_found" if change == "revoke" else "target_changed"
    )
    (receipt,) = reserved
    assert not native.executed and not native.committed
    assert native.rolled_back and native.closed
    transaction = console.get_transaction(
        "reader", workspace.id, receipt.transaction_id
    )
    assert transaction.status == "rolled_back"
    previous = console.get_owned("reader", receipt.id)
    if change == "revoke":
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"] = grants

    # Pruning removes terminal receipts only. A stranded reservation would
    # still prevent any subsequent read in this workspace.
    console._repository.prune_operational_receipts(
        previous.updated_at + timedelta(days=1)
    )
    assert console.get_owned("reader", peer.id).status == "reserved"
    request = ConsoleExecutionCreate(
        console_id="con_" + "b" * 32,
        mode="managed_read",
        expected_workspace_revision=workspace.revision,
        expected_settings_revision=console.settings("reader").revision,
        statements=["SELECT 1"],
    )
    following = console.reserve("reader", workspace.id, request)
    assert previous.status == "cancelled"
    assert previous.error_code == "postgres_console_cancelled"
    assert not previous.completed_statement_indexes
    read = FakeConsoleTransaction()

    def execute_read(connection, namespace, statements, *, on_started):
        assert on_started(read.backend_pid)
        return read.execute(statements)

    postgres.execute_console = execute_read
    console.run("reader", following.id)
    assert console.get_owned("reader", following.id).status == "succeeded"
    assert read.executed == [("SELECT 1",)]
    console.cancel_owned("reader", peer.id)
