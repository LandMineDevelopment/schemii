"""Dedicated --owners N --bulk. Real owner processes, target transactions and receipts."""

from contextlib import ExitStack
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep, time_ns

from owner_permits import FixtureOwner, refused
from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.results import Statement
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.metadata.capacity import control_factory
from schemii.common.metadata.permits import Limits, PermitLedger
from schemii.schemii.bulk_jobs import claims
from schemii.schemii.bulk_jobs.models import JobCreate
from schemii.schemii.bulk_jobs.repository import JobRepository
from schemii.schemii.bulk_jobs.service import BulkJobService
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository


def setup(state):
    # Accelerate only the fixture's database lease. Leave production clocks alone.
    claims.LEASE_SECONDS = 3
    state.control = control_factory(state.metadata.serving.config, "fixture-bulk")
    factory = state.metadata.connection_factory
    state.permits = PermitLedger(
        FixtureOwner(state), factory, state.control, role="bulk"
    )
    state.access = state.connections.for_product("schemii")
    state.workspaces = PostgresWorkspaceRepository(factory)
    state.jobs = JobRepository(factory, state.workspaces)
    state.console = ConsoleService(
        repository=InMemoryConsoleRepository(),
        connection_access=state.access,
        backends=state.connections.backends,
        workspaces=state.workspaces,
    )
    state.bulk = BulkJobService(
        state.jobs,
        state.console,
        state.access,
        registry=state.connections.backends,
        ledger=state.permits,
        workers=1,
    )


def policy(state, revision, total, target):
    state.permits.configure(
        "bulk",
        Limits(deployment=total, actor=1, resource=target),
        expected_revision=revision,
    )


def start(state):
    state.ledger.renew(state.member)
    state.bulk.start()


def renew(state):
    state.ledger.renew(state.member)


def stop(state):
    state.bulk.close()
    state.console.close()
    state.control.close()
    assert state.control.admission_snapshot().rejected == 0


def key():
    return f"{time_ns() // 1_000_000}_{token_hex(16)}"


def submit(state, index, *statements):
    actor = f"bulk_{index}"
    profile = state.connections.create(
        actor,
        PostgresConnectionCreate(
            name="Warehouse",
            host="127.0.0.1",
            database="conformance",
            username="writer",
            ssl_mode="disable",
            password=Path("/run/logins").read_text().splitlines()[0],
        ),
    )
    state.observer = (actor, profile.id)
    work = state.workspaces.create(
        actor,
        WorkspaceCreateRecord(
            connection_id=profile.id, database=profile.database, namespace="public"
        ),
        expected_connection_revision=profile.revision,
    )
    request = JobCreate.model_validate(
        dict(
            submissionKey=key(),
            consoleId="con_" + token_hex(16),
            name="Proof",
            expectedWorkspaceRevision=work.revision,
            expectedSettingsRevision=1,
            batches=[dict(sql=text) for text in statements],
        )
    )
    job = state.bulk.submit(actor, work.id, request)
    failure = refused(
        ApiProblem,
        state.bulk.submit,
        actor,
        work.id,
        request.model_copy(update={"submission_key": key()}),
    )
    assert failure.code == "bulk_job_already_active"
    return actor, work.id, job["id"]


def hold(state, identifier):
    # Keep every writer in a real query until concurrency and renewal have
    # both been observed. The wait ends by explicit rollback, never a timer.
    actor, profile = state.observer
    state.barrier = ExitStack()
    use = state.barrier.enter_context(
        state.access.use_operation(actor, profile, Op.BULK_IMPORT)
    )
    session = state.barrier.enter_context(use.adapter.session("public"))
    tx = session.bulk_transaction(session.bulk_identity())
    state.barrier.callback(tx.rollback)
    tx.execute((Statement("SELECT pg_advisory_xact_lock(101)"),))
    state.held = state.metadata.connection_factory()
    assert state.held.execute(
        "SELECT id FROM schemii.bulk_jobs WHERE id=%s FOR UPDATE", (identifier,)
    ).fetchone()


def unlock(state):
    state.held.rollback()
    state.held.close()


def scalar(state, sql):
    actor, profile = state.observer
    with (
        state.access.use_operation(actor, profile, Op.CONSOLE_READ) as use,
        use.adapter.session("public") as db,
    ):
        return db.execute((Statement(sql),))[0].rows[0][0]


def wait_until(check, seconds=6):
    deadline = monotonic() + seconds
    while not check():
        assert monotonic() < deadline, "bulk observation expired"
        sleep(0.04)


def release(state):
    state.barrier.close()


