"""Exercise one full bulk submission with a controllable provider at irreversible boundaries."""

from contextlib import contextmanager, nullcontext
from secrets import token_hex
from threading import Event
from concurrent.futures import ThreadPoolExecutor
from time import time_ns
from types import SimpleNamespace
from unittest import TestCase

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.backends.adapter import BulkEvidence, BulkOutcome
from schemii.common.backends.errors import TransactionStatusError
from schemii.common.backends.registry import console_dialect
from schemii.common.connections.operations import TargetBinding
from schemii.schemii.bulk_jobs.models import JobCreate, ResumeCommand
from schemii.schemii.bulk_jobs.repository import JobRepository
from schemii.schemii.bulk_jobs.service import BulkJobService
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository


class Provider:
    """No RAW or migration permissions. Lose an acknowledgement after commit or rollback."""

    dialect = console_dialect("postgresql")
    evidence = BulkEvidence("database", "333")
    commit_dispatched = False
    sends = 0

    def __init__(self, rollback=False):
        self.rollback_failure = rollback
        self.outcome = BulkOutcome(
            self.evidence, "aborted" if rollback else "committed"
        )
        self.profile = SimpleNamespace(
            id="pg_" + token_hex(16), revision=1, database="test", owner_id="actor"
        )

    def get(self, owner, connection_id):
        return self.profile

    def check_operation(self, owner, connection_id, operation, **options):
        assert operation is TargetOperation.BULK_IMPORT
        identity = TargetIdentity(
            TargetResource("postgresql", ("test",)), owner, connection_id, 1, "batch"
        )
        return TargetBinding(owner, "schemii", identity)

    def plan_operation(self, *args, **options):
        self.check_operation(*args)
        return SimpleNamespace(
            role_id=None,
            grant_revision=1,
            requirement=SimpleNamespace(profile_version=1),
        )

    @contextmanager
    def use_operation(self, *args, expected, **kwargs):
        assert expected == self.check_operation(*args)
        yield SimpleNamespace(adapter=self)

    def session(self, namespace):
        return nullcontext(self)

    def bulk_identity(self):
        return self.evidence.identity

    def bulk_transaction(self, expected_identity):
        return self

    def bulk_outcome(self, transaction_id):
        if self.outcome is None:
            raise TransactionStatusError()
        return self.outcome

    def execute(self, statements):
        self.sends += 1
        if self.rollback_failure:
            raise RuntimeError()

    def commit(self):
        self.commit_dispatched = True
        raise ConnectionError()

    def rollback(self):
        raise ConnectionError()

    def close(self):
        pass


