"""Exercise the local read registry with the real serialized identity writer."""

from contextlib import contextmanager

import pytest

from schemii.common.auth.service import AuthService
from schemii.common.connections.operations import TargetOperation
from schemii.common.sqlite.reader import ReadResult
from schemii.schemii.console.snapshot_reads import (
    ReadScope,
    RetainedRead,
    SnapshotReads,
)
from tests.integration.test_snapshot_workspaces_postgres import (
    managed as managed,
    upgrade_database as upgrade_database,
)
from tests.test_sqlite_reader import _fails


@pytest.mark.parametrize("restore_during_commit", [False, True])
def test_regrant_and_rollback_preserve_only_current_reads(
    managed, restore_during_commit
):
    connect, _, binding = managed
    profile = binding.identity.profile_id
    actor = binding.actor_id
    reads = SnapshotReads()
    operation = TargetOperation.CONSOLE_READ
    workspace = "sw_" + "a" * 32
    scope = ReadScope(workspace, binding, "b" * 64)
    rolled_back = False
    occupied = False
    after_commit = None
    fresh = None

    @contextmanager
    def one_slot():
        nonlocal occupied, after_commit
        assert not occupied
        occupied = True
        try:
            with connect() as db:
                yield db
                if rolled_back:
                    raise RuntimeError("commit failed")
        finally:
            occupied = False
        if after_commit:
            callback, after_commit = after_commit, None
            callback()

    auth = AuthService(one_slot, enabled=True, setup_token="unused")
    auth.watch_snapshot_grants(reads.grants_changing)

    def check(op, budget):
        assert auth.connection_access(actor, profile, "schemii")
        return scope

    def reserve():
        return reads.reserve(actor, workspace, operation, check=check).read_id

    def run(key):
        reads.execute(
            actor,
            workspace,
            key,
            operation,
            check=check,
            run=lambda *_: RetainedRead(ReadResult(("n",), ((1,),))),
        )

    page, pending = reserve(), reserve()
    run(page)
    with auth.store.transaction(write=True) as state:
        grant = state["roles"]["reader"]["connections"].pop()
        state["roles"]["other"]["connections"].append(grant)
    assert set(reads._handles) == {page, pending}
    rolled_back = True
    with pytest.raises(RuntimeError, match="commit failed"):
        with auth.store.transaction(write=True) as state:
            state["roles"]["other"]["connections"].clear()
    rolled_back = False
    with reads.delivery(actor, workspace, page, check=check) as retained:
        assert retained.result.rows == ((1,),)

    def restore():
        nonlocal fresh
        with auth.store.transaction(write=True) as state:
            state["roles"]["reader"]["connections"].append(grant)
        assert not reads._handles
        fresh = reserve()

    # A second writer can win the identity lock immediately after PostgreSQL
    # commits, before the original writer's local cleanup runs.
    if restore_during_commit:
        after_commit = restore
    with auth.store.transaction(write=True) as state:
        state["roles"]["other"]["connections"].clear()
    if not restore_during_commit:
        assert not reads._handles
        restore()
    assert fresh is not None
    assert set(reads._handles) == {fresh}
    with _fails("snapshot_stale"):
        run(pending)
    with _fails("snapshot_stale"):
        with reads.delivery(actor, workspace, page, check=check, export=True):
            pytest.fail("Old result was published")
    run(fresh)
    reads.close()
