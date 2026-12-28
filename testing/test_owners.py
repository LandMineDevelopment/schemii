"""Dedicated --test-adapters --owners N. No listening sockets or inherited clients."""

import asyncio
import sys
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from owner_processes import Owners, run_scenario


@contextmanager
def repository(env):
    from schemii.common.admin_config import AdminConfig
    from schemii.common.backends.registry import BackendRegistry
    from schemii.common.connections.service import ConnectionService
    from schemii.common.metadata import create_metadata_repositories

    with (
        closing(
            create_metadata_repositories(env, limit_event_retention_days=1)
        ) as metadata,
        closing(BackendRegistry.from_config(AdminConfig())) as backends,
    ):
        assert metadata.durable
        connections = ConnectionService(
            metadata.connections,
            (),
            backends=backends,
            target_policy=metadata.target_policy,
        )
        yield SimpleNamespace(metadata=metadata, connections=connections, env=env)


def refuse_serving(state, packages):
    from schemii.common.metadata.serving import AlreadyServing

    async def compete():
        try:
            async with state.metadata.serving.admit(packages):
                raise AssertionError("second serving owner admitted")
        except AlreadyServing:
            assert not state.metadata.serving.live

    asyncio.run(compete())


def capacity(state, requested):
    with state.metadata.connection_factory() as db:
        row = db.execute("""
            SELECT current_database() AS db, inet_server_port() AS port,
                   current_setting('max_connections')::int
                     - current_setting('superuser_reserved_connections')::int AS slots
        """).fetchone()
        assert (row["db"], row["port"]) == ("claims", 55432)
        # Bound this disposable run by the actual metadata service, never a product limit.
        if requested > row["slots"]:
            raise ValueError("fixture capacity")


def seed(state, owner="owner_fixture"):
    from schemii.common.connections.models import PostgresConnectionCreate

    _, reader = Path("/run/logins").read_text().splitlines()
    profile = PostgresConnectionCreate(
        name="Owners",
        host="127.0.0.1",
        database="conformance",
        username="reader",
        ssl_mode="disable",
        password=reader,
    )
    return state.connections.create(owner, profile).id


def read_target(state, profile):
    from schemii.common.backends import TargetOperation
    from schemii.common.backends.results import Statement

    access = state.connections.for_product("schemii")
    with (
        access.use_operation(
            "owner_fixture", profile, TargetOperation.CONSOLE_READ
        ) as target,
        target.adapter.session("public") as session,
    ):
        (result,) = session.execute((Statement("SELECT id FROM notes ORDER BY id"),))
        assert result.rows == ((1,), (2,), (3,))


def marker(state, name, age):
    from schemii.common.metadata.limit_events import LimitEvent, LimitEventNotice

    # Exercise the durable recorder's real retention logic without a sleep or clock patch.
    with state.metadata.connection_factory() as db:
        now = db.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    state.metadata.limit_events.record(
        LimitEvent(
            LimitEventNotice("owner_fixture", "workers", 1),
            now - timedelta(days=age),
            "fixture",
            request_id=name,
        )
    )


def interruptible(state):
    # The controller waits for this reply before forcing process loss.
    state.pending = state.metadata.connection_factory()
    result = state.pending.execute(
        "DELETE FROM metadata.limit_events WHERE resource = 'owner_fixture' RETURNING request_id"
    )
    assert result.fetchall() == [{"request_id": "old"}]


def verify_marker(state, expected):
    with state.metadata.connection_factory() as db:
        rows = db.execute(
            "SELECT request_id FROM metadata.limit_events WHERE resource = 'owner_fixture' FOR SHARE"
        ).fetchall()
        assert rows == [{"request_id": expected}]


