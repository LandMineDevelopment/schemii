"""One-use reservations on the actual shared deployment in --owners N."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

from owner_permits import FixtureOwner, permits, refused
from schemii.common.metadata.membership import MemberIdentity, MembershipLost
from schemii.common.metadata.permits import Ticket
from schemii.common.metadata.routing import (
    Dispatch,
    ReservationConflict,
    Routes,
    Selection,
)


def authority(selection):
    def check(cursor, operation, *, locked):
        assert operation
        return selection

    return check


def submit(state, operation, choice):
    state.ledger.renew(state.member)
    routes = Routes(state.ledger, FixtureOwner(state))
    try:
        return routes.reserve(operation, authority(choice))
    except ReservationConflict:
        return None


def resolve(state, key, choice):
    routes = Routes(state.ledger, FixtureOwner(state))
    assert routes.resolve(key, authority(choice)) == choice.ticket.owner
    if state.member != choice.ticket.owner:
        refused(MembershipLost, routes.consume, key, authority(choice))


def once(state, key, operation, choice):
    routes = Routes(state.ledger, FixtureOwner(state))
    for change in (
        dict(actor="another"),
        dict(publication=2),
        dict(grant_revision=2),
        dict(binding_revision=2),
        dict(ticket=replace(choice.ticket, generation=uuid4())),
    ):
        refused(
            PermissionError, routes.consume, key, authority(replace(choice, **change))
        )

    def race():
        try:
            return routes.consume(key, authority(choice))
        except ReservationConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: race(), range(2)))
    assert results.count(Dispatch(operation, choice)) == results.count(None) == 1
    refused(ReservationConflict, routes.resolve, key, authority(choice))
    refused(ReservationConflict, routes.reserve, operation, authority(choice))


def drain(state):
    ledger = state.ledger
    member = ledger.join(MemberIdentity(uuid4(), uuid4(), ("api",)))
    ledger.activate(member)
    ingress = Routes(ledger, FixtureOwner(state))
    receiver = Routes(ledger, FixtureOwner(state, member))
    lane = permits(state, member)
    ticket = lane.acquire("race", resource="route")
    fresh = authority(Selection("actor", ticket, 1, 0, 1))
    existing = authority(Selection("actor", ticket, 1, 0, 1, "race"))
    expired = ingress.reserve(uuid4(), fresh)
    with state.metadata.connection_factory() as db:
        db.execute(
            "UPDATE metadata.owner_routes SET expires_at=clock_timestamp() WHERE reservation=%s",
            (expired,),
        )
    refused(ReservationConflict, receiver.consume, expired, fresh)
    pending = ingress.reserve(uuid4(), fresh)
    ledger.drain(member)
    refused(MembershipLost, ingress.reserve, uuid4(), fresh)
    refused(MembershipLost, receiver.consume, pending, fresh)
    key = ingress.reserve(uuid4(), existing)
    assert ingress.resolve(key, existing) == member
    assert receiver.consume(key, existing).selection.ticket == ticket
    key = ingress.reserve(uuid4(), existing)
    assert lane.finish(ticket, confirmed=True)
    refused(MembershipLost, receiver.consume, key, existing)
    ledger.retire(member)


def replaced(state, key, choice):
    routes = Routes(state.ledger, FixtureOwner(state))
    refused(MembershipLost, routes.resolve, key, authority(choice))
    refused(MembershipLost, routes.consume, key, authority(choice))


def exercise_routes(owners, keys, joined, stranded):
    for receiver in keys:
        op = uuid4()
        choice = Selection("actor", Ticket(joined[receiver], op, uuid4()), 1, 1, 1)
        contenders = owners.call(keys[:2], submit, op, choice)
        (key,) = [r for r in contenders.values() if r]
        owners.call(keys[:3], resolve, key, choice)
        owners.call((receiver,), once, key, op, choice)
    owners.call(keys[-1:], drain)
    choice = Selection("actor", stranded, 1, 0, 1, "loss")
    key = owners.call(keys[-1:], submit, uuid4(), choice)[keys[-1]]
    assert key
    return key, choice
