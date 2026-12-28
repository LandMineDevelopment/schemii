"""Observe actual PostgreSQL waits in the shared cancellation case."""

from secrets import token_hex
from time import monotonic, time_ns

from schemii.common.backends.results import Statement

SLEEP = Statement("SELECT pg_sleep(6)")


def wait_for_sleep(db, deadline, future=None):
    """Observe only our role's query and report whether it has acquired a write XID."""
    active = Statement(
        "SELECT backend_xid IS NOT NULL FROM pg_stat_activity "
        "WHERE datname=current_database() AND usename=current_user "
        "AND state='active' AND wait_event='PgSleep' AND query=$1",
        (SLEEP.sql,),
    )
    while monotonic() < deadline:
        if future is not None and future.done():
            raise AssertionError("Read ended before Stop")
        rows = db.execute((active,))[0].rows
        if rows:
            ((writing,),) = rows
            return writing
    raise AssertionError("PostgreSQL never reached the expected wait")


def check_bulk_stop(api, user, session, writer):
    target = dict(connectionId=writer["id"], namespace="public")
    workspace = api(user, "POST", "/schemii/workspaces/postgres", target, 201)["workspace"]
    settings = api(user, "GET", "/schemii/console/settings")
    jobs = f"/schemii/workspaces/{workspace['id']}/console/bulk-jobs"
    console = "con_" + token_hex(16)

    def start(*batches):
        request = dict(submissionKey=f"{time_ns() // 1_000_000}_{token_hex(16)}", name="Stop a running batch", consoleId=console,
                       expectedWorkspaceRevision=workspace["revision"], expectedSettingsRevision=settings["revision"],
                       batches=[dict(sql=sql) for sql in batches])
        job_id = api(user, "POST", jobs, request, 201)["id"]
        receipt = api(user, "POST", jobs + "/resolve-submission", {"submissionKey": request["submissionKey"]})
        assert receipt == {"jobId": job_id, "status": "accepted"}
        assert api(user, "POST", jobs, request, 201)["id"] == job_id
        return jobs + "/" + job_id

    def finished(path, deadline):
        while True:
            job = api(user, "GET", path)
            assert monotonic() < deadline, "Bulk worker did not finish in time"
            if job["status"] not in {"queued", "running", "cancelling"}:
                return job

    path = start("INSERT INTO notes(id,title) VALUES (4,'kept')",
                 f"INSERT INTO notes(id,title) VALUES (5,'rolled back'); {SLEEP.sql}")
    deadline = monotonic() + 2
    with session(profile=writer) as db:
        assert wait_for_sleep(db, deadline)  # The second INSERT ran in this still-open transaction.
    job = api(user, "GET", path)
    assert [b["status"] for b in job["batches"]] == ["committed", "running"]
    cancelling = api(user, "POST", path + "/cancel", dict(expectedRevision=job["revision"]))
    assert cancelling["status"] == "cancelling"
    stopped = finished(path, deadline)
    assert stopped["status"] == "paused" and stopped["completedBatches"] == 1
    assert [b["status"] for b in stopped["batches"]] == ["committed", "failed"]

    assert not {"target", "physicalTarget", "attempt"}.intersection(stopped)
    assert all("proof" not in batch for batch in stopped["batches"])
    for outcome in ("committed", "rolled_back"):
        api(user, "POST", path + "/reconcile", dict(expectedRevision=stopped["revision"], outcome=outcome), 422)

    # A separate read-only role sees only the earlier commit.
    changes = Statement("SELECT id, title FROM notes WHERE id IN (4, 5) ORDER BY id")
    with session() as reader:
        assert reader.execute((changes,))[0].rows == ((4, "kept"),)
        # Reuse the rolled-back primary key immediately. A lingering transaction would block this insert.
        recovery = start("INSERT INTO notes(id,title) VALUES (5,'reused'); DELETE FROM notes WHERE id IN (4, 5)")
        assert finished(recovery, monotonic() + 2)["status"] == "completed"
        assert reader.execute((changes,))[0].rows == ()