class Evidence(TestCase):
    def test_scan_once_and_stale_attempt_cannot_publish(self):
        from dataclasses import replace
        from uuid import uuid4
        from schemii.schemii.bulk_jobs.claims import Scan

        workspaces = InMemoryWorkspaceRepository()
        workspace = workspaces.create("actor", WorkspaceCreateRecord()).id
        jobs = JobRepository(None, workspaces)
        jobs.memory["job"] = dict(
            id="job",
            ownerId="actor",
            workspaceId=workspace,
            status="queued",
            revision=1,
            batches=[dict(status="pending")],
        )

        def scan(_):
            return Scan().next(jobs, None, None, None, None)

        with ThreadPoolExecutor(3) as workers:
            (winner,) = [c for c in workers.map(scan, range(3)) if c]
        stale = replace(winner, attempt=uuid4())
        with self.assertRaises(ApiProblem):
            jobs.change(
                *winner.key, lambda value: value.update(status="completed"), claim=stale
            )
        before = jobs.get(*winner.key)
        after = jobs.change(*winner.key, lambda value: None, claim=winner, renew=True)
        assert (
            before == after and after["revision"] == 2 and after["status"] == "running"
        )

    def attempt(self, provider, fail_dispatch=False):
        workspaces = InMemoryWorkspaceRepository()
        work = workspaces.create(
            "actor",
            WorkspaceCreateRecord(
                connection_id=provider.profile.id,
                database="test",
                namespace="public",
            ),
        )
        console = ConsoleService(
            repository=InMemoryConsoleRepository(),
            connection_access=provider,
            backends=SimpleNamespace(
                register_retained_connection_reclaimer=lambda fn: None
            ),
            workspaces=workspaces,
        )
        stopped = Event()

        class Receipts(JobRepository):
            def change(self, *args, **kwargs):
                value = super().change(*args, **kwargs)
                if value["status"] in ("failed", "reconciliation_required"):
                    stopped.set()
                if fail_dispatch and value["batches"][0]["status"] == "running":
                    raise ConnectionError()
                return value

        self.jobs = Receipts(None, workspaces)
        self.service = BulkJobService(self.jobs, console, provider)
        self.addCleanup(self.service.close)
        body = JobCreate.model_validate(
            dict(
                submissionKey=f"{time_ns() // 1_000_000}_{token_hex(16)}",
                consoleId="con_" + token_hex(16),
                name="Proof",
                expectedWorkspaceRevision=1,
                expectedSettingsRevision=1,
                batches=[{"sql": "INSERT INTO notes(id) VALUES (41)"}],
            )
        )
        submitted = self.service.submit("actor", work.id, body)
        self.args = ("actor", work.id, submitted["id"])
        assert stopped.wait(1)
        self.service.workers.close()
        self.job = self.service.get(*self.args)
        assert self.job["status"] == "reconciliation_required"
        assert (
            "proof" not in self.job["batches"][0] and "physicalTarget" not in self.job
        )

    def resolve(self):
        return self.service.command(*self.args, self.job["revision"], "reconcile")

    def test_replacement_at_dispatch_never_runs_user_sql(self):
        class Replaced(Provider):
            def bulk_transaction(self, expected_identity):
                self.evidence = BulkEvidence("replacement", "333")
                return self

        source = Replaced(rollback=True)
        self.attempt(source)
        assert source.sends == 0
        with self.assertRaises(ApiProblem):
            self.resolve()

    def test_lost_dispatch_ack_cannot_send_sql(self):
        source = Provider(rollback=True)
        self.attempt(source, fail_dispatch=True)
        assert source.sends == 0 and self.resolve()["status"] == "paused"

    def test_failed_rollback_needs_positive_abort_evidence(self):
        source = Provider(rollback=True)
        self.attempt(source)
        source.outcome = BulkOutcome(source.evidence, "committed")
        with self.assertRaises(ApiProblem):
            self.resolve()
        source.outcome = BulkOutcome(source.evidence, "aborted")
        assert self.resolve()["canResume"] and source.sends == 1

    def test_contradiction_never_releases_the_pending_batch(self):
        source = Provider()
        self.attempt(source)
        saved = source.outcome
        source.outcome = None
        with self.assertRaises(ApiProblem) as failure:
            self.resolve()
        assert failure.exception.code == "bulk_outcome_unconfirmed"
        assert "No batch was sent" not in str(failure.exception)
        assert self.service.get(*self.args) == self.job
        for identity, xid, status in (
            ("other", "333", "committed"),
            ("database", "334", "aborted"),
            ("database", "333", "in progress"),
        ):
            source.outcome = BulkOutcome(BulkEvidence(identity, xid), status)
            with self.assertRaises(ApiProblem):
                self.resolve()
        source.outcome = saved
        job = self.jobs.memory[self.args[-1]]
        proof = job["batches"][0]["proof"]
        for name in ("intent", "provider", "dispatch"):
            part = proof.pop(name)
            with self.assertRaises(ApiProblem):
                self.resolve()
            proof[name] = part
        assert self.resolve()["status"] == "completed"
        assert source.sends == 1

    def test_archive_is_neither_a_commit_nor_a_retry(self):
        source = Provider()
        self.attempt(source)
        archived = self.service.command(*self.args, self.job["revision"], "archive")
        assert not archived["canResume"] and archived["completedBatches"] == 0
        resume = ResumeCommand.model_validate(
            dict(
                submissionKey=f"{time_ns() // 1_000_000}_{token_hex(16)}",
                expectedRevision=archived["revision"],
                expectedWorkspaceRevision=1,
                expectedSettingsRevision=1,
            )
        )
        with self.assertRaises(ApiProblem):
            self.service.submit(*self.args[:2], resume, self.args[-1])
        self.service.delete(*self.args, archived["revision"])
        assert self.jobs.archives[self.args[-1]]["status"] == "reconciliation_required"
        assert source.sends == 1

    def test_stop_reaches_only_the_matching_live_attempt(self):
        service = BulkJobService(
            JobRepository(None, InMemoryWorkspaceRepository()), None, None
        )
        self.addCleanup(service.close)
        old = ("actor", "job", "attempt-one")
        current = ("actor", "job", "attempt-two")
        with service.cancellation.scope(*current):
            from schemii.common.query_executions.cancellation import cancellable_query

            sent = Event()
            with cancellable_query(sent.set):
                signal = Event()
                service.active[current] = (signal, None)
                service.interrupt(old)
                assert not sent.is_set() and not signal.is_set()
                service.interrupt(current)
                assert sent.is_set() and signal.is_set()
            service.active.pop(current)

    def test_restart_preserves_committed_prefix_without_retrying_any_suffix(self):
        jobs = JobRepository(None, InMemoryWorkspaceRepository())
        for last, expected in (
            ("pending", "paused"),
            ("running", "reconciliation_required"),
            ("committing", "reconciliation_required"),
            ("committed", "completed"),
        ):
            with self.subTest(last=last):
                jobs.memory["job"] = dict(
                    id="job",
                    ownerId="actor",
                    workspaceId="ws",
                    revision=5,
                    status="cancelling",
                    activeSince=None,
                    batches=[dict(status="committed"), dict(status=last)],
                )
                jobs.recover(None)
                jobs.recover(None)
                row = jobs.get("actor", "ws", "job")
                assert row["revision"] == 6 and row["status"] == expected
                suffix = "uncertain" if expected == "reconciliation_required" else last
                assert [b["status"] for b in row["batches"]] == ["committed", suffix]
