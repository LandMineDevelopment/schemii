"""Owner-bound raw human PostgreSQL sessions; AI uses separate managed execution."""
from __future__ import annotations

import anyio
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import cached_property
import secrets
import logging
import threading
import time
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pglast import split
from pglast.parser import ParseError
from pydantic import Field
from psycopg import InterfaceError, OperationalError

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.postgres.console.raw import RawSession
from schemii.common.postgres.errors import PostgresConsoleCancelledError, PostgresGatewayError
from schemii.common.postgres.query_plans import query_authorities
from schemii.schemii.ai.source_decision import ApprovedSource, check_retained_sources
from .routes import worker_session_check
from .service import ConsoleServiceError, check_target, console_access_errors, matches_target


RAW_SESSION_IDLE_SECONDS = 1800
RAW_SESSION_SWEEP_SECONDS = 30
COPY_DOWNLOAD_BATCH_BYTES = 64 * 1024
COPY_DOWNLOAD_BATCH_BLOCKS = 256

class SessionCreate(ApiModel):
    console_id: str = Field(pattern=r"^con_[0-9a-f]{32}$")
    expected_workspace_revision: Annotated[int, Field(strict=True, ge=1)]
    expected_settings_revision: Annotated[int, Field(strict=True, ge=1)]


class SqlCreate(ApiModel):
    expected_revision: Annotated[int, Field(strict=True, ge=1)] | None = None
    sql: str = Field(min_length=1, max_length=1024 * 1024)
    commit_mode: Literal["manual", "each_statement", "whole_run"] = "manual"

    @cached_property
    def dispatch(self) -> tuple[tuple[str, ...], str | None]:
        """Share the exact commands or scanner failure with this request's worker."""
        if self.commit_mode == "whole_run":
            return (self.sql,), None
        try:
            return split(self.sql, with_parser=False), None
        except ParseError as error:
            # No command can run. The worker still publishes the normal failed receipt.
            return (), str(error)[:2048]


class ExplainCreate(ApiModel):
    commit_mode: Literal["manual", "each_statement", "whole_run"] = "manual"
    sql: str = Field(min_length=1, max_length=1024 * 1024)
    analyze: Annotated[bool, Field(strict=True)] = False


def now():
    return datetime.now(timezone.utc).isoformat()


def copy_policy(ticket):
    # COPY is a single protocol operation, including in whole-run mode.
    mode = "each_statement" if ticket["commitMode"] == "whole_run" else ticket["commitMode"]
    return SqlCreate(sql=ticket["sql"], commit_mode=mode)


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


