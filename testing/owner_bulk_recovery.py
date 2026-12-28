"""Dedicated --owners N --bulk-recovery. Three roles, real PostgreSQL and process loss."""

from threading import Event
from uuid import UUID

from bulk_cancellation import SLEEP
from owner_bulk import (
    key,
    observe,
    policy,
    renew,
    scalar,
    setup,
    start,
    stop,
    submit,
    wait_until,
)
from owner_permits import refused
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import Ticket
from schemii.schemii.bulk_jobs.claims import Claim
from schemii.schemii.bulk_jobs.models import ResumeCommand


def cancel(state, job):
    current = state.bulk.get(*job)
    assert [b["status"] for b in current["batches"]] == ["committed", "running"]
    assert (
        state.bulk.command(*job, current["revision"], "cancel")["status"]
        == "cancelling"
    )
    wait_until(lambda: state.jobs.get(*job)["status"] == "paused", seconds=2)
    assert state.bulk.get(*job)["completedBatches"] == 1


def late_renewal(state, job):
    saved = state.jobs.get(*job)
    attempt = UUID(saved["attempt"])
    ticket = Ticket(state.permits.ref, attempt, UUID(saved["permitGeneration"]))
    claim = Claim(job, attempt, state.permits, ticket, None)
    assert state.jobs.change(*job, lambda _: None, claim=claim, renew=True) is None
    assert state.jobs.get(*job) == saved
    verify_capacity(state, blocked=False)


def hold_boundary(state, phase):
    # Freeze a real worker only where the target cannot supply its own wait.
    arrived = Event()

    def hold(_claim):
        arrived.set()
        Event().wait(10)
        raise TimeoutError()

    if phase == "claimed":
        state.bulk.workers.run = hold
    else:
        assert phase == "committing"
        original = state.jobs.save

        def save(cursor, job):
            if job["batches"][0]["status"] == "committed":
                # Target COMMIT has returned. This metadata transaction will die.
                hold(None)
            return original(cursor, job)

        state.jobs.save = save
    start(state)
    assert arrived.wait(4)


def verify_capacity(state, *, blocked):
    with state.metadata.connection_factory() as db:
        assert not db.execute("SELECT 1 FROM schemii.bulk_claims").fetchone()
        grants = db.execute(
            "SELECT blocked FROM metadata.permit_grants WHERE lane='bulk'"
        ).fetchall()
        assert [g["blocked"] for g in grants] == ([True] if blocked else [])


def fence(state, job, phase, owner):
    current = state.bulk.get(*job)
    assert current["status"] == "running"
    with state.metadata.connection_factory() as db:
        row = db.execute(
            """UPDATE schemii.bulk_claims SET expires_at=clock_timestamp()
                 WHERE job_id=%s AND phase=%s
             RETURNING job_id,attempt,generation""",
            (job[2], phase),
        ).fetchone()
        assert row
    state.bulk.recovery.sweep()
    stale = Claim(
        job,
        row["attempt"],
        state.permits,
        Ticket(owner, row["attempt"], row["generation"]),
        None,
    )
    refused(
        MembershipLost,
        lambda: state.jobs.change(
            *job, lambda j: j.update(status="completed"), claim=stale
        ),
    )
    verify_capacity(state, blocked=phase != "claimed")
    recovered = state.bulk.get(*job)
    assert recovered["revision"] == current["revision"] + 1
    assert not recovered["completedBatches"]
    if phase == "claimed":
        assert recovered["status"] == "paused" and recovered["canResume"]
        resume = ResumeCommand.model_validate(
            dict(
                submissionKey=key(),
                expectedRevision=recovered["revision"],
                expectedWorkspaceRevision=1,
                expectedSettingsRevision=1,
            )
        )
        for _ in range(2):
            queued = state.bulk.submit(*job[:2], resume, job[2])
            assert (
                queued["status"] == "queued"
                and queued["revision"] == recovered["revision"] + 1
            )
        stale_cancel = refused(
            ApiProblem, state.bulk.command, *job, current["revision"], "cancel"
        )
        assert stale_cancel.code == "bulk_job_changed"
        return
    assert (
        recovered["status"] == "reconciliation_required" and not recovered["canResume"]
    )

    if phase == "committing":
        # Upgrade a terminal, blocked receipt written before the generation
        # was copied onto the job. The matching grant must still be retired.
        with state.metadata.connection_factory() as db:
            assert (
                db.execute(
                    """
                UPDATE schemii.bulk_jobs SET document=document-'permitGeneration'
                 WHERE id=%s AND state='reconciliation_required'
            """,
                    (job[2],),
                ).rowcount
                == 1
            )

    def resolved():
        try:
            receipt = state.bulk.command(*job, recovered["revision"], "reconcile")
        except ApiProblem as error:
            # A killed client does not synchronously abort a still-sleeping target.
            assert error.code == "bulk_outcome_unconfirmed" and phase == "dispatching"
            return False
        committed = phase == "committing"
        assert receipt["status"] == ("completed" if committed else "paused")
        assert receipt["completedBatches"] == int(committed)
        assert receipt["canResume"] is not committed
        return True

    wait_until(resolved)
    verify_capacity(state, blocked=False)


def verify_resumed(state, job):
    wait_until(lambda: state.jobs.get(*job)["status"] == "completed")
    assert state.bulk.get(*job)["completedBatches"] == 1
    verify_capacity(state, blocked=False)


def exercise_recovery(
    report, stage, owners, members, joined, profile, contract, enroll
):
    n = len(members)
    assert n >= 3
    issuer, runner, observer = members[:3]

    def call(member, fn, *args):
        return owners.call((member,), fn, *args)[member]

    with stage("bulk-remote-stop"):
        owners.call(members, setup)
        call(issuer, policy, 1, 1, 1)
        job = call(
            issuer,
            submit,
            40,
            "INSERT INTO notes(id,title) VALUES (40,'kept')",
            "INSERT INTO notes(id,title) VALUES (41,'stop'); " + SLEEP.sql,
        )
        call(runner, start)
        call(issuer, observe, 1)
        call(observer, cancel, job)
        call(runner, late_renewal, job)
        call(runner, stop)
        call(runner, setup)
    for number, phase in enumerate(("claimed", "committing", "dispatching"), 42):
        with stage("bulk-loss-" + phase):
            owners.call(members, renew)
            text = f"INSERT INTO notes(id,title) VALUES ({number},'loss')"
            if phase == "dispatching":
                text += "; SELECT pg_sleep(1.8)"
            job = call(issuer, submit, number, text)
            if phase == "dispatching":
                call(runner, start)
                call(issuer, observe, 1)
            else:
                call(runner, hold_boundary, phase)
            remaining = owners.lose(runner)
            members = remaining[:n]
            previous = joined.pop(runner)
            call(observer, fence, job, phase, previous)
            if phase == "dispatching":
                break
            assert len(members) == n and members[-1] not in joined
            runner = members[-1]
            joined[runner] = call(runner, enroll, contract, previous)
            call(runner, setup)
            if phase == "claimed":
                call(runner, start)
                call(observer, verify_resumed, job)
                call(runner, stop)
                call(runner, setup)
    with stage("bulk-target-rows"):
        assert (
            call(
                issuer,
                scalar,
                "SELECT string_agg(id::text,',' ORDER BY id) FROM notes WHERE id>=40",
            )
            == "40,42,43"
        )
        report["worker_losses"] = 3
        owners.call(members, stop)
