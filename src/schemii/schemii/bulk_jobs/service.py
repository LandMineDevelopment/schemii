"""One explicit transaction per batch, with a durable pre-commit uncertainty fence."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import secrets
import threading
import logging
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.adapter import BulkSession
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.errors import GatewayError
from schemii.common.backends.registry import console_dialect
from schemii.common.backends.results import Statement
from schemii.common.query_executions.cancellation import QueryCancellationRegistry, check_query_authority
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemii.console.service import check_target, console_access_errors

from . import claims, evidence
from .workers import Workers
from .recovery import Recovery


def _reviewed_target(target, binding):
    """Keep the durable comparison JSON-safe without persisting endpoint or role details."""
    # The envelope deliberately differs from the legacy flat target even if
    # the digest is lost. A damaged new job must never qualify for an upgrade.
    return {"version": 2, "profile": asdict(target), "binding": claims.binding_key(binding)}


@contextmanager
def _proof_session(connections, owner, target, binding):
    """Never open the target under an admission or checkpoint lock."""
    with (
        console_access_errors(),
        connections.use_operation(
            owner, target.connection_id, TargetOperation.BULK_IMPORT, expected=binding,
        ) as use,
        use.adapter.session(target.namespace) as session,
    ):
        if not isinstance(session, BulkSession):
            raise BackendUnavailableError()
        yield session


def now():
    return datetime.now(timezone.utc).isoformat()


def touch(value):
    value["revision"] += 1
    value["updatedAt"] = now()


def stop_clock(value):
    if value["activeSince"]:
        value["elapsedMs"] += max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(value["activeSince"])).total_seconds() * 1000))
        value["activeSince"] = None


def _claim(value, attempt):
    if value.get("attempt") != attempt or value["status"] not in {"running", "cancelling"}:
        raise ApiProblem(409, "bulk_claim_lost", "Bulk job ownership changed.")


class BulkJobService:
    def __init__(self, repository, console, connections, *, registry=None, serving=None, ledger=None, workers=2):
        self.repository = repository
        self.console = console
        self.connections = connections
        self.cancellation = QueryCancellationRegistry()
        self.lock = threading.RLock()
        self.active = {}
        if repository.factory and (registry is None or (serving is None) == (ledger is None)):
            raise ValueError("Choose exactly one bulk ownership profile")
        if ledger and ledger.role != "bulk":
            raise ValueError("A bulk permit ledger is required")
        self.ledger = ledger
        self.closed = False
        self.workers = Workers(workers, self.run, lambda page: page.next(
            repository, registry, ledger, serving, connections,
        ))

        self.recovery = Recovery(self, serving)

    def start(self):
        with self.lock:
            self.recovery.start()
            self.workers.start()

    def submit(self, owner, workspace, body, identifier=None):
        """A duplicate returns its job even if no local worker is available."""
        settings = self.console._validate_settings_revision(owner, body.expected_settings_revision)
        target, binding = self._target(owner, workspace, body.expected_workspace_revision)
        duplicate = self.repository.duplicate(owner, workspace, body, identifier)
        if duplicate is not None:
            return self.public(duplicate)
        placement = binding.identity.resource.backend
        with console_access_errors():
            grant = claims.review(claims.plan(
                self.connections, owner, target.connection_id, expected=binding,
            ))
        if identifier is None:
            dialect = console_dialect(placement)
            for batch in body.batches:
                self.validate_batch(dialect, batch.sql, settings.statement_limit)

        try:
            with _proof_session(self.connections, owner, target, binding) as session:
                physical = session.bulk_identity()
                if not isinstance(physical, str) or not physical.strip():
                    raise evidence.unresolved()
        except GatewayError:
            raise ApiProblem(409, "bulk_evidence_unavailable",
                             "Transaction evidence is unavailable for this database. No batch was sent.") from None
        reviewed = _reviewed_target(target, binding)

        def review(saved):
            if saved is None:
                timestamp = now()
                return dict(
                    id="bjob_" + secrets.token_hex(16), ownerId=owner, workspaceId=workspace,
                    consoleId=body.console_id, workspaceRevision=body.expected_workspace_revision,
                    settingsRevision=body.expected_settings_revision, target=reviewed, physicalTarget=physical, review=grant,
                    name=body.name, revision=1, status="queued", createdAt=timestamp,
                    updatedAt=timestamp, elapsedMs=0, activeSince=None, errorMessage=None,
                    batches=[dict(sql=b.sql, status="pending", errorMessage=None, executionId=None)
                             for b in body.batches],
                )
            if saved["status"] not in {"paused", "failed"} or any(
                batch["status"] not in {"failed", "committed", "pending"} for batch in saved["batches"]
            ):
                raise ApiProblem(409, "bulk_job_not_resumable", "Resolve any uncertain batch before resuming.")
            if saved.get("target") != reviewed or saved.get("physicalTarget") != physical:
                raise ApiProblem(409, "bulk_target_changed",
                                 "The saved database target changed or cannot be verified. Review a new job.")
            saved["review"] = grant
            saved["workspaceRevision"] = body.expected_workspace_revision
            saved["settingsRevision"] = body.expected_settings_revision
            for batch in saved["batches"]:
                if batch["status"] == "failed":
                    batch["status"] = "pending"
            saved["status"] = "queued"
            saved["errorMessage"] = None
            touch(saved)
            return saved

        if self.closed:
            raise ApiProblem(503, "bulk_draining", "Bulk admission has stopped.")
        value, accepted = self.repository.submit(
            owner, workspace, body, placement, review, identifier=identifier,
            available=bool(self.workers.slots or self.ledger),
        )
        if accepted:
            if not self.repository.factory:
                self.start()
            self.workers.wake.set()
        return self.public(value)

    def resolve_submission(self, owner, workspace, key):
        self._authorize(owner, workspace)
        return self.repository.resolve(owner, workspace, key)

    def stop_admission(self):
        self.closed = True
        self.workers.drain()

    def interrupt(self, key):
        with self.lock:
            stopped = self.active.get(key)
            if not stopped or stopped.is_set():
                return
            stopped.set()
        self.cancellation.cancel(*key)

    def interrupt_all(self):
        with self.lock:
            attempts = tuple(self.active)
        for key in attempts:
            self.interrupt(key)

    def close(self):
        self.stop_admission()
        self.interrupt_all()
        self.workers.close()
        self.recovery.close()

    def _authorize(self, owner, workspace):
        self.console._require_workspace(owner, workspace)

    def _target(self, owner, workspace, revision):
        target = self.console._workspace_target(owner, workspace, revision)[1]
        binding = check_target(self.connections, owner, target, TargetOperation.BULK_IMPORT)
        return target, binding

    def _batch_target(self, owner, workspace, job):
        """Re-resolve live product access and compare the exact reviewed target."""
        try:
            target, binding = self._target(owner, workspace, job["workspaceRevision"])
        except ConsoleServiceError as error:
            if error.code not in {"console_connection_missing", "console_connection_revoked"}:
                raise
            raise ApiProblem(403, "bulk_connection_revoked",
                             "The saved database connection was removed or access was revoked.") from error
        with console_access_errors():
            planned = claims.plan(self.connections, owner, target.connection_id, expected=binding)
        if claims.review(planned) != job["review"]:
            raise ApiProblem(409, "bulk_grant_changed", "Review the current permissions before resuming.")
        if _reviewed_target(target, binding) != job["target"]:
            raise ApiProblem(409, "bulk_target_changed", "The saved database target changed.")
        check_query_authority()
        return target, binding, planned

    @staticmethod
    def validate_batch(dialect, sql, limit):
        try:
            return dialect.validate_bulk(sql, statement_limit=limit)
        except ConsoleStatementValidationError as error:
            raise ApiProblem(422, error.code, str(error)) from error

    def public(self, value):
        result = {key: value[key] for key in (
            "id", "workspaceId", "consoleId", "name", "status", "revision", "createdAt", "updatedAt",
            "elapsedMs", "errorMessage",
        )}
        result["canResume"] = value["status"] in {"paused", "failed"} and bool(value.get("physicalTarget"))
        result["batches"] = [
            {key: batch[key] for key in (
                "sql", "status", "errorMessage", "executionId", "committedAt", "reconciledAt", "reconciledOutcome",
            ) if key in batch} for batch in value["batches"]
        ]
        if value["activeSince"]:
            result["elapsedMs"] += max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(value["activeSince"])).total_seconds() * 1000))
        result["completedBatches"] = sum(b["status"] == "committed" for b in value["batches"])
        result["totalBatches"] = len(value["batches"])
        result["currentBatchIndex"] = next((i for i,b in enumerate(value["batches"]) if b["status"] != "committed"), None)
        return result

    def get(self, owner, workspace, identifier):
        self._authorize(owner, workspace)
        return self.public(self.repository.get(owner, workspace, identifier))

    def list(self, owner, workspace):
        self._authorize(owner, workspace)
        jobs = []
        for value in self.repository.list(owner, workspace):
            summary = self.public(value)
            summary["batches"] = [{k: v for k, v in batch.items() if k != "sql"} for batch in summary["batches"]]
            jobs.append(summary)
        return {"jobs": jobs}

    def _outcome(self, owner, workspace, identifier, revision):
        job = self.repository.get(owner, workspace, identifier)
        if job["revision"] != revision:
            raise ApiProblem(409, "bulk_job_changed", "Refresh the job before checking its outcome.")
        _, proof = evidence.pending(job)
        current = self.console._workspace(owner, workspace)
        target, binding = self._target(owner, workspace, current.revision)
        if _reviewed_target(target, binding) != job["target"]:
            raise evidence.unresolved()
        try:
            with _proof_session(self.connections, owner, target, binding) as session:
                return session.bulk_outcome(proof.transaction_id)
        except GatewayError:
            raise evidence.unresolved() from None

    def command(self, owner, workspace, identifier, revision, action):
        self._authorize(owner, workspace)
        outcome = self._outcome(owner, workspace, identifier, revision) if action == "reconcile" else None
        def update(value):
            status = value["status"]
            if action == "cancel":
                if status not in {"queued", "running", "cancelling"}:
                    raise ApiProblem(409, "bulk_job_not_running", "This job is not running.")
                value["status"] = "paused" if status == "queued" else "cancelling"
            else:
                with self.lock:
                    if (owner, identifier, value.get("attempt")) in self.active:
                        raise ApiProblem(409, "bulk_job_active", "Wait for the active worker to stop before continuing.")
                if action == "reconcile":
                    if outcome is None:
                        raise evidence.unresolved()
                    evidence.reconcile(value, outcome, now())
                elif action == "archive" and status == "reconciliation_required":
                    value["status"] = "archived"
                    value["errorMessage"] = "Outcome unresolved. This archived job cannot be resumed."
                else:
                    raise ApiProblem(409, "bulk_job_changed", "Refresh the job before continuing.")
            touch(value)
        value = self.repository.change(owner, workspace, identifier, update, revision, recovery=self.recovery)
        if action == "cancel" and value["status"] == "cancelling":
            self.interrupt((owner, identifier, value["attempt"]))
        return self.public(value)

    def delete(self, owner, workspace, identifier, revision):
        self._authorize(owner, workspace)
        with self.lock:
            if any(key[:2] == (owner, identifier) for key in self.active):
                raise ApiProblem(409, "bulk_job_active", "Wait for the worker to stop before deleting this job.")
        self.repository.delete(owner, workspace, identifier, revision)

    def run(self, claim):
        owner, workspace, identifier = claim.key
        attempt = claim.attempt.hex
        key = (owner, identifier, attempt)
        with self.lock:
            stopped = self.active[key] = threading.Event()
            if self.closed:
                stopped.set()
        heartbeat_stop = threading.Event()
        def heartbeat():
            while not heartbeat_stop.wait(claims.LEASE_SECONDS / 3):
                try:
                    def tick(value):
                        _claim(value, attempt)
                        if value["activeSince"]:
                            stop_clock(value)
                            value["activeSince"] = now()
                            value["updatedAt"] = now()
                    if self.repository.change(owner, workspace, identifier, tick, claim=claim, renew=True) is None:
                        self.interrupt(key)
                        return
                except Exception:
                    logging.getLogger(__name__).exception("Bulk job heartbeat failed")
                    self.interrupt(key)
                    return
        heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
        heartbeat_thread.start()
        try:
            with self.cancellation.scope(*key, lambda: not stopped.is_set()):
                self._run_batches(claim, stopped)
        except Exception:
            # Scope cancellation can race worker startup, before a transaction exists.
            def interrupted(value):
                _claim(value, attempt)
                batch = next((b for b in value["batches"] if b["status"] in {"running", "committing"}), None)
                value["status"] = "reconciliation_required" if batch else "paused"
                if batch:
                    batch["status"] = "uncertain"
                stop_clock(value)
                touch(value)
            self.repository.change(owner, workspace, identifier, interrupted, claim=claim)
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=2)
            with self.lock:
                self.active.pop(key, None)

    def _run_batches(self, claim, stopped):
        owner, workspace, identifier = claim.key
        attempt = claim.attempt.hex
        while True:
            uncertain = False
            index = None
            try:
                value = self.repository.get(owner, workspace, identifier)
                _claim(value, attempt)
                index = next((i for i,b in enumerate(value["batches"]) if b["status"] != "committed"), None)
                if index is not None and value["batches"][index]["status"] != "pending":
                    uncertain = True
                    raise RuntimeError("Batch requires reconciliation")
                if index is None or self.closed or stopped.is_set() or value["status"] == "cancelling":
                    def finish(value):
                        _claim(value, attempt)
                        value["status"] = "completed" if index is None else "paused"
                        stop_clock(value)
                        touch(value)
                    self.repository.change(owner, workspace, identifier, finish, claim=claim)
                    return
                target, binding, planned = self._batch_target(owner, workspace, value)
                settings = self.console._validate_settings_revision(owner, value["settingsRevision"])
                def check():
                    self.console._validate_settings_revision(owner, value["settingsRevision"])
                    self._batch_target(owner, workspace, value)
                    if self.closed or stopped.is_set():
                        raise RuntimeError("Batch cancelled before commit")

                def checkpoint(transaction, *, committing):
                    nonlocal value
                    def update(job):
                        _claim(job, attempt)
                        evidence.checkpoint(job, index, transaction.evidence, committing=committing)
                        touch(job)
                    value = self.repository.change(owner, workspace, identifier, update, value["revision"], claim=claim)

                with (
                    console_access_errors(),
                    self.connections.use_operation(
                        owner, target.connection_id, TargetOperation.BULK_IMPORT,
                        expected=binding, check_access=check, placement=planned,
                    ) as use,
                    use.adapter.session(target.namespace) as session,
                ):
                    statements = self.validate_batch(
                        use.adapter.dialect, value["batches"][index]["sql"], settings.statement_limit,
                    )
                    check()
                    if not isinstance(session, BulkSession):
                        raise BackendUnavailableError()
                    transaction = session.bulk_transaction(value["physicalTarget"])
                    try:
                        checkpoint(transaction, committing=False)
                        for statement in statements:
                            check()
                            claim.confirm("dispatching", index)
                            transaction.execute((Statement(statement),))
                        check()
                        checkpoint(transaction, committing=True)
                        # Cancellation or revocation during durable publication must
                        # still stop dispatch. The provider checks again at COMMIT.
                        check()
                        claim.confirm("committing", index)
                        transaction.commit()
                        uncertain = True
                    except Exception:
                        uncertain = True
                        if not transaction.commit_dispatched:
                            transaction.rollback()
                            uncertain = False
                        raise
                    finally:
                        transaction.close()

                def committed(job):
                    _claim(job, attempt)
                    if job["batches"][index] != value["batches"][index]:
                        raise evidence.unresolved()
                    job["batches"][index].update(status="committed", committedAt=now(), errorMessage=None)
                    stop_clock(job)
                    job["activeSince"] = now()
                    touch(job)

                self.repository.change(owner, workspace, identifier, committed, claim=claim)
            except Exception as error:
                failure_message = (
                    str(error)[:2048] if isinstance(error, (ApiProblem, ConsoleServiceError, GatewayError))
                    else "The database batch failed. Review the batch before resuming."
                )
                def failed(value):
                    _claim(value, attempt)
                    # A metadata transport can fail after the checkpoint landed.
                    if index is not None and value["batches"][index]["status"] == "committed":
                        value["status"] = "completed" if all(
                            b["status"] == "committed" for b in value["batches"]
                        ) else "paused"
                        stop_clock(value)
                        touch(value)
                        return
                    if uncertain:
                        value["status"] = "reconciliation_required"
                        message = "Outcome unconfirmed. Check the database outcome before resuming. Nothing will be retried automatically."
                    elif stopped.is_set() or value["status"] == "cancelling":
                        value["status"] = "paused"
                        message = "Cancelled; the current transaction was rolled back. Previously committed batches remain committed."
                    else:
                        value["status"] = "failed"
                        message = failure_message
                    value["errorMessage"] = message
                    if index is not None:
                        value["batches"][index]["status"] = "uncertain" if uncertain else "failed"
                        value["batches"][index]["errorMessage"] = message
                    stop_clock(value)
                    touch(value)
                self.repository.change(owner, workspace, identifier, failed, claim=claim)
                return