def observe(state, width, event="PgSleep"):
    wait_until(
        lambda: (
            scalar(
                state,
                f"SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND usename=current_user AND state='active' AND wait_event='{event}' AND backend_xid IS NOT NULL",
            )
            == width
        )
    )
    with state.metadata.connection_factory() as db:
        rows = db.execute("""SELECT c.attempt, c.expires_at,j.document->>'revision' AS revision,g.incarnation
                     FROM schemii.bulk_claims c JOIN schemii.bulk_jobs j ON j.id=c.job_id
                     JOIN metadata.permit_grants g ON g.operation=c.attempt AND g.generation=c.generation
                     WHERE c.phase='dispatching' AND g.lane='bulk'""").fetchall()
    assert len(rows) == width == len({r["incarnation"] for r in rows})
    return rows


def heartbeat(state, row):
    def renewed():
        with state.metadata.connection_factory() as db:
            latest = db.execute(
                """SELECT c.expires_at,j.document->>'revision' AS revision
              FROM schemii.bulk_claims c JOIN schemii.bulk_jobs j ON j.id=c.job_id
              WHERE c.attempt=%s AND c.phase='dispatching'""",
                (row["attempt"],),
            ).fetchone()
            assert latest and latest["revision"] == row["revision"]
            return latest["expires_at"] > row["expires_at"]

    wait_until(renewed)


def complete(state, jobs, maximum, shrinking=False):
    def done():
        with state.metadata.connection_factory() as db:
            active = db.execute(
                "SELECT count(*) AS n FROM schemii.bulk_claims"
            ).fetchone()["n"]
            assert active <= maximum
            rows = db.execute(
                "SELECT id,state FROM schemii.bulk_jobs WHERE id=ANY(%s)",
                ([j[2] for j in jobs],),
            ).fetchall()
            statuses = {r["id"]: r["state"] for r in rows}
            if shrinking and statuses[jobs[0][2]] != "queued":
                assert all(statuses[j[2]] == "completed" for j in jobs[1 : maximum + 1])
            return all(statuses[j[2]] == "completed" for j in jobs)

    wait_until(done, seconds=9)
    attempts = {state.jobs.get(*job)["attempt"] for job in jobs}
    assert len(attempts) == len(jobs)
    with state.metadata.connection_factory() as db:
        assert not db.execute(
            "SELECT 1 FROM metadata.permit_grants WHERE lane='bulk'"
        ).fetchone()
    return len(attempts)


def exercise_bulk(report, stage, owners, members, joined, profile, contract, enroll):
    issuer = members[0]

    def call(fn, *args):
        return owners.call((issuer,), fn, *args)[issuer]

    n = len(members)
    with stage("bulk-queue"):
        owners.call(members, setup)
        call(policy, 1, n, n)
        held = call(
            submit,
            10,
            "INSERT INTO notes(id,title) VALUES (10,'held')",
        )
        jobs = [
            call(
                submit,
                11 + i,
                f"INSERT INTO notes(id,title) VALUES ({11 + i},'once'); SELECT pg_advisory_xact_lock_shared(101)",
            )
            for i in range(n)
        ]
        call(hold, held[-1])
    with stage("bulk-scale"):
        call(start)
        first = call(observe, 1, "advisory")[0]
        if n > 1:
            owners.call(members[1:], start)
        running = call(observe, n, "advisory")
        assert first["attempt"] in {r["attempt"] for r in running}
        call(policy, 2, n, 1)
        call(unlock)
        # A single scanner must revisit the unlocked head before a new arrival.
        # Multiple scanners can legitimately race on different unlocked rows.
        if n == 1:
            jobs.append(
                call(
                    submit,
                    12,
                    "INSERT INTO notes(id,title) SELECT 12,'late' WHERE EXISTS (SELECT 1 FROM notes WHERE id=10)",
                )
            )
        call(heartbeat, first)
        call(release)
        report["simultaneous"] = n
    with stage("bulk-shrink"):
        assert call(complete, [held, *jobs], n, True) == len(jobs) + 1
        if n == 1:
            assert call(scalar, "SELECT count(*) FROM notes WHERE id=12") == 1
            report["skipped_head_revisited"] = True
    with stage("bulk-deployment-limit"):
        owners.call(members, renew)
        call(policy, 3, 0, n)
        more = [
            call(
                submit,
                12 + n + i,
                f"INSERT INTO notes(id,title) VALUES ({12 + n + i},'cap'); SELECT pg_sleep(.5)",
            )
            for i in range(2)
        ]
        call(policy, 4, 1, n)
        assert call(complete, more, 1) == 2
        assert call(scalar, "SELECT count(*) FROM notes WHERE id>=10") == len(jobs) + 3
    with stage("bulk-drain"):
        owners.call(members, stop)