def enable_rehearsal(state, packages):
    # Fixture only. The real single-app lifetime has joined and closed. No
    # profile change is inferred from empty membership or a missed heartbeat.
    from schemii.common.metadata.membership import ClusterContract, SERVING_LOCK

    with state.metadata.connection_factory() as db:
        assert (
            db.execute("SELECT current_database() AS db").fetchone()["db"] == "claims"
        )
        assert db.execute(
            "SELECT pg_try_advisory_xact_lock(%s) AS stopped", (SERVING_LOCK,)
        ).fetchone()["stopped"]
        before = db.execute("""
            SELECT deployment_id, epoch FROM metadata.deployment
             WHERE profile = 'single' AND phase = 'open' FOR UPDATE
        """).fetchone()
        contract = ClusterContract.for_packages(
            packages,
            deployment_id=before["deployment_id"],
            epoch=before["epoch"] + 1,
            policy_version="owners",
            key_version="disposable",
        )
        assert (
            db.execute(
                """
            UPDATE metadata.deployment
               SET profile = 'cluster', epoch = %s, protocol = %s, schema_digest = %s,
                   policy_version = %s, key_version = %s
            """,
                (
                    contract.epoch,
                    contract.protocol,
                    contract.schema_digest,
                    contract.policy_version,
                    contract.key_version,
                ),
            ).rowcount
            == 1
        )
    return contract


def denied(action, *args, **kwargs):
    from schemii.common.metadata.membership import MembershipLost

    try:
        action(*args, **kwargs)
    except MembershipLost:
        return
    raise AssertionError("stale or incompatible action admitted")


def check_join_gate(state, contract):
    from schemii.common.metadata.membership import MemberIdentity, Membership

    for change in (
        dict(epoch=contract.epoch - 1),
        dict(deployment_id=uuid4()),
        dict(protocol=contract.protocol + 1),
        dict(schema_digest="0" * 64),
        dict(policy_version="older"),
        dict(key_version="different"),
    ):
        other = Membership(
            state.metadata.connection_factory, replace(contract, **change)
        )
        denied(other.join, MemberIdentity(uuid4(), uuid4(), ("api",)))


def enroll(state, contract, previous=None):
    from schemii.common.metadata.membership import MemberIdentity, Membership

    state.ledger = Membership(state.metadata.connection_factory, contract)
    ledger = state.ledger
    identity = MemberIdentity(
        uuid4(), previous.route_id if previous else uuid4(), ("api", "capacity", "custody", "bulk")
    )
    if previous:
        denied(ledger.join, identity)
        with state.metadata.connection_factory() as db:
            assert (
                db.execute(
                    """
                UPDATE metadata.app_members SET expires_at = clock_timestamp()
                 WHERE incarnation = %s AND state = 'ready'
            """,
                    (previous.incarnation,),
                ).rowcount
                == 1
            )
        denied(ledger.renew, previous)
        denied(publish, state, previous)
    member = state.member = ledger.join(identity)
    denied(publish, state, member)
    ledger.activate(member)
    if previous:
        assert member.incarnation != previous.incarnation
        denied(ledger.renew, previous)
        denied(ledger.drain, previous)
        denied(ledger.retire, previous)
        denied(publish, state, previous)
    return member


def publish(state, ref):
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        state.ledger.guard(cursor, ref, role="api")
        cursor.execute(
            "DELETE FROM metadata.limit_events WHERE resource = 'owner_fixture'"
        )


def validate_membership(state, expected):
    state.ledger.renew(state.member)
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        state.ledger.guard(cursor, state.member, role="api")
        denied(state.ledger.guard, cursor, state.member, role="absent")
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        db.autocommit = True
        denied(state.ledger.guard, cursor, state.member)
    offers = []
    after = None
    while page := state.ledger.offers("api", after=after, limit=2):
        offers.extend(page)
        after = page[-1].route_id
        assert len(offers) <= len(expected)
    assert set(offers) == set(expected)


def retire_member(state):
    ledger, member = state.ledger, state.member
    ledger.drain(member)
    ledger.renew(member)
    denied(publish, state, member)
    with state.metadata.connection_factory() as db, db.cursor() as cursor:
        ledger.guard(cursor, member, role="api", existing=True)
    ledger.retire(member)
    denied(ledger.renew, member)


