"""Dedicated upgrade barrier proof on the launcher's disposable owner database."""

import asyncio
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

from owner_capacity import lanes
from owner_permits import FixtureOwner, Termination, permits, refused
from schemii.common.metadata.database import MetadataMigrator, packaged_migrations
from schemii.common.metadata.membership import (
    SERVING_LOCK,
    BuildProtocols,
    MemberIdentity,
    MembershipLost,
)
from schemii.common.metadata.permits import Limits
from psycopg.conninfo import make_conninfo
from schemii.common.metadata.serving import AlreadyServing, ServingOwner
from schemii.schemii.console.control_store import ManagedControls
from schemii.upgrades import Change, REQUIRED_LANES, UpgradeHold, Upgrader, released

PACKAGES = tuple(
    f"schemii.{product}.metadata.migrations"
    for product in ("common", "schemii", "schemoo", "schemer")
)


def reject_mismatched_history(state, change):
    # The disposable owner database simulates one newer, unknown migration.
    with state.metadata.connection_factory() as db:
        future = db.execute("""
            INSERT INTO metadata.schema_migrations(version,name,checksum)
            SELECT max(version)+1,'future-fixture.sql',repeat('a',64)
              FROM metadata.schema_migrations RETURNING version
        """).fetchone()["version"]
    try:
        with closing(lanes(state, 1)) as access:
            error = refused(
                UpgradeHold, Upgrader(access.migration, PACKAGES).begin, change
            )
            assert "Incompatible installed" in str(error)
        assert state.ledger.renew(state.member) == "ready"
    finally:
        with state.metadata.connection_factory() as db:
            db.execute(
                "DELETE FROM metadata.schema_migrations WHERE version=%s AND name='future-fixture.sql'",
                (future,),
            )
    history = packaged_migrations(PACKAGES)
    with state.metadata.connection_factory() as db:
        last = db.execute(
            "DELETE FROM metadata.schema_migrations WHERE version=%s RETURNING *",
            (history[-1].version,),
        ).fetchone()
        # A legitimate upgrade from the preceding release still has one valid suffix.
        assert MetadataMigrator(history).installed_prefix(db) == history[:-1]
    try:
        with closing(lanes(state, 1)) as access:
            error = refused(
                UpgradeHold, Upgrader(access.migration, PACKAGES).begin, change
            )
            assert "differ from the deployment" in str(error)
        assert state.ledger.renew(state.member) == "ready"
    finally:
        with state.metadata.connection_factory() as db:
            db.execute(
                """
                INSERT INTO metadata.schema_migrations(version,name,checksum,applied_at)
                VALUES (%(version)s,%(name)s,%(checksum)s,%(applied_at)s)
            """,
                last,
            )


def compatible(state, change):
    identity = MemberIdentity(uuid4(), uuid4(), ("api",))
    overlap = BuildProtocols(**{part: (1, 2) for part in vars(BuildProtocols())})
    ledger = state.ledger
    for part in vars(overlap):
        build = replace(overlap, **{part: (2,)})
        refused(MembershipLost, ledger.join, replace(identity, protocols=build))
    with closing(lanes(state, 1)) as access, state.metadata.connection_factory() as db:
        assert db.execute(
            "SELECT pg_try_advisory_xact_lock(%s) AS held", (SERVING_LOCK,)
        ).fetchone()["held"]
        refused(UpgradeHold, Upgrader(access.migration, PACKAGES).begin, change)
        refused(MembershipLost, ledger.join, identity)
    added = ledger.join(replace(identity, protocols=overlap))
    ledger.activate(added)
    ledger.drain(added)
    ledger.retire(added)
    ledger.renew(state.member)
    grants = permits(state)
    grants.configure("upgrade", Limits(deployment=1), expected_revision=0)
    factory = state.metadata.connection_factory
    controls = ManagedControls(FixtureOwner(state), factory, factory).commands(None)
    controls.claim("owner_fixture", controls.reserve("owner_fixture", "read"), "read")
    return grants.acquire("upgrade")


def drain(state):
    owner, ledger = state.member, state.ledger
    assert ledger.renew(owner) == "draining"
    refused(MembershipLost, ledger.join, MemberIdentity(uuid4(), uuid4(), ("api",)))
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        refused(MembershipLost, ledger.guard, cursor, owner)
        ledger.guard(cursor, owner, existing=True)
    ledger.acknowledge_drain(owner)
    ledger.retire(owner)


def begin(state, change):
    with closing(lanes(state, 1)) as access:
        upgrade = Upgrader(access.migration, PACKAGES)
        upgrade.begin(change)
        refused(UpgradeHold, upgrade.apply, change, uuid4())


def block(state, change, ticket, killed):
    with closing(lanes(state, 1)) as access:
        upgrade = Upgrader(access.migration, PACKAGES)
        assert "unconfirmed" in str(
            refused(UpgradeHold, upgrade.apply, change, uuid4())
        )
        upgrade.confirm_stop(ticket.owner, killed)
        refused(UpgradeHold, upgrade.confirm_stop, ticket.owner, uuid4())
        with state.metadata.connection_factory() as db:
            result = db.execute(
                "SELECT outcome, finished_at FROM metadata.query_controls WHERE runtime_id=%s",
                (ticket.owner.incarnation,),
            ).fetchone()
            assert result["outcome"] == "unconfirmed" and result["finished_at"]
            assert not released(db, ticket.owner)
        assert "permits" in str(refused(UpgradeHold, upgrade.apply, change, uuid4()))
        upgrade.abandon_drain(change)
        refused(MembershipLost, state.ledger.renew, state.member)


