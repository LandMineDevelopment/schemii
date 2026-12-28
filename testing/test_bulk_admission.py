"""Exercise the same receipt and queue decisions in memory and --owners."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
from threading import Barrier
from time import time_ns
from unittest import TestCase

from schemii.common.api.errors import ApiProblem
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
            status="running", batches=[{"status": "committing"}]
        ),
    )
    jobs.recover(serving)
    uncertain = jobs.get(*args)
    assert uncertain["status"] == "reconciliation_required"
    assert uncertain["batches"][0]["status"] == "uncertain"
    denied("bulk_job_active", jobs.delete, *args, uncertain["revision"])
    if factory:
        with factory() as db:
            assert (
                db.execute(
                    "SELECT count(*) AS n FROM schemii.bulk_submissions WHERE workspace_id=%s",
                    (workspace,),
                ).fetchone()["n"]
                == 3
            )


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
            with factory() as db:
                db.execute("UPDATE schemii.bulk_queue SET depth=256")

    asyncio.run(run())
