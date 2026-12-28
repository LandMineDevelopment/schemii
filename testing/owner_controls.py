"""Dedicated --owners N --controls. Keep the real Stop path out of the fast lane."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from threading import Event
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.query_executions.commands import interruptible
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import SnapshotReadError
from uuid import uuid4

from bulk_cancellation import SLEEP, wait_for_sleep
from owner_capacity import lanes
from owner_permits import FixtureOwner, refused, provision, bind, verify_handle
from owner_maintenance import hold_maintenance, independent, renewal, takeover
from schemii.common.backends import TargetOperation
from schemii.common.backends.console import (
    ConsoleTransactionCommand,
    ConsoleTransactionCreate,
    ConsoleTransactionExecutionCreate,
)
from schemii.common.backends.results import Statement
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.common.errors import MetadataCapacityError
from schemii.common.query_executions.watcher import Handle, Observation
from schemii.schemii.console.repository import PostgresConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository

ACTOR = "owner_fixture"
ROWS = Statement("SELECT id FROM notes ORDER BY id")


def start(state, profile):
    state.profile = profile
    state.lanes = lanes(state, 2)
    state.repo = PostgresConsoleRepository(
        state.lanes.ordinary,
        owner=FixtureOwner(state),
        control_factory=state.lanes.control,
    )
    state.controls = state.repo.controls
    state.workspaces = PostgresWorkspaceRepository(state.lanes.ordinary)
    state.access = state.connections.for_product("schemii")
    state.offset = timedelta()
    state.console = ConsoleService(
        clock=lambda: datetime.now(timezone.utc) + state.offset,
        repository=state.repo,
        workspaces=state.workspaces,
        connection_access=state.access,
        backends=state.connections.backends,
    )


def finish(state):
    state.console.close()
    state.lanes.close()


def reserve(state, *sql):
    return state.console.reserve_read_target(
        ACTOR,
        connection_id=state.profile,
        database="conformance",
        namespace="public",
        console_id="con_" + uuid4().hex,
        statements=list(sql) or [ROWS],
        row_page_size=1,
    ).id


def expire_reservation(state):
    key = reserve(state)
    state.offset = timedelta(hours=1)
    try:
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if read(state, key) == "failed":
                assert not execute(state, key)
                return
            sleep(0.03)
        raise AssertionError("expired reservation still occupied the editor")
    finally:
        state.offset = timedelta()


def execute(state, key):
    state.console.run(ACTOR, key)
    return tuple(r.id for r in state.console.get_owned(ACTOR, key).results)


def read(state, key):
    return state.console.get_owned(ACTOR, key).status


def stop(state, key):
    ack = state.console.cancel_owned(ACTOR, key)
    assert set(ack.model_dump()) == {"id", "status"} and ack.id == key
    return ack.status


def busy_stop(state, key):
    ordinary = state.lanes.ordinary
    with ordinary(), ordinary():
        refused(MetadataCapacityError, ordinary)
        assert stop(state, key) == "cancelled"
        assert state.controls.status(ACTOR, key) == (None, "confirmed")


def lose_publication(state, key):
    ordinary = state.lanes.ordinary
    with ExitStack() as held:
        def exhaust():
            held.enter_context(ordinary())
            held.enter_context(ordinary())
            refused(MetadataCapacityError, ordinary)
            raise ConsoleServiceError(503, "fixture_unavailable", "Session check failed.")

        state.console.run(ACTOR, key, check_session=exhaust)
        refused(MetadataCapacityError, ordinary)
        deadline = monotonic() + 2
        while state.controls.status(ACTOR, key) != (None, "unconfirmed"):
            assert monotonic() < deadline, "control lane failed to retire joined work"
            sleep(0.03)
    assert read(state, key) == "failed"
    assert not execute(state, key)


def stale(state, key):
    # A valid local owner cannot acknowledge a different generation.
    state.controls.publish(
        {Handle(key, uuid4()): Observation(stopped=True, finished=True)}
    )
    assert state.controls.status(ACTOR, key) == (None, "active")


def wrong_actor(state, key):
    for action in state.controls.status, state.console.cancel_owned:
        assert refused(ConsoleServiceError, action, "other", key).status == 404


def confirmed(state, key):
    deadline = monotonic() + 2
    while monotonic() < deadline:
        _, control = state.controls.status(ACTOR, key)
        if control == "confirmed":
            return
        assert control == "requested"
        sleep(0.03)
    raise AssertionError("owner did not confirm Stop")


def close_one(state, key, result):
    state.console.close_owned_result(ACTOR, key, result)


def stream_sibling(state, key, closed, other):
    page = state.console.page
    assert (
        refused(ConsoleServiceError, page, ACTOR, None, key, closed, None).status == 410
    )
    assert page(ACTOR, None, key, other, None).rows == [[1]]
    state.stream = state.console.export_csv(ACTOR, None, key, other)
    assert next(state.stream).strip() == b"id"


def no_more_rows(state):
    assert refused(ConsoleServiceError, next, state.stream).status == 410
    state.stream.close()


def create_workspace(state):
    return state.workspaces.create(
        ACTOR,
        WorkspaceCreateRecord(
            name="Control " + uuid4().hex,
            connection_id=state.profile,
            database="conformance",
            namespace="public",
        ),
        expected_connection_revision=state.connections.get(
            ACTOR, state.profile
        ).revision,
    )


def transaction(state, ws):
    tx = state.console.create_transaction(
        ACTOR,
        ws.id,
        ConsoleTransactionCreate(
            console_id="con_" + uuid4().hex,
            expected_workspace_revision=ws.revision,
            expected_settings_revision=state.console.settings(ACTOR).revision,
        ),
    )
    return ws.id, tx.id, tx.revision


def start_blocked(state, explicit, ws, controlled=False):
    state.pool = ThreadPoolExecutor(max_workers=1)
    if explicit:
        workspace, tx, revision = transaction(state, ws)
        key = state.console.reserve_transaction_execution(
            ACTOR,
            workspace,
            tx,
            ConsoleTransactionExecutionCreate(
                expected_revision=revision,
                statements=["SELECT 1", SLEEP.sql],
            ),
        ).id
        state.future = state.pool.submit(state.console.run_transaction, ACTOR, key)
    else:
        key = reserve(state, SLEEP)
        (result,) = execute(state, key)
        action = f"GET /api/v1/common/query-executions/{key}/results/{result}"
        request = state.console.commands.reserve(ACTOR, action) if controlled else None

        def page():
            return state.console.page(ACTOR, None, key, result, None)

        def fetch():
            if request is None:
                return page()
            live = state.console.commands.claim(ACTOR, request, action)
            try:
                with live.listen():
                    return page()
            finally:
                live.finish()

        state.future = state.pool.submit(fetch)
        if request:
            return key, request
    return key


def blocked(state, explicit):
    with (
        state.access.use_operation(
            ACTOR, state.profile, TargetOperation.CONSOLE_READ
        ) as target,
        target.adapter.session("public") as db,
    ):
        deadline = monotonic() + 3
        if explicit:
            assert not wait_for_sleep(db, deadline)
            return
        # The server sees FETCH rather than SELECT when an owned portal is waiting.
        active = Statement(
            "SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
            "AND usename=current_user AND state='active' AND wait_event='PgSleep' "
            "AND query ILIKE 'FETCH %'"
        )
        while monotonic() < deadline:
            if db.execute((active,))[0].rows == ((1,),):
                return
            sleep(0.02)
        raise AssertionError("the cursor did not start fetching")


def join(state, key, explicit):
    try:
        if explicit:
            state.future.result(timeout=2)
            assert read(state, key) == "cancelled"
        else:
            failure = refused(ConsoleServiceError, state.future.result, timeout=2)
            assert failure.status in (410, 502)
            assert read(state, key) == "succeeded"
    finally:
        state.pool.shutdown()


def capacity(state):
    snapshot = state.console.observation_snapshot()
    assert all(
        snapshot[name] == 0
        for name in (
            "readSessionHandles",
            "manualTransactionHandles",
            "activeTargetHandles",
            "transientResults",
        )
    )


def prepare_loss(state, ws):
    claim = transaction(state, ws)
    # Simulate interruption after the durable checkpoint but before outcome recording.
    state.repo.set_commit_pending(ACTOR, *claim, True)
    return claim, reserve(state)


def recover_during_renewal(state, member):
    # The peer still sees the old deadline while a live heartbeat is committing.
    connect = state.metadata.connection_factory
    with connect() as db:
        db.execute(
            "UPDATE metadata.app_members SET expires_at=clock_timestamp()+interval '60 ms' "
            "WHERE incarnation=%s", (member.incarnation,),
        )
    with connect() as db:
        changed = db.execute(
            "UPDATE metadata.app_members SET expires_at=clock_timestamp()+interval '30 s' "
            "WHERE incarnation=%s AND expires_at>clock_timestamp()", (member.incarnation,),
        )
        assert changed.rowcount == 1
        db.execute("SELECT pg_sleep(0.07)")
        state.console.recover()


def inspect_loss(state, claim, key, recovered):
    if not recovered:
        state.console.recover()
    workspace, tx, revision = claim
    actual = state.console.get_transaction(ACTOR, workspace, tx)
    assert actual.status == ("uncertain" if recovered else "open")
    if recovered:
        assert state.controls.status(ACTOR, key) == (None, "unconfirmed")
        assert not execute(state, key) and read(state, key) == "failed"
    else:
        assert read(state, key) == "reserved"
        if not state.repo.get_transaction(ACTOR, tx).local:
            error = refused(
                ConsoleServiceError,
                state.console.commit_transaction,
                ACTOR,
                workspace,
                tx,
                ConsoleTransactionCommand(expected_revision=revision),
            )
            assert error.code == "console_wrong_runtime"
        assert state.repo.get_transaction(ACTOR, tx).commit_pending


def book(state):
    return state.console.commands.reserve(ACTOR, "POST /report")


def listen(state, key, early):
    controls = state.console.commands
    assert (
        refused(ConsoleServiceError, controls.claim, ACTOR, key, "POST /other").status
        == 404
    )
    if early:
        assert (
            refused(
                ConsoleServiceError, controls.claim, ACTOR, key, "POST /report"
            ).status
            == 409
        )
        return
    live = controls.claim(ACTOR, key, "POST /report")
    ready, signal = Event(), Event()

    def background():
        try:
            budget = ReadBudget.start()
            with (
                live.listen(),
                interruptible(budget.cancel.cancel),
                budget.cancel.attach(signal.set),
            ):
                ready.set()
                assert signal.wait(2)
                assert (
                    refused(SnapshotReadError, budget.check).code
                    == "snapshot_cancelled"
                )
                refused(ConsoleCancelledError, live.check)
        finally:
            live.finish()

    state.pool = ThreadPoolExecutor(1)
    state.future = state.pool.submit(background)
    assert ready.wait(1)


def interrupt(state, key, early):
    controls = state.console.commands
    assert (
        refused(ConsoleServiceError, controls.status, "other", key, stop=True).status
        == 404
    )
    assert controls.status(ACTOR, key, stop=True) == (
        "confirmed" if early else "requested"
    )


def drained(state, key):
    with state.pool:
        state.future.result(timeout=2)
    drained_request(state, key)


def drained_request(state, key):
    assert state.console.commands.status(ACTOR, key, stop=True) == "confirmed"


def exercise_controls(
    report, stage, owners, members, joined, profile, contract, enroll
):
    def call(member, action, *args):
        return owners.call([member], action, *args)[member]

    count = len(members)
    issuer, observer, remote = (members[i % count] for i in range(3))
    with stage("reserve-stop"):
        owners.call(members, start, profile)
        key = call(issuer, reserve)
        call(issuer, stale, key)
        call(remote, wrong_actor, key)
        if observer != issuer:
            assert not call(observer, execute, key)
        assert call(observer, read, key) == "reserved"
        call(remote, busy_stop, key)
        assert call(remote, stop, key) == "cancelled"
        assert not call(issuer, execute, key)
        call(observer, confirmed, key)
    with stage("lost-publication"):
        call(issuer, lose_publication, call(issuer, reserve))
    with stage("request-control"):
        key = call(issuer, book)
        call(remote, interrupt, key, True)
        call(observer, listen, key, True)
        key = call(issuer, book)
        call(observer, listen, key, False)
        call(remote, interrupt, key, False)
        call(observer, drained, key)
    with stage("expire-reservation"):
        call(issuer, expire_reservation)
    with stage("close-and-export"):
        call(issuer, provision)
        call(issuer, bind, True)
        key = call(issuer, reserve, ROWS, ROWS)
        first, second = call(issuer, execute, key)
        call(remote, verify_handle, key, second, joined[issuer])
        call(remote, close_one, key, first)
        call(issuer, stream_sibling, key, first, second)
        assert call(remote, stop, key) == "succeeded"
        call(issuer, no_more_rows)
        call(observer, confirmed, key)
        assert call(observer, read, key) == "succeeded"
        call(issuer, capacity)
        call(remote, verify_handle, key, second, None)
        call(issuer, bind, False)
    ws = call(issuer, create_workspace)
    with stage("migration-renewal"):
        call(issuer, renewal, ws.id)
    with stage("request-fetch"):
        key, request = call(issuer, start_blocked, False, ws, True)
        call(observer, blocked, False)
        call(remote, interrupt, request, False)
        call(issuer, join, key, False)
        call(observer, drained_request, request)
        call(issuer, capacity)
    for explicit in (False, True):
        issuer, observer, remote = observer, remote, issuer
        with stage("second-statement" if explicit else "blocked-fetch"):
            key = call(issuer, start_blocked, explicit, ws)
            call(observer, blocked, explicit)
            assert call(observer, read, key) == ("running" if explicit else "succeeded")
            call(remote, stop, key)
            call(issuer, join, key, explicit)
            call(observer, confirmed, key)
            call(issuer, capacity)
    with stage("commit-pending"):
        claim, key = call(issuer, prepare_loss, ws)
        if observer != issuer:
            call(observer, recover_during_renewal, joined[issuer])
        call(observer, inspect_loss, claim, key, False)
    with stage("independent-maintenance"):
        call(issuer, hold_maintenance)
        if observer != issuer:
            call(observer, independent)
    with stage("replace-query-owner"):
        peers = owners.lose(issuer)
        members = owners.grow(count)
        (replacement,) = [key for key in members if key not in peers]
        report.update(lost=issuer, replacements=[replacement], survivors=peers)
        call(replacement, enroll, contract, joined[issuer])
        call(replacement, start, profile)
        call(replacement, takeover, joined[issuer])
        call(replacement, inspect_loss, claim, key, True)
        owners.call(members, finish)