def prepare(state, ticket):
    assert permits(state).reconcile(ticket, lambda t: Termination(t, "terminated"))
    with state.metadata.connection_factory() as db:
        assert released(db, ticket.owner)
        db.execute(
            """INSERT INTO metadata.permit_policy(lane,revision,deployment)
          SELECT lane,1,4 FROM unnest(%s::text[]) AS policy(lane)
          ON CONFLICT DO NOTHING""",
            (list(REQUIRED_LANES - {"monitor"}),),
        )


def fault(state, change, stopped):
    with closing(lanes(state, 1)) as access:
        upgrade = Upgrader(access.migration, PACKAGES)
        assert "policy" in str(refused(UpgradeHold, upgrade.apply, change, stopped))
        refused(UpgradeHold, upgrade.apply, change, stopped)
        refused(UpgradeHold, upgrade.abandon_drain, change)
        refused(UpgradeHold, upgrade.apply, change, uuid4(), resume=True)
        refused(
            MembershipLost,
            state.ledger.join,
            MemberIdentity(uuid4(), uuid4(), ("api",)),
        )
        with state.metadata.connection_factory() as db:
            row = db.execute("SELECT epoch,phase FROM metadata.deployment").fetchone()
            assert row == {"epoch": change.before.epoch, "phase": "upgrading"}
            db.execute(
                "INSERT INTO metadata.permit_policy(lane,revision,deployment) VALUES ('monitor',1,4)"
            )
        upgrade.apply(change, stopped, resume=True)
        refused(
            MembershipLost,
            state.ledger.join,
            MemberIdentity(uuid4(), uuid4(), ("api",)),
        )


def reversal(state, change, stopped):
    async def exercise(upgrade):
        default = state.metadata.serving
        config = replace(
            default.config,
            dsn=make_conninfo(default.config.dsn, user="schemii_metadata_single"),
        )
        bound = ServingOwner(config)
        for serving, expected in (
            (default, change.after),
            (bound, None),
            (bound, change.before),
            (bound, replace(change.after, key_version="stale")),
        ):
            try:
                async with serving.admit(PACKAGES, expected=expected):
                    raise AssertionError("Unbound or stale single owner admitted")
            except AlreadyServing:
                assert not serving.live
        next_change = Change(
            uuid4(),
            "single",
            "cluster",
            change.after,
            replace(change.after, epoch=change.after.epoch + 1),
        )
        async with bound.admit(PACKAGES, expected=change.after):
            assert bound.live
            refused(UpgradeHold, upgrade.begin, next_change)
        assert not bound.live
        upgrade.begin(next_change)
        upgrade.apply(next_change, uuid4())
        return next_change.after

    with closing(lanes(state, 1)) as access:
        upgrade = Upgrader(access.migration, PACKAGES)
        upgrade.apply(change, stopped)
        with state.metadata.connection_factory() as db:
            db.execute("GRANT USAGE ON SCHEMA metadata TO schemii_metadata_single")
            db.execute(
                "GRANT SELECT ON metadata.deployment,metadata.schema_migrations TO schemii_metadata_single"
            )
        refused(
            MembershipLost,
            state.ledger.join,
            MemberIdentity(uuid4(), uuid4(), ("api",)),
        )
        return asyncio.run(exercise(upgrade))


def exercise_upgrades(
    report, stage, owners, members, joined, profile, contract, enroll
):
    victim = members[0]
    change = Change(
        uuid4(),
        "cluster",
        "cluster",
        contract,
        replace(contract, epoch=contract.epoch + 1, policy_version="owners-v2"),
    )
    with stage("upgrade-overlap"):
        owners.call([victim], reject_mismatched_history, change)
        ticket = owners.call([victim], compatible, change)[victim]
        peers = owners.lose(victim)
        # lose joined the exact process and verified its exit code.
        killed = uuid4()
        cohort = owners.grow(len(members))
        selected = [next(k for k in cohort if k not in peers)]
        owners.call(selected, enroll, contract, joined[victim])
    with stage("upgrade-blocked-by-owner"):
        owners.call(selected, begin, change)
        owners.call(cohort, drain)
        owners.call(selected, block, change, ticket, killed)
    with stage("upgrade-failed-hold"):
        owners.call(selected, enroll, contract)
        owners.call(selected, prepare, ticket)
        change = replace(change, request=uuid4())
        owners.call(selected, begin, change)
        owners.call(selected, drain)
        owners.call(selected, fault, change, uuid4())
    with stage("upgrade-single-boundary"):
        owners.call(selected, enroll, change.after)
        reverse = Change(
            uuid4(),
            "cluster",
            "single",
            change.after,
            replace(change.after, epoch=change.after.epoch + 1),
        )
        owners.call(selected, begin, reverse)
        owners.call(selected, drain)
        restored = owners.call(selected, reversal, reverse, uuid4())[selected[0]]
        owners.call(cohort, enroll, restored)
        report.update(
            killed=victim,
            survivors=peers,
            upgrades=dict(
                parts=5,
                epochs=[
                    contract.epoch,
                    change.after.epoch,
                    reverse.after.epoch,
                    restored.epoch,
                ],
            ),
        )
