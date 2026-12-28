"""Operation-scoped capacity across the disposable --owners cohort."""

from dataclasses import replace
from uuid import uuid4

from schemii.common.metadata.membership import MemberIdentity, MembershipLost
from schemii.common.metadata.permits import (
    Limits,
    PermitBusy,
    PermitLedger,
    Termination,
    require_ticket,
)


class FixtureOwner:
    """The caller drives membership changes explicitly in this process lane."""

    live = True

    def __init__(self, state, ref=None):
        self.members = state.ledger
        self.ref = ref or state.member

    def guard(self, cursor, **kwargs):
        self.members.guard(cursor, self.ref, **kwargs)


def permits(state, ref=None):
    factory = state.metadata.connection_factory
    return PermitLedger(FixtureOwner(state, ref), factory, factory)


def refused(error, action, *args, **kwargs):
    try:
        action(*args, **kwargs)
    except error as failure:
        return failure
    raise AssertionError("unexpected admission")


def configure(state):
    ledger = permits(state)
    ledger.configure("fixture", Limits(4, 2, 2), expected_revision=0)
    ledger.configure("race", Limits(resource=1), expected_revision=0)
    ledger.configure("loss", Limits(deployment=1), expected_revision=0)
    ticket = ledger.acquire("race", resource="shared")
    assert ledger.finish(ticket, confirmed=True)


def acquire(state, actor, resource, operation=None):
    return permits(state).acquire(
        "fixture", actor=actor, resource=resource, operation=operation
    )


def saturated(state, *args):
    return refused(PermitBusy, acquire, state, *args).kind


def finish(state, *tickets):
    ledger = permits(state)
    for ticket in tickets:
        ledger.check(ticket)
        assert ledger.finish(ticket, confirmed=True)
        assert not ledger.finish(ticket, confirmed=True)


def shrink(state):
    ledger = permits(state)
    ledger.configure("fixture", Limits(4, 1, 1), expected_revision=1)
    refused(
        MembershipLost,
        ledger.configure,
        "fixture",
        Limits(4, 2, 2),
        expected_revision=1,
    )


def grow(state):
    ledger = permits(state)
    ledger.configure("fixture", Limits(4, 3, 3), expected_revision=2)
    tickets = [acquire(state, "a", "source") for _ in range(3)]
    assert saturated(state, "a", "source") == "actor"
    finish(state, *tickets)


def contest(state):
    try:
        return permits(state).acquire("race", resource="shared")
    except PermitBusy:
        return None


def pin(state, ticket):
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        state.ledger.guard(cursor, ticket.owner, role="api", existing=True)
        require_ticket(cursor, ticket, lane="race")
        refused(MembershipLost, require_ticket, cursor, ticket, lane="fixture")


def attempt(state, ticket):
    ledger = permits(state)
    refused(
        MembershipLost,
        ledger.acquire,
        "race",
        resource="unrelated",
        operation=ticket.operation,
    )
    finish(state, ticket)
    new = ledger.acquire("race", resource="shared", operation=ticket.operation)
    assert new.generation != ticket.generation
    assert not ledger.finish(ticket, confirmed=True)
    assert ledger.finish(new, confirmed=False)
    refused(MembershipLost, ledger.check, new)
    assert not ledger.finish(new, confirmed=True)
    assert ledger.stranded("race") == [new]
    assert not ledger.reconcile(new, lambda _: Termination(ticket, "terminated"))
    assert ledger.reconcile(new, lambda t: Termination(t, "reconciled"))


def drain(state):
    member = state.ledger.join(MemberIdentity(uuid4(), uuid4(), ("api",)))
    state.ledger.activate(member)
    ledger = permits(state, member)
    ticket = ledger.acquire("loss")
    state.ledger.drain(member)
    refused(MembershipLost, ledger.acquire, "loss")
    ledger.check(ticket)
    assert ledger.finish(ticket, confirmed=True)
    state.ledger.retire(member)


def abandon(state):
    ledger = permits(state)
    ticket = ledger.acquire("loss")
    assert not ledger.reconcile(ticket, lambda t: Termination(t, "terminated"))
    return ticket


def recover(state, ticket):
    ledger = permits(state)
    assert ledger.stranded("loss") == [ticket]
    refused(PermitBusy, ledger.acquire, "loss")
    refused(MembershipLost, ledger.finish, ticket, confirmed=True)
    assert not ledger.reconcile(ticket, lambda _: None)
    assert not ledger.reconcile(
        ticket, lambda t: Termination(replace(t, generation=uuid4()), "terminated")
    )
    # The supervisor has joined this exact process after its forced termination.
    assert ledger.reconcile(ticket, lambda _: Termination(ticket, "terminated"))
    assert not ledger.reconcile(ticket, lambda _: Termination(ticket, "terminated"))
    assert not ledger.stranded("loss")
    finish(state, ledger.acquire("loss"))


