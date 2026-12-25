"""Owner-bound raw console sessions and approved browser transfers."""
from __future__ import annotations

import anyio
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import secrets
import logging
import threading
import time
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.adapter import CopyAccess, RawAccess
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.errors import ConsoleCancelledError, CommitUncertainError, GatewayError
from schemii.schemii.ai.source_decision import ApprovedSource, check_retained_sources
from .routes import worker_session_check
from .service import ConsoleServiceError, check_target, console_access_errors


RAW_SESSION_IDLE_SECONDS = 1800
RAW_SESSION_SWEEP_SECONDS = 30


class SessionCreate(ApiModel):
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")
    expected_workspace_revision: Annotated[int, Field(strict=True, ge=1)]
    expected_settings_revision: Annotated[int, Field(strict=True, ge=1)]


class SqlCreate(ApiModel):
    expected_revision: Annotated[int, Field(strict=True, ge=1)] | None = None
    sql: str = Field(min_length=1, max_length=1024 * 1024)
    commit_mode: Literal["manual", "each_statement", "whole_run"] = "manual"

    def dispatch(self, dialect) -> tuple[tuple[str, ...], str | None]:
        if self.commit_mode == "whole_run":
            return (self.sql,), None
        return dialect.split_script(self.sql)


class ExplainCreate(ApiModel):
    commit_mode: Literal["manual", "each_statement", "whole_run"] = "manual"
    sql: str = Field(min_length=1, max_length=1024 * 1024)
    analyze: Annotated[bool, Field(strict=True)] = False


def now():
    return datetime.now(timezone.utc).isoformat()


def copy_policy(ticket):
    # COPY is a single protocol operation, including in whole-run mode.
    return SqlCreate(sql=ticket["sql"], commit_mode="manual" if ticket["commitMode"] == "manual" else "each_statement")


def _copy_operation(direction):
    return {"upload": TargetOperation.BULK_IMPORT, "download": TargetOperation.CSV_EXPORT}[direction]


@contextmanager
def _raw_access_errors():
    try:
        with console_access_errors():
            yield
    except ConsoleServiceError as error:
        if error.code == "console_target_changed":
            raise ApiProblem(409, "console_connection_changed", "Connection changed; open a new session") from error
        raise ApiProblem(error.status, error.code, str(error)) from error


class CopyDownload:
    """Close COPY and release its lease even if iteration never starts."""

    def __init__(self, manager, session, ticket, check_session):
        self.manager, self.session, self.ticket = manager, session, ticket
        self.check_session = check_session
        self.released = False
        self.iterator = self.stream()

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.iterator)

    def finish(self):
        with self.session["signalLock"]:
            if not self.released:
                self.released = True
                if self.ticket["status"] == "running":
                    self.ticket.update(status="failed", errorMessage="COPY download interrupted")
                self.manager.release(self.session)

    def cancel(self):
        with self.session["signalLock"]:
            if not self.released:
                # The driver may still return buffered rows after the signal.
                self.session["cancelled"].set()
                self.session["raw"].cancel()

    def close(self):
        try:
            self.iterator.close()
        finally:
            self.finish()

    def stream(self):
        dispatched = False

        def authorize():
            self.manager.check_dispatch(self.session, self.check_session, ticket=self.ticket)

        try:
            self.manager.start_reserved(self.session)
            with self.manager.scoped(self.session, authorize) as scoped:
                self.manager.prepare_policy(self.session, copy_policy(self.ticket), scoped)
                authorize()
                dispatched = True
                source = self.session["raw"].copy_download(self.ticket["sql"], session=scoped)
                try:
                    for chunk in source:
                        # Both native reads and client backpressure can outlive approval.
                        authorize()
                        yield chunk
                        authorize()
                finally:
                    source.close()
                authorize()
            self.ticket["status"] = "succeeded"
        except BaseException as error:
            self.ticket.update(status="failed", errorMessage=str(error)[:2048] or "COPY download interrupted")
            raise
        finally:
            try:
                if dispatched:
                    self.manager.track_pending(self.session, self.ticket["sql"], self.ticket["status"],
                                               private=self.ticket.get("approvedSources") is not None)
            finally:
                self.finish()


