"""Dedicated --test-adapters --owners N. No listening sockets or inherited clients."""

import asyncio
import json
import sys
from contextlib import ExitStack, closing, contextmanager
from datetime import timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

from owner_processes import Owners, WorkerFailure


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
        yield SimpleNamespace(metadata=metadata, connections=connections)


def refuse_serving(state, packages):
    from schemii.common.metadata.serving import AlreadyServing

    async def compete():
        try:
            async with state.metadata.serving.admit(packages):
                raise AssertionError("second serving owner admitted")
        except AlreadyServing:
            assert not state.metadata.serving.live

    asyncio.run(compete())


def seed(state, requested):
    from schemii.common.connections.models import PostgresConnectionCreate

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
    _, reader = Path("/run/logins").read_text().splitlines()
    profile = PostgresConnectionCreate(
        name="Owners",
        host="127.0.0.1",
        database="conformance",
        username="reader",
        ssl_mode="disable",
        password=reader,
    )
    return state.connections.create("owner_fixture", profile).id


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
        with stage("spawn-1"):
            initial = owners.grow(1)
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
        with stage("shared-profile"):
            profile = owners.call(initial, seed, count)[initial[0]]
            owners.call(initial, marker, "old", 2)
        members = initial
        for size in sizes(count):
            if size > 1:
                with stage(f"spawn-{size}"):
                    members = owners.grow(size)
            report["cohorts"][size] = members
            for run in ("first", "repeat"):
                with stage(f"{run}-{size}"):
                    owners.call(members, read_target, profile)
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
            owners.call(members, verify_marker, "old")
        with stage("expiry"):
            owners.call(report["replacements"], marker, "current", 0)
            owners.call(members, verify_marker, "current")
            owners.call(members, read_target, profile)
        with stage("reap"):
            stack.close()
            assert report["workers_reaped"]


def run(count):
    started = monotonic()
    report = dict(
        suite="owner-processes",
        requested=count,
        status="failed",
        stage="setup",
        timings_ms={},
        cohorts={},
        workers_reaped=False,
    )

    @contextmanager
    def stage(name):
        report["stage"] = name
        begin = monotonic()
        print(
            json.dumps(dict(stage=name, elapsed_ms=round((begin - started) * 1000))),
            file=sys.stderr,
            flush=True,
        )
        try:
            yield
            report["last_completed"] = name
        finally:
            report["timings_ms"][name] = round((monotonic() - begin) * 1000, 3)

    try:
        if not __debug__ or count < 1:
            raise RuntimeError("requires assertions and a positive process count")
        exercise(report, stage, started + 22)
        report.update(status="passed", stage="complete")
    except Exception as error:
        report["error"] = type(error).__name__
        if isinstance(error, WorkerFailure):
            report["worker_error"] = str(error)
        print(
            json.dumps(dict(stage=report["stage"], error=report["error"])),
            file=sys.stderr,
            flush=True,
        )
    report["elapsed_ms"] = round((monotonic() - started) * 1000, 3)
    print(json.dumps(report), flush=True)
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(run(int(sys.argv[1])))
