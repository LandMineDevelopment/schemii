"""Run in the --owners N --controls cohort, including its real process death."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from uuid import uuid4

from owner_permits import FixtureOwner, permits, refused
from owner_turns import ACTOR, start as assistants
from schemii.common.metadata.maintenance import Maintenance
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import Limits
from schemii.common.query_executions.watcher import Handle, Observation
from schemii.schemii.console.receipts import ConsoleTarget, maintain_receipts
from schemii.schemii.migrations.repository import (
    MigrationStorageUnavailableError,
    PostgresMigrationRepository,
)


def claim(state, ref=None):
    # No migration was submitted. Exercise the real independent admission
    # and empty SKIP LOCKED path while console cleanup is held elsewhere.
    current = PostgresMigrationRepository(
        state.lanes.ordinary, member=FixtureOwner(state, ref)
    )
    now = datetime.now(timezone.utc)
    assert (
        current.claim_next_execution(
            claimed_at=now, lease_owner="mls_" + "1" * 32, lease_expires_at=now
        )
        is None
    )


def hold_maintenance(state):
    started = Event()

    def interrupted(cursor):
        cursor.execute(
            "UPDATE metadata.maintenance_tasks SET affected=1000000 WHERE task='console'"
        )
        started.set()
        Event().wait(2)
        raise AssertionError("expected process loss")

    state.pool = ThreadPoolExecutor(max_workers=1)
    work = Maintenance(FixtureOwner(state), state.lanes.ordinary)
    state.future = state.pool.submit(work.advance, {"console": interrupted})
    assert started.wait(1)


def independent(state):
    claim(state)
    ledger = permits(state)
    ledger.configure("observation", Limits(1, 1, 1), expected_revision=0)
    ticket = ledger.acquire("observation", actor=ACTOR, resource="one")

    def check(cursor):
        cursor.execute("""
            SELECT occupied, active_owners FROM metadata.maintenance_capacity
            WHERE lane='observation'
        """)
        assert cursor.fetchone() == {"occupied": 1, "active_owners": 1}
        return state.metadata.ai_credentials.maintain(cursor)

    work = Maintenance(FixtureOwner(state), state.lanes.ordinary)
    try:
        assert work.advance({"credentials": check})
        assert not work.advance({"console": check, "credentials": check})
    finally:
        assert ledger.finish(ticket, confirmed=True)


def takeover(state, previous):
    def repair(cursor):
        return maintain_receipts(cursor, ttl=3600)

    pending = {"console": repair}
    old = Maintenance(FixtureOwner(state, previous), state.lanes.ordinary)
    refused(MembershipLost, old.advance, pending)
    refused(MigrationStorageUnavailableError, claim, state, previous)
    claim(state)
    current = Maintenance(FixtureOwner(state), state.lanes.ordinary)
    assert current.advance(pending)
    assert not current.advance({"console": repair})
    assistants(state)
    current.sweep(
        {
            "credentials": state.metadata.ai_credentials.maintain,
            "schemii": state.ai.maintain,
            **{name: store.maintain for name, store in state.chats.items()},
        }
    )
    with state.lanes.ordinary() as db:
        assert (
            db.execute("""
            SELECT count(*) AS n FROM metadata.maintenance_tasks WHERE completions = 1
        """).fetchone()["n"]
            == 5
        )
        assert (
            db.execute("""
            SELECT ready FROM metadata.maintenance_members
        """).fetchone()["ready"]
            >= 1
        )
        row = db.execute("""
            SELECT completions, affected FROM metadata.maintenance_tasks WHERE task='console'
        """).fetchone()
        assert row["completions"] == 1 and 2 <= row["affected"] < 1000000
    check_reservations(state)


def check_reservations(state):
    # Stop at the committed INSERT, before the service can remember its handle.
    profile = state.connections.get(ACTOR, state.profile)
    target = ConsoleTarget(state.profile, profile.revision, "conformance", "public")
    editor = "con_" + uuid4().hex
    now = datetime.now(timezone.utc)

    def reserve():
        return state.repo.reserve(
            ACTOR, None, editor, None, target, ["SELECT 1"], 1, now - timedelta(hours=2)
        ).execution.id

    def sweep():
        with state.lanes.ordinary() as db, db.cursor() as cursor:
            maintain_receipts(cursor, ttl=3600)

    def age(key):
        with state.lanes.ordinary() as db:
            db.execute(
                "UPDATE schemii.console_executions SET created_at=clock_timestamp()-interval '2 hours' "
                "WHERE id=%s",
                (key,),
            )

    first = reserve()
    sweep()
    assert state.repo.get(ACTOR, first).execution.status == "reserved"
    age(first)
    with state.lanes.ordinary() as db:
        db.execute(
            "SELECT id FROM schemii.console_executions WHERE id=%s FOR UPDATE", (first,)
        )
        sweep()
    assert state.repo.get(ACTOR, first).execution.status == "reserved"
    sweep()
    assert state.repo.get(ACTOR, first).execution.status == "failed"
    assert state.repo.claim(ACTOR, first, now) is None
    second = reserve()
    claimed = state.repo.claim(ACTOR, second, now)
    assert claimed is not None and claimed.generation is not None
    age(second)
    sweep()
    assert state.repo.get(ACTOR, second).execution.status == "running"
    state.repo.fail(
        ACTOR,
        second,
        code="fixture",
        message="Fixture ended",
        statement_index=None,
        cancelled=False,
        now=now,
    )
    state.controls.publish(
        {Handle(second, claimed.generation): Observation(finished=True)}
    )
