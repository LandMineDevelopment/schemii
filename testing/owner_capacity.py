"""Shared metadata budgets in the disposable --owners PostgreSQL cluster."""

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.capacity import ClusterMetadata, LANES, MetadataBudget
from schemii.common.metadata.database import MetadataReadinessProbe
from schemii.common.metadata.membership import MemberIdentity, Membership

BUDGET = MetadataBudget(ordinary=3, control=2, readiness=1)
PIN = 0x534348454D5031


def lanes(state, local, *, budget=BUDGET, mode="direct"):
    config = replace(
        state.metadata.serving.config,
        maximum_connections=local,
        target_host_aliases=("metadata.fixture",),
    )
    return ClusterMetadata.create(
        config,
        mode=mode,
        budget=budget,
        password_files=dict.fromkeys(LANES, config.password_file),
        endpoint_aliases=(("pool.fixture", 6432),),
    )


def policy(state):
    for mode in ("transaction", "statement", "session"):
        try:
            lanes(state, 1, mode=mode)
        except ValueError:
            continue
        raise AssertionError("unverified endpoint mode admitted")

    for invalid in (replace(BUDGET, ordinary=4), replace(BUDGET, administrative=100)):
        with closing(lanes(state, 1, budget=invalid)) as access:
            try:
                MetadataReadinessProbe(access.readiness)()
            except MetadataStorageUnavailableError:
                continue
            raise AssertionError("incompatible capacity admitted")

    with closing(lanes(state, 1)) as access:
        check = access.target_policy.validate
        for host, port in (
            ("127.0.0.1", 55432),
            ("METADATA.FIXTURE.", 55432),
            ("pool.fixture", 6432),
        ):
            try:
                check(SimpleNamespace(host=host, port=port))
            except ConnectionTargetForbiddenError:
                continue
            raise AssertionError("metadata alias admitted")
        check(SimpleNamespace(host="127.0.0.1", port=5432))
        MetadataReadinessProbe(access.readiness)()


def recovered(state):
    with closing(lanes(state, 1)) as access:
        assert access.ordinary.query_auth("SELECT 1 AS ok", ()) == [{"ok": 1}]
        assert access.ordinary.admission_snapshot().idle == 0


def hold(state, local, count):
    state.lanes = lanes(state, local)
    if not hasattr(state, "held"):
        state.held = []
    assert not state.lanes.ordinary.admission_snapshot().physical_opens
    state.held.append((state.lanes, [state.lanes.ordinary() for _ in range(count)]))
    assert state.lanes.ordinary.admission_snapshot().active == count


def saturated(state):
    access = state.lanes
    before = access.ordinary.admission_snapshot()
    try:
        with access.ordinary():
            raise AssertionError("shared ordinary budget exceeded")
    except MetadataStorageUnavailableError:
        after = access.ordinary.admission_snapshot()
        assert after.rejected == before.rejected
        assert after.connection_failures == before.connection_failures + 1
        assert after.active == before.active
    ledger = Membership(access.control, state.ledger.contract)
    ledger.renew(state.member)
    draining = ledger.join(MemberIdentity(uuid4(), uuid4(), ("api",)))
    ledger.activate(draining)
    ledger.drain(draining)
    ledger.renew(draining)
    MetadataReadinessProbe(access.readiness)()
    with access.migration() as migration:
        row = migration.execute(
            "SELECT pg_backend_pid() AS pid, pg_try_advisory_lock(%s) AS locked", (PIN,)
        ).fetchone()
        assert row["locked"]
        migration.commit()
        with access.recovery() as recovery, recovery.cursor() as cursor:
            ledger.guard(cursor, draining, role="api", existing=True)
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired", (PIN,))
            assert not cursor.fetchone()["acquired"]
        assert (
            migration.execute(
                "SELECT pg_backend_pid() AS pid, pg_advisory_unlock(%s) AS locked",
                (PIN,),
            ).fetchone()
            == row
        )
    ledger.retire(draining)


def release(state):
    for access, held in state.held:
        for db in held:
            db.close()
        access.close()
        assert not access.ordinary.admission_snapshot().active


def exercise_capacity(owners, members):
    first, last = (members[0],), (members[-1],)
    owners.call(first, policy)
    # With N=1 the two factories intentionally share a process.
    owners.call(first, hold, 1, 1)
    owners.call(last, hold, 4, 2)
    owners.call(last, saturated)
    if first != last:
        owners.call(first, release)
    owners.call(last, release)
    owners.call(first, recovered)
    return dict(ordinary=3, reserved=list(LANES[1:]))