def _copy_download_batches(source, cancelled):
    """Send the first block promptly, then bound both bytes and native reads per batch."""
    buffer = bytearray()
    blocks = 0
    for index, block in enumerate(source):
        if cancelled.is_set():
            raise PostgresConsoleCancelledError()
        remaining = memoryview(block)
        while remaining:
            size = min(len(remaining), COPY_DOWNLOAD_BATCH_BYTES - len(buffer))
            buffer.extend(remaining[:size])
            remaining = remaining[size:]
            blocks += 1
            if index == 0 or blocks >= COPY_DOWNLOAD_BATCH_BLOCKS or len(buffer) == COPY_DOWNLOAD_BATCH_BYTES:
                yield bytes(buffer)
                buffer.clear()
                blocks = 0
    if buffer:
        yield bytes(buffer)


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
            self.manager.prepare_policy(self.session, copy_policy(self.ticket), authorize)
            authorize()
            dispatched = True
            source = self.session["raw"].copy_download(self.ticket["sql"])
            try:
                for chunk in _copy_download_batches(source, self.session["cancelled"]):
                    # Both PostgreSQL reads and client backpressure can outlive
                    # a login, a transfer approval or a database grant.
                    authorize()
                    yield chunk
                    authorize()
            finally:
                source.close()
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
    def __init__(self, console, connections, postgres, *, clock=None):
        self.console = console
        self.connections = connections
        self.postgres = postgres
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
        try:
            with _raw_access_errors(), self.connections.use_operation(
                owner, target.connection_id, TargetOperation.RAW_SESSION, self.postgres, expected=binding,
            ) as authorized:
                resolved = authorized.connection
                if not matches_target(owner, target, resolved):
                    raise ApiProblem(409, "console_target_changed", "The PostgreSQL connection changed")
                connection = self.postgres._connect(resolved, retained=True)
                with self.lock:
                    self._check_opening(connection)
                try:
                    # Admission can block. Recheck before RawSession sends setup SQL,
                    # without holding the registry lock across metadata reads.
                    row_limit = self.console.settings(owner).row_page_size
                    if check_session is not None:
                        check_session()
                    self._validate_target(owner, workspace, target, binding)
                    raw = RawSession(connection, target.namespace, autocommit=True,
                                     row_limit=row_limit,
                                     byte_limit=self.console._page_memory_bytes)
                    self._validate_target(owner, workspace, target, binding)
                except Exception:
                    connection.close()
                    raise
                session = dict(id="raw_" + secrets.token_hex(16), owner=owner, workspaceId=workspace,
                               consoleId=body.console_id, target=target, binding=binding, raw=raw, status="open",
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

    def get(self, owner, workspace, session_id, validate_target=True, *, expected: TargetBinding | None = None):
        with self.lock:
            session = self.sessions.get(session_id)
        if (session is None or session["owner"] != owner or session["workspaceId"] != workspace
                or self._expire_idle(session)):
            raise ApiProblem(404, "console_session_not_found", "Database session closed or expired; uncommitted work was rolled back. Open a new session.")
        if validate_target:
            self._check_access(session)
            if expected is not None and session["binding"] != expected:
                raise ApiProblem(409, "console_connection_changed", "Connection changed; open a new session")
        return session

    @contextmanager
    def execution_receipt(self, session, execution_id, *, sources=None):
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
            raise PostgresConsoleCancelledError()
        self._check_access(session, operation)
        if session["cancelled"].is_set():
            raise PostgresConsoleCancelledError()

    @staticmethod
    def view(session):
        with session["signalLock"]:
            if session["status"] == "closed":
                raise ApiProblem(404, "console_session_not_found", "Database session closed or expired; uncommitted work was rolled back. Open a new session.")
            return {key: session[key] for key in ("id", "consoleId", "workspaceId", "status", "createdAt", "lastUsedAt", "currentExecutionId", "revision")} | {
                "backendPid": session["raw"].backend_pid, "transactionStatus": session["raw"].transaction_status,
                "pendingStatements": list(session["pendingStatements"]),
                "pendingStatementsTruncated": session["pendingStatementsTruncated"],
                "transactionStartedAt": session["transactionStartedAt"],
                "idleTimeoutSeconds": RAW_SESSION_IDLE_SECONDS,
                "expiresAt": (datetime.fromisoformat(session["lastUsedAt"]) + timedelta(seconds=RAW_SESSION_IDLE_SECONDS)).isoformat() if session["status"] == "open" else None}

    def claim(self, session, expected_revision=None, *, reserved=False):
        with session["signalLock"]:
            with self.lock:
                if self.closed:
                    raise ApiProblem(503, "console_service_closed", "Database sessions are shutting down")
            if session["status"] == "closed":
                raise ApiProblem(404, "console_session_not_found", "Database session closed or expired; uncommitted work was rolled back. Open a new session.")
            if expected_revision is not None and expected_revision != session["revision"]:
                raise ApiProblem(409, "console_session_changed", "Transaction changed after review. Refresh and review its pending SQL before committing or rolling back.")
            if not session["operation"].acquire(blocking=False):
                raise ApiProblem(409, "console_session_busy", "This session is running a command. Stop it or wait before running another.")
            try:
                session["raw"].begin_operation()
            except BaseException:
                session["operation"].release()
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
            from pglast import parse_sql
            statements, _ = body.dispatch
            for statement in statements:
                try:
                    nodes = parse_sql(statement)
                except Exception:
                    continue  # PostgreSQL supplies authoritative syntax diagnostics.
                if any(type(node.stmt).__name__ == "TransactionStmt" for node in nodes):
                    raise ApiProblem(422, "console_commit_policy_conflict", "Choose Manual to run SQL containing transaction commands")

    def prepare_policy(self, session, body, authorize):
        self.validate_policy(session, body)
        raw = session["raw"]
        if body.commit_mode == "whole_run":
            begin = True
        elif body.commit_mode == "manual" and raw.transaction_status == "idle":
            from pglast import parse_sql
            try:
                nodes = parse_sql(body.sql)
            except Exception:
                nodes = ()
            begin = not any(type(node.stmt).__name__ == "TransactionStmt" for node in nodes)
        else:
            begin = False
        if begin:
            authorize()
            result = raw.execute("BEGIN", lambda _: None)
            if result["errorMessage"]:
                raise ApiProblem(422, "console_begin_failed", result["errorMessage"])
            session["transactionStartedAt"] = now()

    def reserve(self, session, body, *, approved_sources: tuple[ApprovedSource, ...] | None = None):
        self.validate_policy(session, body)
        # A later syntax error cannot erase a plan in an independently sent command.
        statements, _ = body.dispatch
        plan = any(kind != "read" for statement in statements for kind in query_authorities(statement))
        self._check_access(session, TargetOperation.EXPLAIN if plan else None)
        if approved_sources is not None:
            with _raw_access_errors():
                check_retained_sources(self.connections, session["binding"], approved_sources)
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
        def notice(diagnostic):
            if len(execution["notices"]) < 100:
                execution["notices"].append({"severity": diagnostic.severity, "message": (diagnostic.message_primary or "")[:2048]})
        raw = session["raw"]
        byte_limit = raw.byte_limit
        dispatched = 0

        def authorize():
            self.check_dispatch(session, check_session, is_authorized=is_authorized, operation=operation)
            if private:
                self._check_execution_sources(session, execution, approved)
                with session["signalLock"]:
                    if (session["cancelled"].is_set()
                            or session["executions"].get(execution["id"]) is not execution):
                        raise PostgresConsoleCancelledError()

        attached = False
        private = True
        try:
            with session["signalLock"]:
                approved = session.get("executionSources", {}).get(execution["id"], ())
                operation = TargetOperation.EXPLAIN if execution["id"] in session["plans"] else None
            private = approved is not None
            if private:
                self._check_execution_sources(session, execution, approved)
            raw.connection.add_notice_handler(notice)
            attached = True
            if not private:
                self.console._repository.record_history(session["owner"], session["workspaceId"], body.sql,
                                                         datetime.now(timezone.utc), self.console._query_history_limit)
            if session["cancelled"].is_set() or (is_authorized and not is_authorized()):
                execution.update(status="cancelled", errorMessage="Query cancelled before it started", sqlstate="57014")
                return
            statements, scan_error = body.dispatch
            if scan_error is not None:
                execution.update(status="failed", errorMessage=scan_error)
                return
            if body.commit_mode == "whole_run":
                self.prepare_policy(session, body, authorize)
            for statement in statements:
                if body.commit_mode == "manual":
                    self.prepare_policy(session, SqlCreate(sql=statement, commit_mode="manual"), authorize)
                authorize()
                dispatched += 1
                result = raw.execute(statement, execution.update)
                if raw.transaction_status in {"intrans", "inerror"}:
                    session["transactionStartedAt"] = session["transactionStartedAt"] or now()
                else:
                    session["transactionStartedAt"] = None
                rows = result.pop("results")
                raw.byte_limit = max(0, raw.byte_limit - sum(64 + sum(32 + len(value.encode("utf-8")) if value is not None else 8 for value in row) for result_row in rows for row in result_row["rows"]))
                execution["results"].extend(rows[:max(0, 1000 - len(execution["results"]))])
                execution.update(result)
                if execution["errorMessage"]:
                    break
            if body.commit_mode == "whole_run":
                if execution["errorMessage"]:
                    raw.rollback()
                else:
                    authorize()
                    boundary = raw.execute("COMMIT", lambda _: None)
                    if boundary["errorMessage"]:
                        execution.update(errorMessage=boundary["errorMessage"], sqlstate=boundary["sqlstate"])
                        if raw.transaction_status in {"intrans", "inerror"}:
                            raw.rollback()
            elif not execution["errorMessage"] and (session["cancelled"].is_set() or (is_authorized and not is_authorized())):
                execution.update(errorMessage="Query cancelled", sqlstate="57014")
            execution["status"] = "cancelled" if execution["sqlstate"] == "57014" else "failed" if execution["errorMessage"] else "succeeded"
        except Exception as error:
            uncertain = isinstance(error, (OperationalError, InterfaceError)) and not getattr(error, "sqlstate", None)
            cancelled = (session["cancelled"].is_set() or isinstance(error, PostgresConsoleCancelledError)) and not uncertain
            execution.update(status="uncertain" if uncertain else "cancelled" if cancelled else "failed", errorMessage=str(error)[:2048], sqlstate="57014" if cancelled else getattr(error, "sqlstate", None))
            if body.commit_mode == "whole_run" and raw.transaction_status in {"intrans", "inerror"}:
                try:
                    raw.rollback()
                except Exception:
                    raw.close()
        finally:
            try:
                raw.byte_limit = byte_limit
                if attached:
                    raw.connection.remove_notice_handler(notice)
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
        from pglast import parse_sql
        from pglast.enums import TransactionStmtKind
        session["transactionStartedAt"] = session["transactionStartedAt"] or now()
        try:
            parts = split(sql_text, with_parser=False)
        except Exception:
            parts = (sql_text,)
        for index, statement in enumerate(parts):
            if dispatched is not None and index >= dispatched:
                break
            if results and index >= len(results) and status == "succeeded":
                break
            try:
                node = parse_sql(statement)[0].stmt
                boundary = type(node).__name__ == "TransactionStmt" and node.kind in {
                    TransactionStmtKind.TRANS_STMT_COMMIT, TransactionStmtKind.TRANS_STMT_ROLLBACK,
                    TransactionStmtKind.TRANS_STMT_PREPARE,
                }
            except Exception:
                boundary = False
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

    def list_sessions(self, owner, workspace):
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
        return {"sessions": sessions}

    def activity(self, session):
        data = self.view(session)
        try:
            with _raw_access_errors(), self.connections.use_operation(
                session["owner"], session["target"].connection_id, TargetOperation.RAW_SESSION,
                self.postgres, expected=session["binding"],
            ) as authorized:
                resolved = authorized.connection
                if not matches_target(session["owner"], session["target"], resolved):
                    raise ApiProblem(409, "console_target_changed", "The PostgreSQL connection changed")
                data.update(self.postgres.console_activity(resolved, data["backendPid"],
                                                          started_before=datetime.fromisoformat(session["createdAt"])))
        except ApiProblem:
            self._invalidate(session)
            raise
        except PostgresGatewayError:
            data.update(monitoringAvailable=False, monitoringMessage="Database activity is temporarily unavailable")
        self._check_access(session)
        return data

    def ticket(self, session, body, direction, *, is_authorized=None, approved_sources=None):
        from pglast import parse_sql
        try:
            nodes = parse_sql(body.sql)
            command = nodes[0].stmt if len(nodes) == 1 else None
            valid = type(command).__name__ == "CopyStmt" and command.filename is None and bool(command.is_from) == (direction == "upload")
        except Exception:
            valid = False
        if not valid:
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
        if not ticket.get("revoked") and ticket.get("approvedSources") is not None:
            try:
                with _raw_access_errors():
                    check_retained_sources(self.connections, ticket["binding"], ticket["approvedSources"])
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
            self.claim(session, expected_revision)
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
    except PostgresGatewayError as error:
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


def build_raw_explain_sql(sql, analyze=False):
    statements = split(sql, with_parser=False)
    if len(statements) != 1:
        raise ApiProblem(422, "console_explain_single_statement", "Select one statement to explain")
    return "EXPLAIN (FORMAT JSON, VERBOSE, COSTS" + (", ANALYZE, BUFFERS" if analyze else "") + ") " + statements[0]


@router.post("/{session_id}/explain", status_code=201)
def explain_execution(workspace_id: str, session_id: str, body: ExplainCreate, request: Request, background_tasks: BackgroundTasks, principal: Principal = Depends(get_current_principal)) -> dict:
    """Explain one command in this exact session; ANALYZE executes with its current privileges."""
    sql_text = build_raw_explain_sql(body.sql, body.analyze)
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

    await anyio.to_thread.run_sync(manager.authorize_ticket, ticket)
    with session["signalLock"]:
        if ticket["status"] != "ready":
            raise ApiProblem(409, "console_copy_used", "COPY transfer has already started")
        manager.claim(session, ticket.get("expectedRevision"))
        ticket["status"] = "running"
    cursor = context = None
    entered = False
    dispatched = False

    def start_copy():
        nonlocal cursor, context, dispatched
        manager.prepare_policy(session, copy_policy(ticket), authorize)
        cursor = session["raw"].cursor()
        context = cursor.copy(ticket["sql"])
        authorize()
        dispatched = True
        return context.__enter__()

    def finish_copy():
        nonlocal entered
        authorize()
        entered = False
        context.__exit__(None, None, None)

    def write_chunk(chunk):
        authorize()
        copy.write(chunk)

    try:
        copy = await anyio.to_thread.run_sync(start_copy)
        entered = True
        async for chunk in request.stream():
            # Cancellation must wait for this worker before COPY cleanup/release.
            await anyio.to_thread.run_sync(write_chunk, chunk)
        await anyio.to_thread.run_sync(finish_copy)
    except BaseException as error:
        ticket.update(status="failed", errorMessage=str(error)[:2048] or "COPY upload interrupted")
        with anyio.CancelScope(shield=True):
            if entered:
                try:
                    await anyio.to_thread.run_sync(context.__exit__, type(error), error, error.__traceback__)
                except BaseException:
                    # The failed COPY must never leave its protocol attached to
                    # a connection that another request can reuse.
                    await anyio.to_thread.run_sync(session["raw"].close)
        if isinstance(error, ApiProblem):
            raise
        if isinstance(error, Exception):
            await anyio.to_thread.run_sync(manager.authorize_ticket, ticket)
            raise ApiProblem(422, "console_copy_failed", ticket["errorMessage"]) from error
        raise
    else:
        # The server accepted the upload. Never report a failed write or
        # expose a row count if access changed during COPY completion.
        ticket["status"] = "succeeded"
        result = manager.ticket_view(ticket)
        if ticket.get("isAuthorized"):
            try:
                await anyio.to_thread.run_sync(authorize)
            except (ApiProblem, ConsoleServiceError, MetadataStorageUnavailableError, PostgresConsoleCancelledError):
                return result
        return result | {"command": cursor.statusmessage, "transactionStatus": session["raw"].transaction_status}
    finally:
        with anyio.CancelScope(shield=True):
            try:
                if cursor is not None:
                    await anyio.to_thread.run_sync(cursor.close)
                if dispatched:
                    manager.track_pending(session, ticket["sql"], ticket["status"],
                                          private=ticket.get("approvedSources") is not None)
            finally:
                manager.release(session)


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