class CopyStreamingResponse(StreamingResponse):
    """Disconnects cancel PostgreSQL before waiting for blocking COPY reads."""

    def __init__(self, download, **kwargs):
        self.download = download
        super().__init__(download, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            async with anyio.create_task_group() as group:
                async def stream():
                    try:
                        await self.stream_response(send)
                    finally:
                        group.cancel_scope.cancel()

                group.start_soon(stream)
                await self.listen_for_disconnect(receive)
                await anyio.to_thread.run_sync(self.download.cancel)
                group.cancel_scope.cancel()
        finally:
            # The thread running next() has finished before the task group exits.
            # Shield cleanup from the disconnected request's cancellation scope.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self.download.close)


class RawSessionService:
    """Bounded volatile sessions and receipts, never durable result row storage."""
    def __init__(self, console, connections, *, clock=None):
        self.console = console
        self.connections = connections
        self.sessions = OrderedDict()
        self.lock = threading.RLock()
        self.opening_finished = threading.Condition(self.lock)
        self.opening = set()
        self.closed = False
        self._clock = clock or time.monotonic

    def observation_snapshot(self):
        """Never wait behind native cleanup to observe the registry."""
        if not self.lock.acquire(blocking=False):
            return {"registryStatus": "busy"}
        try:
            return {"registryStatus": "available", "registeredSessions": len(self.sessions),
                    "openingSessions": len(self.opening)}
        finally:
            self.lock.release()

    def _check_opening(self, connection=None):
        """Called under the registry lock before admitting or publishing a session."""
        if self.closed:
            if connection is not None:
                connection.close()
            raise ApiProblem(503, "console_service_closed", "Database sessions are shutting down")

    def create(self, owner, workspace, body, *, check_session=None, expected: TargetBinding | None = None):
        _, target = self.console._workspace_target(owner, workspace, body.expected_workspace_revision)
        with _raw_access_errors():
            binding = check_target(self.connections, owner, target, TargetOperation.RAW_SESSION,
                                   expected=expected)
        self.console._validate_settings_revision(owner, body.expected_settings_revision)
        self.reap()
        key = (owner, body.console_id)
        with self.lock:
            self._check_opening()
            maximum = self.console._maximum_live_read_sessions
            per_owner = self.console._maximum_live_read_sessions_per_identity
            owner_count = sum(s["owner"] == owner for s in self.sessions.values()) + sum(k[0] == owner for k in self.opening)
            if len(self.sessions) + len(self.opening) >= maximum or owner_count >= per_owner:
                raise ApiProblem(429, "console_session_capacity", "Close an unused console database session before opening another")
            if key in self.opening or any(s["owner"] == owner and s["consoleId"] == body.console_id for s in self.sessions.values()):
                raise ApiProblem(409, "console_session_exists", "Close the existing database session before opening another for this console")
            self.opening.add(key)
        def check():
            with self.lock:
                self._check_opening()
            if check_session is not None:
                check_session()
            self._validate_target(owner, workspace, target, binding)

        try:
            with (
                _raw_access_errors(),
                self.connections.use_operation(
                    owner, target.connection_id, TargetOperation.RAW_SESSION,
                    expected=binding, check_access=check,
                ) as use,
                use.adapter.session(target.namespace) as scoped,
            ):
                if not isinstance(scoped, RawAccess):
                    raise BackendUnavailableError()
                raw = scoped.raw(True, row_limit=self.console.settings(owner).row_page_size,
                                 byte_limit=self.console._page_memory_bytes)
                try:
                    check()
                except BaseException:
                    raw.close()
                    raise
                session = dict(id="raw_" + secrets.token_hex(16), owner=owner, workspaceId=workspace,
                               consoleId=body.console_id, target=target, binding=binding, raw=raw, status="open",
                               dialect=use.adapter.dialect,
                               createdAt=now(), lastUsedAt=now(), used=self._clock(),
                               executions=OrderedDict(), tickets=OrderedDict(), currentExecutionId=None,
                               revision=1, pendingStatements=[], pendingStatementsTruncated=False, transactionStartedAt=None,
                               operation=threading.Lock(), signalLock=threading.RLock(), cancelled=threading.Event())
                with self.lock:
                    self._check_opening(raw)
                    self.sessions[session["id"]] = session
            return self.view(session)
        finally:
            with self.opening_finished:
                self.opening.discard(key)
                self.opening_finished.notify_all()

    @contextmanager
    def scoped(self, session, authorize):
        """Use the held lease only under a fresh check of the original authority."""
        target = session["target"]
        with (
            _raw_access_errors(),
            self.connections.use_operation(
                session["owner"], target.connection_id, TargetOperation.RAW_SESSION,
                expected=session["binding"], check_access=authorize,
            ) as use,
            use.adapter.session(target.namespace) as scoped,
        ):
            authorize()
            yield scoped

    def get(self, owner, workspace, session_id, validate_target=True, *, expected: TargetBinding | None = None, check_session=None):
        with self.lock:
            session = self.sessions.get(session_id)
        if (session is None or session["owner"] != owner or session["workspaceId"] != workspace
                or self._expire_idle(session)):
            raise ApiProblem(404, "console_session_not_found", "Database session closed or expired; uncommitted work was rolled back. Open a new session.")
        if validate_target:
            self._check_access(session)
            if check_session is not None:
                check_session()
            if expected is not None and session["binding"] != expected:
                raise ApiProblem(409, "console_connection_changed", "Connection changed; open a new session")
        return session

    @contextmanager
    def execution_receipt(self, session, execution_id, *, sources=None, check_session=None):
        """Fence the whole receipt, including earlier results in a mixed script."""
        with session["signalLock"]:
            execution = session["executions"].get(execution_id)
            if execution is None or execution_id not in session.get("executionSources", {}):
                raise ApiProblem(404, "console_execution_not_found", "Execution receipt expired")
            approved = session["executionSources"][execution_id]
            operation = TargetOperation.EXPLAIN if execution_id in session["plans"] else None

        def check():
            # Never hold the session lock across grant reads, monitoring or sampling.
            with _raw_access_errors():
                self._check_access(session, operation)
            if approved is not None:
                self._check_execution_sources(session, execution, approved)
            if check_session is not None:
                check_session()
            with session["signalLock"]:
                if (self._expire_idle(session) or session["executions"].get(execution_id) is not execution
                        or session.get("executionSources", {}).get(execution_id, False) is not approved):
                    raise ApiProblem(404, "console_execution_not_found", "Execution receipt expired")

        check()
        try:
            # A running command can append results and notices while a poll is serialized.
            yield dict(execution, results=list(execution["results"]), notices=list(execution["notices"]))
        finally:
            check()
        if sources is not None and approved is not None:
            sources.update(approved)

    def _check_execution_sources(self, session, execution, approved):
        try:
            with _raw_access_errors():
                check_retained_sources(self.connections, session["binding"], approved)
        except ApiProblem as error:
            # A definitive denial retires just this handle, even if access
            # returns later. An unavailable metadata service can be retried.
            if error.status_code in (403, 404, 409):
                key = execution["id"]
                with session["signalLock"]:
                    if session["executions"].get(key) is execution:
                        del session["executions"][key]
                        session["executionSources"].pop(key, None)
                        session["plans"].discard(key)
            raise

    def _validate_target(self, owner, workspace, target, binding):
        current = self.console._workspace(owner, workspace)
        if (
            current.connection_id != target.connection_id
            or (getattr(current, "connection_owner_id", None) or owner) != (target.connection_owner_id or owner)
            or current.database != target.database
            or current.namespace != target.namespace
        ):
            raise ApiProblem(409, "console_target_changed", "Workspace target changed; close this database session and reconnect")
        with _raw_access_errors():
            check_target(self.connections, owner, target, TargetOperation.RAW_SESSION, expected=binding)

    def _check_access(self, session, operation=None):
        try:
            self._validate_target(session["owner"], session["workspaceId"], session["target"],
                                  session["binding"])
        except (ApiProblem, ConsoleServiceError):
            self._invalidate(session)
            raise
        if operation is not None:
            try:
                with _raw_access_errors():
                    check_target(self.connections, session["owner"], session["target"], operation,
                                 expected=session["binding"])
            except ApiProblem as error:
                # An unsupported optional action leaves the raw transaction usable.
                # A grant or target loss between the two checks retires its lease.
                if error.code != "target_operation_unsupported":
                    self._invalidate(session)
                raise
        if session.get("invalidated"):
            raise ApiProblem(409, "console_target_changed", "Database session expired. Open a new session.")

    def _invalidate(self, session):
        # Do not close a connection underneath PostgreSQL or a COPY context.
        # Its lease owner will retire it on release.
        with session["signalLock"]:
            session["invalidated"] = True
            if session["status"] == "open":
                self._close_claimed(session)

    def check_dispatch(self, session, check_session, *, is_authorized=None, ticket=None, operation=None):
        # The operation lease protects the retained connection. Do not reap or
        # take registry/signal locks while reading live authority.
        if check_session is not None:
            check_session()
        if ticket is not None:
            self.authorize_ticket(ticket)
            operation = _copy_operation(ticket["direction"])
        # Approval checks can block too. Read the operation flag last.
        if is_authorized and not is_authorized():
            raise ConsoleCancelledError()
        self._check_access(session, operation)
        if session["cancelled"].is_set():
            raise ConsoleCancelledError()

    @staticmethod
    def view(session):
        with session["signalLock"]:
            if session["status"] == "closed":
                raise ApiProblem(404, "console_session_not_found", "Database session closed or expired; uncommitted work was rolled back. Open a new session.")
            return {key: session[key] for key in ("id", "consoleId", "workspaceId", "status", "createdAt", "lastUsedAt", "currentExecutionId", "revision")} | {
                "backendPid": None, "transactionStatus": session["raw"].transaction_status,
                "pendingStatements": list(session["pendingStatements"]),
                "pendingStatementsTruncated": session["pendingStatementsTruncated"],
                "transactionStartedAt": session["transactionStartedAt"],
                "idleTimeoutSeconds": RAW_SESSION_IDLE_SECONDS,
                "expiresAt": (datetime.fromisoformat(session["lastUsedAt"]) + timedelta(seconds=RAW_SESSION_IDLE_SECONDS)).isoformat() if session["status"] == "open" else None}

    def _claim_locked(self, session, expected_revision):
        """Claim exclusive ownership even if the underlying connection failed."""
        with self.lock:
            if self.closed:
                raise ApiProblem(503, "console_service_closed", "Database sessions are shutting down")
        if session["status"] == "closed":
            raise ApiProblem(404, "console_session_not_found", "Database session closed or expired; uncommitted work was rolled back. Open a new session.")
        if expected_revision is not None and expected_revision != session["revision"]:
            raise ApiProblem(409, "console_session_changed", "Transaction changed after review. Refresh and review its pending SQL before committing or rolling back.")
        if not session["operation"].acquire(blocking=False):
            raise ApiProblem(409, "console_session_busy", "This session is running a command. Stop it or wait before running another.")

    def claim(self, session, expected_revision=None, *, reserved=False):
        with session["signalLock"]:
            self._claim_locked(session, expected_revision)
            try:
                session["raw"].begin_operation()
            except BaseException as error:
                session["operation"].release()
                if isinstance(error, GatewayError):
                    raise ApiProblem(409, "console_session_disconnected",
                                     "Connection lost. Review the last outcome and open a new session.") from error
                raise
            session.setdefault("cancelled", threading.Event()).clear()
            session["operationStarted"] = not reserved
            session.update(status="running", used=self._clock(), lastUsedAt=now(), revision=session["revision"] + 1)

    def release(self, session):
        with session["signalLock"]:
            if session["status"] == "closed":
                return
            try:
                if session.get("invalidated"):
                    self._close_claimed(session)
                else:
                    session.update(status="open", used=self._clock(), lastUsedAt=now(), currentExecutionId=None, revision=session["revision"] + 1)
            finally:
                session["operation"].release()

    def start_reserved(self, session):
        """Fence dispatch against shutdown retiring an unstarted reservation."""
        with session["signalLock"]:
            if self.closed or session["status"] == "closed":
                raise ApiProblem(503, "console_service_closed", "Database sessions are shutting down")
            if session["cancelled"].is_set():
                raise ApiProblem(409, "console_session_cancelled", "Database operation cancelled before execution")
            session["operationStarted"] = True

    def cancel(self, session):
        with session["signalLock"]:
            session.setdefault("cancelled", threading.Event()).set()
            for ticket in session["tickets"].values():
                if ticket["status"] == "ready":
                    ticket.update(status="failed", errorMessage="COPY transfer cancelled before starting")
            if session["status"] == "running":
                session["raw"].cancel()

    def validate_policy(self, session, body):
        # Commit policies are explicit user conveniences.
        if body.commit_mode != "manual":
            if session["raw"].transaction_status != "idle":
                raise ApiProblem(409, "console_transaction_open", "Finish the current transaction before choosing an automatic commit policy")
            dialect = session["dialect"]
            statements, _ = body.dispatch(dialect)
            if any(dialect.transaction_control(statement) for statement in statements):
                raise ApiProblem(422, "console_commit_policy_conflict", "Choose Manual to run SQL containing transaction commands")

    def prepare_policy(self, session, body, scoped):
        self.validate_policy(session, body)
        raw = session["raw"]
        if body.commit_mode == "whole_run" or (
            body.commit_mode == "manual" and raw.transaction_status == "idle"
            and not session["dialect"].transaction_control(body.sql)
        ):
            result = raw.begin(session=scoped)
            if result["errorMessage"]:
                raise ApiProblem(422, "console_begin_failed", result["errorMessage"])
            session["transactionStartedAt"] = now()

    def reserve(self, session, body, *, approved_sources: tuple[ApprovedSource, ...] | None = None, check_session=None):
        self.validate_policy(session, body)
        # A later syntax error cannot erase a plan in an independently sent command.
        statements, _ = body.dispatch(session["dialect"])
        plan = any(kind != "read" for statement in statements for kind in session["dialect"].query_authorities(statement))
        self._check_access(session, TargetOperation.EXPLAIN if plan else None)
        if approved_sources is not None:
            with _raw_access_errors():
                check_retained_sources(self.connections, session["binding"], approved_sources)
        if check_session is not None:
            check_session()
        self.claim(session, body.expected_revision, reserved=True)
        execution = dict(id="rex_" + secrets.token_hex(16), sessionId=session["id"], status="reserved",
                         results=[], errorMessage=None, sqlstate=None, elapsedMs=0,
                         transactionStatus=session["raw"].transaction_status, notices=[],
                         completedStatements=0, createdAt=now())
        with session["signalLock"]:
            plans = session.setdefault("plans", set())
            # Keep private comparison evidence out of every public receipt.
            # An explicit None denotes an execution with no extra sources.
            evidence = session.setdefault("executionSources", {})
            while len(session["executions"]) >= 20:
                expired, _ = session["executions"].popitem(last=False)
                plans.discard(expired)
                evidence.pop(expired, None)
            if plan:
                plans.add(execution["id"])
            session["executions"][execution["id"]] = execution
            evidence[execution["id"]] = approved_sources
            session["currentExecutionId"] = execution["id"]
        return execution

    def run(self, session, execution, body, is_authorized=None, *, check_session=None):
        try:
            self.start_reserved(session)
        except ApiProblem as error:
            execution.update(status="cancelled", errorMessage=str(error), sqlstate="57014")
            self.release(session)
            return
        execution["status"] = "running"
        started = time.monotonic()
        raw = session["raw"]
        dispatched = 0

        def authorize():
            self.check_dispatch(session, check_session, is_authorized=is_authorized, operation=operation)
            if private:
                self._check_execution_sources(session, execution, approved)
                with session["signalLock"]:
                    if (session["cancelled"].is_set()
                            or session["executions"].get(execution["id"]) is not execution):
                        raise ConsoleCancelledError()

        private = True
        try:
            with session["signalLock"]:
                approved = session.get("executionSources", {}).get(execution["id"], ())
                operation = TargetOperation.EXPLAIN if execution["id"] in session["plans"] else None
            private = approved is not None
            if private:
                self._check_execution_sources(session, execution, approved)
            if not private:
                self.console._repository.record_history(session["owner"], session["workspaceId"], body.sql,
                                                         datetime.now(timezone.utc), self.console._query_history_limit)
            if session["cancelled"].is_set() or (is_authorized and not is_authorized()):
                execution.update(status="cancelled", errorMessage="Query cancelled before it started", sqlstate="57014")
                return
            statements, scan_error = body.dispatch(session["dialect"])
            if scan_error is not None:
                execution.update(status="failed", errorMessage=scan_error)
                return
            with self.scoped(session, authorize) as scoped:
                if body.commit_mode == "whole_run":
                    self.prepare_policy(session, body, scoped)
                for statement in statements:
                    if body.commit_mode == "manual":
                        self.prepare_policy(session, SqlCreate(sql=statement), scoped)
                    authorize()
                    dispatched += 1
                    result = raw.execute(statement, execution.update, session=scoped, notices=execution["notices"])
                    if raw.transaction_status in {"intrans", "inerror"}:
                        session["transactionStartedAt"] = session["transactionStartedAt"] or now()
                    else:
                        session["transactionStartedAt"] = None
                    rows = result.pop("results")
                    execution["results"].extend(rows[:max(0, 1000 - len(execution["results"]))])
                    execution.update(result)
                    if execution["errorMessage"]:
                        break
                if body.commit_mode == "whole_run":
                    if execution["errorMessage"]:
                        raw.rollback()
                    else:
                        authorize()
                        boundary = raw.commit(session=scoped)
                        if boundary["errorMessage"]:
                            execution.update(errorMessage=boundary["errorMessage"], sqlstate=boundary["sqlstate"])
                            if raw.transaction_status in {"intrans", "inerror"}:
                                raw.rollback()
            execution["status"] = "cancelled" if execution["sqlstate"] == "57014" else "failed" if execution["errorMessage"] else "succeeded"
        except Exception as error:
            uncertain = isinstance(error, CommitUncertainError)
            cancelled = (session["cancelled"].is_set() or isinstance(error, ConsoleCancelledError)) and not uncertain
            execution.update(status="uncertain" if uncertain else "cancelled" if cancelled else "failed", errorMessage=str(error)[:2048], sqlstate="57014" if cancelled else getattr(error, "sqlstate", None))
            if body.commit_mode == "whole_run" and raw.transaction_status in {"intrans", "inerror"}:
                try:
                    raw.rollback()
                except Exception:
                    session["invalidated"] = True
        finally:
            try:
                for index, result in enumerate(execution["results"]):
                    result["statementIndex"] = index
                execution.update(completedStatements=len(execution["results"]),
                                 elapsedMs=round((time.monotonic() - started) * 1000),
                                 transactionStatus=raw.transaction_status)
                self.track_pending(session, body.sql, execution["status"], execution["results"],
                                   dispatched=dispatched, private=private)
            finally:
                self.release(session)

    def track_pending(self, session, sql_text, status, results=(), *, dispatched=None, private=False):
        if session["raw"].transaction_status not in {"intrans", "inerror"}:
            session.update(pendingStatements=[], pendingStatementsTruncated=False, transactionStartedAt=None)
            return
        session["transactionStartedAt"] = session["transactionStartedAt"] or now()
        parts, failure = session["dialect"].split_script(sql_text)
        if failure:
            parts = (sql_text,)
        for index, statement in enumerate(parts):
            if dispatched is not None and index >= dispatched:
                break
            if results and index >= len(results) and status == "succeeded":
                break
            boundary = session["dialect"].transaction_action(statement) in {"commit", "rollback", "prepare"}
            if boundary and index < len(results):
                session.update(pendingStatements=[], pendingStatementsTruncated=False, transactionStartedAt=now())
                continue
            if private:
                statement = "Assistant statement. Review the approved action before committing."
            pending = session["pendingStatements"]
            if len(pending) >= 100 or sum(len(item["sql"]) for item in pending) + len(statement) > 1024 * 1024:
                session["pendingStatementsTruncated"] = True
                continue
            pending.append({"sql": statement, "status": "succeeded" if index < len(results) else status, "ranAt": now()})
            if status != "succeeded" and index >= len(results):
                break

    def list_sessions(self, owner, workspace, *, check_session=None):
        self.console._require_workspace(owner, workspace)
        with self.lock:
            selected = tuple(s for s in self.sessions.values()
                             if s["owner"] == owner and s["workspaceId"] == workspace)
        sessions = []
        for session in selected:
            if self._expire_idle(session):
                continue
            try:
                self._check_access(session)
                sessions.append(self.view(session))
            except ApiProblem as error:
                if error.code != "console_session_not_found" and not session.get("invalidated"):
                    raise
        if check_session is not None:
            check_session()
        return {"sessions": sessions}

    def activity(self, session, *, check_session=None):
        def check():
            self._check_access(session)
            if check_session is not None:
                check_session()

        data = self.view(session)
        try:
            with self.scoped(session, check) as scoped:
                data.update(session["raw"].activity(
                    session=scoped, started_before=datetime.fromisoformat(session["createdAt"])
                ))
        except ApiProblem:
            self._invalidate(session)
            raise
        except GatewayError:
            data.update(monitoringAvailable=False, monitoringMessage="Database activity is temporarily unavailable")
        check()
        return data

    def ticket(self, session, body, direction, *, is_authorized=None, approved_sources=None):
        if not isinstance(session["raw"], CopyAccess):
            raise ApiProblem(403, "target_operation_unsupported", "COPY is unavailable on this connection.")
        if not session["dialect"].valid_copy(body.sql, direction):
            raise ApiProblem(422, "console_copy_direction", "Enter exactly one COPY FROM STDIN command for upload or COPY TO STDOUT command for download")
        self._check_access(session, _copy_operation(direction))
        self.validate_policy(session, body)
        ticket = dict(id="cpy_" + secrets.token_hex(16), sql=body.sql, direction=direction,
                      status="ready", errorMessage=None, commitMode=body.commit_mode)
        if is_authorized is not None or approved_sources is not None:
            ticket.update(isAuthorized=is_authorized, expectedRevision=body.expected_revision,
                          approvedSources=approved_sources, binding=session["binding"])
            self.authorize_ticket(ticket)
        with session["signalLock"]:
            if "expectedRevision" in ticket and session["revision"] != body.expected_revision:
                raise ApiProblem(409, "console_session_changed", "Review the current session revision")
            while len(session["tickets"]) >= 20:
                session["tickets"].popitem(last=False)
            session["tickets"][ticket["id"]] = ticket
        return self.ticket_view(ticket)

    @staticmethod
    def ticket_view(ticket):
        return {k: ticket[k] for k in ("id", "status", "errorMessage")}

    def authorize_ticket(self, ticket):
        # COPY runs after the approval request ends. Check both the chat
        # policy and its original source versions, including for diagnostics.
        if not ticket.get("revoked") and "binding" in ticket:
            try:
                with _raw_access_errors():
                    binding = ticket["binding"]
                    self.connections.check_operation(
                        binding.actor_id, binding.identity.profile_id, TargetOperation.AI_READ, expected=binding
                    )
                    if ticket.get("approvedSources") is not None:
                        check_retained_sources(self.connections, binding, ticket["approvedSources"])
            except ApiProblem as error:
                if error.status_code not in (403, 404, 409):
                    raise
                ticket["revoked"] = True
        if not ticket.get("revoked") and ticket.get("isAuthorized") and not ticket["isAuthorized"]():
            ticket["revoked"] = True
        if ticket.get("revoked"):
            raise ApiProblem(409, "ai_permission_changed", "COPY authorization was revoked or its request stopped")

    def find_ticket(self, session, ticket_id, direction):
        ticket = session["tickets"].get(ticket_id)
        if ticket is None or ticket["direction"] != direction:
            raise ApiProblem(404, "console_copy_not_found", "COPY transfer not found")
        return ticket

    def download(self, session, ticket, *, check_session=None):
        self._check_access(session, TargetOperation.CSV_EXPORT)
        self.authorize_ticket(ticket)
        with session["signalLock"]:
            if ticket["status"] != "ready":
                raise ApiProblem(409, "console_copy_used", "COPY transfer has already started; create another to run it again")
            self.claim(session, ticket.get("expectedRevision"), reserved=True)
            ticket["status"] = "running"
        return CopyDownload(self, session, ticket, check_session)

    def close_session(self, session, expected_revision=None):
        with session["signalLock"]:
            if session["status"] == "closed":
                return
            self._claim_locked(session, expected_revision)
            try:
                self._close_claimed(session)
            finally:
                session["operation"].release()

    def _close_claimed(self, session):
        session["raw"].close()
        session.update(status="closed", currentExecutionId=None)
        with self.lock:
            self.sessions.pop(session["id"], None)

    def reap(self):
        with self.lock:
            sessions = tuple(self.sessions.values())
        for session in sessions:
            self._expire_idle(session)

    def _expire_idle(self, session):
        # Polls only inspect their own session. Admission and maintenance still
        # sweep all sessions. Recheck the deadline under the claim/release lock.
        with session["signalLock"]:
            if session["status"] == "closed":
                return True
            if session["status"] != "open" or self._clock() - session["used"] < RAW_SESSION_IDLE_SECONDS:
                return False
            if not session["operation"].acquire(blocking=False):
                return False
            try:
                self._close_claimed(session)
                return True
            finally:
                session["operation"].release()

    async def maintain(self, stop):
        """Sweep idle sessions without raw requests; stop waits for any sweep."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=RAW_SESSION_SWEEP_SECONDS)
            except asyncio.TimeoutError:
                try:
                    await asyncio.to_thread(self.reap)
                except Exception:
                    logging.getLogger(__name__).exception("Raw Console session maintenance failed")

    def close(self):
        with self.lock:
            self.closed = True
            sessions = tuple(self.sessions.values())
        for session in sessions:
            # Cancel active work before waiting for its operation lease, then
            # close once release has restored the session's idle state.
            with session["signalLock"]:
                if session["status"] == "closed":
                    continue
                try:
                    self.cancel(session)
                except Exception:
                    logging.getLogger(__name__).exception("Raw Console shutdown cancellation failed")
                if session["status"] == "running" and not session.get("operationStarted", True):
                    # The dispatch fence and this retirement share signalLock;
                    # no executing thread owns an unstarted reservation.
                    self._close_claimed(session)
                    session["operation"].release()
                    continue
            with session["operation"], session["signalLock"]:
                if session["status"] != "closed":
                    self._close_claimed(session)
        with self.opening_finished:
            self.opening_finished.wait_for(lambda: not self.opening)


router = APIRouter(prefix="/api/v1/schemii/workspaces/{workspace_id}/console/sessions", tags=["schemii-sql-console"])


def service(request: Request) -> RawSessionService:
    return request.app.state.raw_console


def owned(request, principal, workspace_id, session_id, validate_target=True):
    try:
        return service(request).get(principal.user_id, workspace_id, session_id, validate_target)
    except ConsoleServiceError as error:
        raise ApiProblem(error.status, error.code, str(error)) from error


@router.get("")
def list_sessions(workspace_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """List this owner's workspace sessions and bounded SQL history in open transactions."""
    return service(request).list_sessions(principal.user_id, workspace_id)


@router.post("", status_code=201)
def create_session(workspace_id: str, body: SessionCreate, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Open an owner-bound PostgreSQL session using the connection role's privileges."""
    try:
        return service(request).create(principal.user_id, workspace_id, body,
                                       check_session=worker_session_check(request, principal.user_id))
    except ConsoleServiceError as error:
        raise ApiProblem(error.status, error.code, str(error)) from error
    except GatewayError as error:
        raise ApiProblem(502, error.code, str(error)) from error


@router.get("/{session_id}")
def get_session(workspace_id: str, session_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Read actual PostgreSQL session and transaction status without running SQL."""
    return service(request).view(owned(request, principal, workspace_id, session_id))


@router.delete("/{session_id}", status_code=204)
def close_session(workspace_id: str, session_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> Response:
    """Disconnect and roll back any open transaction; running work must be stopped first."""
    service(request).close_session(owned(request, principal, workspace_id, session_id, False))
    return Response(status_code=204)


@router.post("/{session_id}/executions", status_code=201)
def create_execution(workspace_id: str, session_id: str, body: SqlCreate, request: Request, background_tasks: BackgroundTasks, principal: Principal = Depends(get_current_principal)) -> dict:
    """Run exact human SQL; automatic commit policies apply only when explicitly selected."""
    session = owned(request, principal, workspace_id, session_id)
    execution = service(request).reserve(session, body)
    background_tasks.add_task(service(request).run, session, execution, body,
                              check_session=worker_session_check(request, principal.user_id))
    return execution.copy()


def build_raw_explain_sql(session, sql, analyze=False):
    try:
        return session["dialect"].build_raw_explain_sql(sql, analyze=analyze)
    except ConsoleStatementValidationError as error:
        raise ApiProblem(422, error.code, str(error)) from error


@router.post("/{session_id}/explain", status_code=201)
def explain_execution(workspace_id: str, session_id: str, body: ExplainCreate, request: Request, background_tasks: BackgroundTasks, principal: Principal = Depends(get_current_principal)) -> dict:
    """Explain one command in this exact session; ANALYZE executes with its current privileges."""
    session = owned(request, principal, workspace_id, session_id)
    sql_text = build_raw_explain_sql(session, body.sql, body.analyze)
    return create_execution(workspace_id, session_id, SqlCreate(sql=sql_text, commit_mode=body.commit_mode), request, background_tasks, principal)


@router.get("/{session_id}/executions/{execution_id}")
def get_execution(workspace_id: str, session_id: str, execution_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Poll a retained receipt without replaying commands."""
    session = owned(request, principal, workspace_id, session_id)
    with service(request).execution_receipt(session, execution_id) as receipt:
        return receipt


@router.get("/{session_id}/activity")
def get_activity(workspace_id: str, session_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Observe database waits and blockers through the independent monitoring connection lane."""
    return service(request).activity(owned(request, principal, workspace_id, session_id))


@router.post("/{session_id}/cancel")
def cancel_execution(workspace_id: str, session_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Signal this exact retained PostgreSQL connection, including COPY operations."""
    session = owned(request, principal, workspace_id, session_id, False)
    service(request).cancel(session)
    return service(request).view(session)


@router.post("/{session_id}/copy/uploads", status_code=201)
def create_upload(workspace_id: str, session_id: str, body: SqlCreate, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Prepare an owner-bound one-use COPY FROM STDIN upload; SQL is not yet executed."""
    return service(request).ticket(owned(request, principal, workspace_id, session_id), body, "upload")


@router.put("/{session_id}/copy/uploads/{ticket_id}")
async def upload_copy(workspace_id: str, session_id: str, ticket_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Stream request bytes directly into PostgreSQL COPY without file or row persistence."""
    session = await anyio.to_thread.run_sync(owned, request, principal, workspace_id, session_id)
    manager = service(request)
    ticket = manager.find_ticket(session, ticket_id, "upload")
    check_session = worker_session_check(request, session["owner"])

    def authorize():
        manager.check_dispatch(session, check_session, ticket=ticket)

    def start():
        manager._check_access(session, TargetOperation.BULK_IMPORT)
        manager.authorize_ticket(ticket)
        with session["signalLock"]:
            if ticket["status"] != "ready":
                raise ApiProblem(409, "console_copy_used", "COPY transfer has already started")
            manager.claim(session, ticket.get("expectedRevision"))
            ticket["status"] = "running"

    def chunks():
        iterator = request.stream()
        try:
            while True:
                try:
                    chunk = anyio.from_thread.run(iterator.__anext__)
                except StopAsyncIteration:
                    return
                authorize()
                yield chunk
        finally:
            anyio.from_thread.run(iterator.aclose)

    def upload():
        dispatched = False
        start()
        try:
            with manager.scoped(session, authorize) as scoped:
                manager.prepare_policy(session, copy_policy(ticket), scoped)
                authorize()
                dispatched = True
                accepted = session["raw"].copy_upload(ticket["sql"], chunks(), session=scoped)
        except BaseException as error:
            ticket.update(status="failed", errorMessage=str(error)[:2048] or "COPY upload interrupted")
            if isinstance(error, ApiProblem) or not isinstance(error, Exception):
                raise
            manager.authorize_ticket(ticket)
            raise ApiProblem(422, "console_copy_failed", ticket["errorMessage"]) from error
        else:
            # Preserve the accepted write, but withhold its details after a late denial.
            ticket["status"] = "succeeded"
            result = manager.ticket_view(ticket)
            try:
                authorize()
            except (ApiProblem, ConsoleServiceError, MetadataStorageUnavailableError, ConsoleCancelledError):
                return result
            return result | accepted
        finally:
            try:
                if dispatched:
                    manager.track_pending(session, ticket["sql"], ticket["status"],
                                          private=ticket.get("approvedSources") is not None)
            finally:
                manager.release(session)

    return await anyio.to_thread.run_sync(upload)


@router.post("/{session_id}/copy/downloads", status_code=201)
def create_download(workspace_id: str, session_id: str, body: SqlCreate, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Prepare a one-use COPY TO STDOUT ticket for native browser streaming downloads."""
    return service(request).ticket(owned(request, principal, workspace_id, session_id), body, "download")


@router.get("/{session_id}/copy/downloads/{ticket_id}/status")
def download_status(workspace_id: str, session_id: str, ticket_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> dict:
    """Read native COPY transfer completion or PostgreSQL errors."""
    session = owned(request, principal, workspace_id, session_id)
    manager = service(request)
    ticket = manager.find_ticket(session, ticket_id, "download")
    result = manager.ticket_view(ticket)
    manager._check_access(session, TargetOperation.CSV_EXPORT)
    manager.authorize_ticket(ticket)
    return result


@router.get("/{session_id}/copy/downloads/{ticket_id}")
def download_copy(workspace_id: str, session_id: str, ticket_id: str, request: Request, principal: Principal = Depends(get_current_principal)) -> StreamingResponse:
    """Stream COPY bytes directly to the browser download manager."""
    session = owned(request, principal, workspace_id, session_id)
    ticket = service(request).find_ticket(session, ticket_id, "download")
    download = service(request).download(session, ticket, check_session=worker_session_check(request, principal.user_id))
    return CopyStreamingResponse(download, media_type="application/octet-stream",
                             headers={"Content-Disposition": 'attachment; filename="query-copy.dat"', "Cache-Control": "no-store"})


@router.post("/{session_id}/copy/download")
def download_copy_direct(workspace_id: str, session_id: str, body: SqlCreate, request: Request, principal: Principal = Depends(get_current_principal)) -> StreamingResponse:
    """Stream COPY output for browsers supporting a writable file picker."""
    session = owned(request, principal, workspace_id, session_id)
    ticket_view = service(request).ticket(session, body, "download")
    return download_copy(workspace_id, session_id, ticket_view["id"], request, principal)
