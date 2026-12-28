"""Exercise the same receipt and queue decisions in memory and --owners."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
from contextlib import closing
from pathlib import Path
from threading import Event
from threading import Barrier
from time import time_ns
from unittest import TestCase

from schemii.common.api.errors import ApiProblem
from schemii.schemii.bulk_jobs.service import BulkJobService
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.bulk_jobs.models import JobCreate, ResumeCommand
from schemii.schemii.bulk_jobs.repository import JobRepository
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceMutationBlockedError,
)


def key():
    return f"{time_ns() // 1_000_000}_{token_hex(16)}"


def exercise(workspaces, factory=None, serving=None):
    jobs = JobRepository(factory, workspaces, memory_depth=1)
    owner = "bulk_owner"
    workspace = workspaces.create(owner, WorkspaceCreateRecord()).id
    other = workspaces.create("other", WorkspaceCreateRecord()).id
    request = JobCreate.model_validate(
        dict(
            submissionKey=key(),
            consoleId="con_" + token_hex(16),
            name="Import",
            expectedWorkspaceRevision=1,
            expectedSettingsRevision=1,
            batches=[{"sql": "SELECT 1"}],
        )
    )

    def review(saved):
        if saved:
            return {**saved, "status": "queued", "revision": saved["revision"] + 1}
        return dict(
            id="bjob_" + token_hex(16),
            ownerId=owner,
            workspaceId=workspace,
            status="queued",
            revision=1,
            elapsedMs=0,
            activeSince=None,
            batches=[dict(status="pending", sql="SELECT 1")],
        )

    def submit(body, **kwargs):
        return jobs.submit(owner, workspace, body, "fixture", review, **kwargs)

    def denied(code, function, *args):
        with TestCase().assertRaises(ApiProblem) as problem:
            function(*args)
        assert problem.exception.code == code

    barrier = Barrier(2)

    def race():
        barrier.wait(timeout=1)
        return submit(request)

    with ThreadPoolExecutor(2) as pool:
        first, second = [
            future.result() for future in (pool.submit(race), pool.submit(race))
        ]
    job, created = first
    assert job == second[0] and created != second[1]
    assert submit(request, available=False) == (job, False)
    for change in ({"name": "Other"}, {"batches": [{"sql": "SELECT 2"}]}):
        edited = JobCreate.model_validate({**request.model_dump(), **change})
        denied("bulk_submission_changed", submit, edited)
    denied(
        "bulk_job_already_active",
        submit,
        request.model_copy(update={"submission_key": key()}),
    )
    denied("bulk_queue_full", jobs.submit, "other", other, request, "fixture", review)
    denied(
        "bulk_submission_expired",
        submit,
        request.model_copy(update={"submission_key": "1000000000000_" + token_hex(16)}),
    )
    delayed = key()
    assert jobs.resolve(owner, workspace, delayed) == {"status": "not_accepted"}
    denied(
        "bulk_submission_closed",
        submit,
        request.model_copy(update={"submission_key": delayed}),
    )

    identifier = job["id"]
    if factory:
        with TestCase().assertRaises(WorkspaceMutationBlockedError):
            workspaces.delete(owner, workspace, 1)
        with factory() as db:
            db.execute(
                "UPDATE schemii.bulk_jobs SET placement=NULL, enqueued_at=NULL WHERE id=%s",
                (identifier,),
            )
    jobs.recover(serving)
    assert jobs.get(owner, workspace, identifier)["status"] == "paused"
    resume = ResumeCommand.model_validate(
        dict(
            submissionKey=key(),
            expectedWorkspaceRevision=1,
            expectedSettingsRevision=1,
            expectedRevision=2,
        )
    )

    def submit_resume(body):
        return submit(body, identifier=identifier)

    replay = resume.model_copy(update={"submission_key": request.submission_key})
    denied("bulk_submission_changed", submit_resume, replay)
    resumed, admitted = submit_resume(resume)
    assert admitted and submit_resume(resume) == (resumed, False)
    jobs.change(
        owner, workspace, identifier, lambda saved: saved.update(status="completed")
    )
    jobs.delete(owner, workspace, identifier, 3)
    denied("bulk_submission_deleted", submit, request)
    assert jobs.resolve(owner, workspace, resume.submission_key) == {
        "status": "deleted"
    }

    if factory is None:
        for _ in range(50):
            job, _created = submit(request.model_copy(update={"submission_key": key()}))
            jobs.change(
                owner,
                workspace,
                job["id"],
                lambda saved: saved.update(status="completed"),
            )
        denied(
            "bulk_job_limit",
            submit,
            request.model_copy(update={"submission_key": key()}),
        )
    workspaces.delete(owner, workspace, 1)
    denied("workspace_not_found", submit, request)

    # The old receipt survives the workspace. Its key cannot be reused under
    # a new workspace, even if all 50 history slots have just been released.
    replacement = workspaces.create(owner, WorkspaceCreateRecord()).id
    denied(
        "bulk_submission_changed",
        jobs.submit,
        owner,
        replacement,
        request,
        "fixture",
        review,
    )
    fresh = request.model_copy(update={"submission_key": key()})
    accepted, _ = jobs.submit(
        owner,
        replacement,
        fresh,
        "fixture",
        lambda _: dict(review(None), workspaceId=replacement),
    )
    jobs.change(
        owner,
        replacement,
        accepted["id"],
        lambda value: value.update(status="completed"),
    )

    def interrupted(_):
        return dict(review(None), ownerId="other", workspaceId=other)

    competing, _ = jobs.submit("other", other, request, "fixture", interrupted)
    args = ("other", other, competing["id"])
    jobs.change(
        *args,
        lambda value: value.update(
            status="running", batches=[{"status": "committing", "sql": "private"}]
        ),
    )
    jobs.recover(serving)
    uncertain = jobs.get(*args)
    assert uncertain["status"] == "reconciliation_required"
    assert uncertain["batches"][0]["status"] == "uncertain"
    denied("bulk_job_active", jobs.delete, *args, uncertain["revision"])
    jobs.change(*args, lambda job: job.update(status="archived"), uncertain["revision"])
    jobs.delete(*args, uncertain["revision"])
    workspaces.delete("other", other, 1)
    if factory:
        with factory() as db:
            archived = db.execute(
                "SELECT checkpoint FROM schemii.bulk_archives WHERE job_id=%s",
                (args[-1],),
            ).fetchone()["checkpoint"]
            assert (
                db.execute(
                    "SELECT count(*) AS n FROM schemii.bulk_submissions WHERE workspace_id=%s",
                    (workspace,),
                ).fetchone()["n"]
                == 3
            )

    else:
        archived = jobs.archives[args[-1]]
    assert archived["status"] == "reconciliation_required"
    assert archived["batches"] == [{"status": "uncertain"}]


class LostPublication(JobRepository):
    """Deliver the database COMMIT, then drop the metadata publication."""

    def __init__(self, factory, workspaces):
        super().__init__(factory, workspaces)
        self.done = Event()

    def change(self, *args, **kwargs):
        owner, workspace, identifier, update, *rest = args

        def interrupt(job):
            update(job)
            if (
                job["status"] == "running"
                and job["batches"][0]["status"] == "committed"
            ):
                raise ConnectionError("publication lost")

        result = super().change(
            owner, workspace, identifier, interrupt, *rest, **kwargs
        )
        if result["status"] == "reconciliation_required":
            self.done.set()
        return result


def provider_evidence(state, factory, workspaces):
    """Actual writer on conformance, receipts on claims. No access to raw or DDL sessions."""
    from schemii.common.backends import TargetOperation as Op
    from schemii.common.backends.results import Statement
    from schemii.common.connections.models import PostgresConnectionCreate
    from schemii.common.connections.operations import TargetChangedError

    owner = "bulk_writer"
    profile = state.connections.create(
        owner,
        PostgresConnectionCreate(
            name="Bulk proof",
            host="127.0.0.1",
            database="conformance",
            username="writer",
            ssl_mode="disable",
            password=Path("/run/logins").read_text().splitlines()[0],
        ),
    )
    work = workspaces.create(
        owner,
        WorkspaceCreateRecord(
            connection_id=profile.id, database=profile.database, namespace="public"
        ),
        expected_connection_revision=profile.revision,
    )
    access = state.connections.for_product("schemii")
    with (
        access.use_operation(owner, profile.id, Op.BULK_IMPORT) as use,
        use.adapter.session("public") as session,
    ):
        identity = session.bulk_identity()
        with TestCase().assertRaises(TargetChangedError):
            session.bulk_transaction(identity + "changed")
        tx = session.bulk_transaction(identity)
        tx.rollback()
        aborted = session.bulk_outcome(tx.evidence.transaction_id)
        assert aborted.evidence == tx.evidence and aborted.status == "aborted"

    jobs = LostPublication(factory, workspaces)
    console = ConsoleService(
        repository=InMemoryConsoleRepository(),
        connection_access=access,
        backends=state.connections.backends,
        workspaces=workspaces,
    )
    body = JobCreate.model_validate(
        dict(
            submissionKey=key(),
            consoleId="con_" + token_hex(16),
            name="Commit",
            expectedWorkspaceRevision=work.revision,
            expectedSettingsRevision=1,
            batches=[{"sql": "INSERT INTO notes(id, title) VALUES (21,'once')"}],
        )
    )
    config = dict(registry=state.connections.backends, serving=state.metadata.serving)
    with closing(BulkJobService(jobs, console, access, **config)) as service:
        service.start()
        submitted = service.submit(owner, work.id, body)
        assert jobs.done.wait(timeout=5)
    args = owner, work.id, submitted["id"]
    with closing(
        BulkJobService(JobRepository(factory, workspaces), console, access, **config)
    ) as fresh:
        saved = fresh.get(*args)
        assert saved["status"] == "reconciliation_required" and not saved["canResume"]
        result = fresh.command(*args, saved["revision"], "reconcile")
        assert result["status"] == "completed" and result["completedBatches"] == 1
        assert fresh.submit(owner, work.id, body) == result
        with TestCase().assertRaises(ApiProblem):
            fresh.command(*args, saved["revision"], "reconcile")
    console.close()
    with (
        access.use_operation(owner, profile.id, Op.CONSOLE_READ) as use,
        use.adapter.session("public") as session,
    ):
        assert session.execute((Statement("SELECT title FROM notes WHERE id=21"),))[
            0
        ].rows == (("once",),)
    with (
        access.use_operation(owner, profile.id, Op.BULK_IMPORT) as use,
        use.adapter.session("public") as session,
    ):
        with closing(session.bulk_transaction(identity)) as clean:
            clean.execute((Statement("DELETE FROM notes WHERE id=21"),))
            clean.commit()


class MemoryAdmission(TestCase):
    def test_receipt_and_queue(self):
        exercise(InMemoryWorkspaceRepository())


def durable(state, packages):
    from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository

    factory = state.metadata.connection_factory
    serving = state.metadata.serving

    async def run():
        async with serving.admit(packages):
            with factory() as db:
                assert (
                    db.execute("SELECT current_database() AS db").fetchone()["db"]
                    == "claims"
                )
                db.execute("UPDATE schemii.bulk_queue SET depth=1")
            await asyncio.to_thread(
                exercise, PostgresWorkspaceRepository(factory), factory, serving
            )
            await asyncio.to_thread(
                provider_evidence, state, factory, PostgresWorkspaceRepository(factory)
            )
            with factory() as db:
                db.execute("UPDATE schemii.bulk_queue SET depth=256")

    asyncio.run(run())