def partition(state, contract):
    from schemii.common.errors import MetadataStorageUnavailableError
    from schemii.common.metadata.database import MetadataConnectionFactory
    from schemii.common.metadata.member_lease import MemberLease
    from schemii.common.metadata.membership import MemberIdentity, Membership

    async def exercise_loss(factory):
        identity = MemberIdentity(uuid4(), uuid4(), ("api",))
        lease = MemberLease(Membership(factory, contract), identity)
        async with lease.admit():
            assert not lease.accepting and lease.live
            await lease.activate()
            assert lease.accepting
            # Disconnect this owner's metadata path without disturbing peers.
            factory.close()
            try:
                await lease.drain()
            except MetadataStorageUnavailableError:
                assert lease.lost.is_set() and not lease.live and not lease.accepting
            else:
                raise AssertionError("no membership loss")
        return lease.ref

    with closing(MetadataConnectionFactory(state.metadata.serving.config)) as factory:
        ref = asyncio.run(exercise_loss(factory))
    # Its durable lease is ambiguous until expiry, even though local admission ended.
    with state.metadata.connection_factory() as db:
        assert (
            db.execute(
                """
            UPDATE metadata.app_members SET expires_at = clock_timestamp()
             WHERE incarnation = %s AND state = 'ready'
        """,
                (ref.incarnation,),
            ).rowcount
            == 1
        )
    denied(publish, state, ref)


def sizes(count):
    return sorted({1, min(count, 3), count})