def provision(state):
    ledger = permits(state)
    for lane in ("target", "monitor", "report", "report-export"):
        ledger.configure(lane, Limits(resource=1), expected_revision=0)
    ledger.configure("retained", Limits(actor=1), expected_revision=0)


def bind(state, enabled):
    state.ledger.renew(state.member)
    state.connections.permits = permits(state) if enabled else None


def open_result(state, profile):
    from schemii.common.backends import TargetOperation
    from schemii.common.backends.results import Statement

    access = state.connections.for_product("schemii")
    with (
        access.use_operation(
            "owner_fixture", profile, TargetOperation.CONSOLE_READ
        ) as target,
        target.adapter.session("public") as session,
    ):
        state.result = session.open_read(
            (Statement("SELECT id FROM notes ORDER BY id"),), page_memory_bytes=4096
        )


def pressure(state, profile, held):
    from schemii.common.backends import TargetOperation
    from schemii.common.connections.admission import Claims

    binding = state.connections.for_product("schemoo").check_operation(
        "owner_fixture", profile, TargetOperation.MODEL_READ
    )
    ledger = state.connections.permits
    for lane in ("target", "retained"):
        if held:
            assert refused(PermitBusy, Claims, ledger, binding, lane).lane == lane
        else:
            Claims(ledger, binding, lane).close()
    Claims(ledger, binding, "monitor").close()


def close_result(state):
    state.result.close()
    state.result.close()


def report(state, profile):
    import asyncio
    from types import SimpleNamespace

    from schemii.common.backends import TargetOperation
    from schemii.common.connections.admission import Claims
    from schemii.schemer.admission import (
        ReportAdmission,
        ReportAdmissionMiddleware,
        admit_source,
        run_native,
    )

    service = state.connections
    binding = service.for_product("schemer").check_operation(
        "owner_fixture", profile, TargetOperation.REPORT_READ
    )

    def inspect():
        admit_source(binding)
        admit_source(binding)
        refused(PermitBusy, Claims, service.permits, binding, "report")
        Claims(service.permits, binding, "report-export").close()

    async def handler(scope, receive, send):
        await run_native(inspect)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    async def send(message):
        if message["type"] == "http.response.start":
            claim = await asyncio.to_thread(Claims, service.permits, binding, "report")
            await asyncio.to_thread(claim.close)

    async def check():
        app = SimpleNamespace(
            state=SimpleNamespace(
                report_admission=ReportAdmission(permits=service.permits)
            )
        )
        scope = dict(type="http", method="POST", path="/api/v1/schemer/query", app=app)
        await ReportAdmissionMiddleware(handler)(scope, None, send)

    asyncio.run(check())


def exercise_permits(owners, members, profile):
    first, last = members[0], members[-1]

    def call(key, action, *args):
        return owners.call((key,), action, *args)[key]

    call(first, configure)
    low = call(first, acquire, "a", "source")
    high = call(last, acquire, "a", "source")
    assert call(last, saturated, "a", "other") == "actor"
    assert call(first, saturated, "b", "source") == "resource"
    other = call(last, acquire, "b", "other")
    fourth = call(last, acquire, "c", "third")
    assert call(first, saturated, "d", "fourth") == "deployment"
    call(last, finish, other, fourth)
    call(first, shrink)
    call(first, finish, low)
    assert call(first, saturated, "different", "source") == "resource"
    call(last, finish, high)
    call(first, finish, call(first, acquire, "a", "source"))
    call(last, grow)
    winners = owners.call(members, contest)
    ((key, ticket),) = [(k, t) for k, t in winners.items() if t]
    owners.call(members, pin, ticket)
    call(key, attempt, ticket)
    call(last, drain)
    call(first, provision)
    owners.call(members, bind, True)
    try:
        call(first, open_result, profile)
        try:
            call(last, pressure, profile, True)
        finally:
            call(first, close_result)
        call(last, pressure, profile, False)
        call(last, report, profile)
    finally:
        owners.call(members, bind, False)
    return call(first, abandon)


def recover_permits(owners, members, ticket):
    owners.call((members[0],), recover, ticket)
    return dict(
        dimensions=["deployment", "actor", "resource"],
        joined_owner=True,
        consumers=["retained", "target", "monitor", "report"],
    )