def exercise(report, stage, deadline):
    from secrets import token_urlsafe

    count = report["requested"]
    with ExitStack() as stack:
        with stage("settings"):
            if not Path("/run/metadata").is_file():
                raise RuntimeError("requires the adapter launcher")
            from working_claims import application, claim_settings

            env, _, _ = stack.enter_context(claim_settings())
            owners = Owners(repository, env, deadline=deadline)
            report["processes"] = owners.pids
            stack.callback(lambda: report.update(workers_reaped=owners.reaped))
            stack.enter_context(owners)
            extra = 2 if report["suite"] == "owner-bulk-recovery" else 0
            with repository(env) as local:
                capacity(local, count + extra)
        # Bulk proofs measure worker admission and target concurrency.
        # Boot interpreters together but admit each cohort separately.
        boot = count + extra if report["suite"].startswith("owner-bulk") else 1
        with stage(f"spawn-{boot}"):
            spawned = owners.grow(boot)
            initial = spawned[:1]
        with stage("single-refusal"):
            from schemii import main

            packages = (
                main.COMMON_METADATA_MIGRATION_PACKAGE,
                main.SCHEMII_METADATA_MIGRATION_PACKAGE,
                main.SCHEMOO_METADATA_MIGRATION_PACKAGE,
                main.SCHEMER_METADATA_MIGRATION_PACKAGE,
            )
            origin = "https://localhost"
            serving = dict(
                env,
                SCHEMII_DEPLOYMENT_MODE="authenticated",
                SCHEMII_AUTH_ENABLED="1",
                SCHEMII_TRUSTED_ORIGINS=origin,
                SCHEMII_SETUP_TOKEN=token_urlsafe(),
                SCHEMII_TARGET_EGRESS_MODE="internal-only",
                SCHEMII_ALLOWED_TARGET_HOSTS="127.0.0.1",
            )
            with application(origin, serving) as (admin, _, _):
                owners.call(initial, refuse_serving, packages)
                response = admin.get("/api/v1/readiness")
                assert response.status_code == 200 and response.json()["ready"]
                assert response.json()["persistence"] == "durable"

        # The real serving lifespan has ended. These owners only open repositories.
        if report["suite"] == "owner-processes":
            with stage("bulk-admission"):
                from test_bulk_admission import durable
                owners.call(initial, durable, packages)
        with stage("shared-profile"):
            profile = owners.call(initial, seed)[initial[0]]
            owners.call(initial, marker, "old", 2)
        with stage("deployment"):
            contract = owners.call(initial, enable_rehearsal, packages)[initial[0]]
            owners.call(initial, refuse_serving, packages)
            owners.call(initial, check_join_gate, contract)
        joined = {}
        for size in sizes(count):
            if size > len(spawned):
                with stage(f"spawn-{size}"):
                    spawned = owners.grow(size)
            members = spawned[:size]
            with stage(f"admit-{size}"):
                newcomers = [k for k in members if k not in joined]
                joined.update(owners.call(newcomers, enroll, contract))
                owners.call((members[0],), validate_membership, tuple(joined.values()))
            report["cohorts"][size] = members
            for run in ("first", "repeat"):
                with stage(f"{run}-{size}"):
                    owners.call(members, read_target, profile)
        if report["suite"] not in ("owner-processes", "owner-files"):
            if report["suite"] == "owner-bulk":
                from owner_bulk import exercise_bulk as exercise_mode
            else:
                from owner_bulk_recovery import exercise_recovery as exercise_mode

            exercise_mode(report, stage, owners, members, joined, profile, contract, enroll)
            with stage("reap"):
                stack.close()
                assert report["workers_reaped"]
            return
        with stage("retained-authority"):
            from owner_grants import exercise_grants
            from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID

            managed = owners.call(initial, seed, SCHEMII_CONNECTION_OWNER_ID)[
                initial[0]
            ]
            report["grant_owners"] = exercise_grants(owners, members, profile, managed)
        if report["suite"] == "owner-files":
            from owner_custody import exercise_custody
            from owner_files import exercise_files
            from owner_permits import provision

            with stage("immutable-placement"):
                owners.call(initial, provision)
                report["immutable"] = exercise_files(owners, members)
            with stage("mutable-custody"):
                report["custody"] = exercise_custody(owners, members)
            with stage("reap"):
                stack.close()
                assert report["workers_reaped"]
            return
        with stage("metadata-capacity"):
            from owner_capacity import exercise_capacity

            report["metadata_lanes"] = exercise_capacity(owners, members)
        with stage("resource-permits"):
            from owner_permits import exercise_permits, recover_permits

            stranded = exercise_permits(owners, members, profile)
        with stage("owner-routing"):
            from owner_routes import exercise_routes, replaced

            pending = exercise_routes(owners, members, joined, stranded)
            report["route_destinations"] = len(members)
        with stage("private-ingress"):
            from owner_ingress import exercise_ingress

            owners.call(initial, exercise_ingress, managed)
        with stage("forced-loss"):
            victim = initial[0]
            owners.call(initial, interruptible)
            peers = owners.lose(victim)
            report.update(killed=victim, survivors=peers)
        if peers:
            with stage("peer-survival"):
                owners.call(peers, verify_marker, "old")
                owners.call(peers, read_target, profile)
        with stage("replacement"):
            members = owners.grow(count)
            report["replacements"] = [key for key in members if key not in peers]
            assert len(report["replacements"]) == 1 and victim not in members
            joined.update(
                owners.call(
                    report["replacements"], enroll, contract, joined.pop(victim)
                )
            )
            owners.call((members[0],), validate_membership, tuple(joined.values()))
            owners.call(members, verify_marker, "old")
        with stage("route-replacement"):
            owners.call(report["replacements"], replaced, *pending)
        with stage("permit-recovery"):
            report["permits"] = recover_permits(owners, members, stranded)
        with stage("expiry"):
            owners.call(report["replacements"], marker, "current", 0)
            owners.call(members, verify_marker, "current")
            owners.call(members, read_target, profile)
        with stage("partition"):
            owners.call((members[0],), partition, contract)
            owners.call((members[-1],), validate_membership, tuple(joined.values()))
        with stage("shrink"):
            if len(members) > 1:
                owners.call(members[1:], retire_member)
                members = owners.retire(members[1:])
            assert len(members) == 1
            owners.call(members, validate_membership, (joined[members[0]],))
            owners.call(members, verify_marker, "current")
            owners.call(members, refuse_serving, packages)
            owners.call(members, retire_member)
            owners.call(members, refuse_serving, packages)
            report["final_members"] = len(members)
        with stage("reap"):
            stack.close()
            assert report["workers_reaped"]


MODES = {
    None: "owner-processes",
    "--files": "owner-files",
    "--bulk": "owner-bulk",
    "--bulk-recovery": "owner-bulk-recovery",
}


def run(count, *, mode=None):
    return run_scenario(count, MODES[mode], exercise)


if __name__ == "__main__":
    mode = sys.argv[2] if len(sys.argv) == 3 else None
    if len(sys.argv) not in (2, 3) or mode not in MODES:
        raise SystemExit(2)
    raise SystemExit(run(int(sys.argv[1]), mode=mode))
