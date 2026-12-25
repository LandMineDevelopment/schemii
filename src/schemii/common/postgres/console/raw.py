"""Untouched human SQL and authorized COPY on one process-owned PostgreSQL lease."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
import time

from pglast import parse_sql
from pglast.parser import ParseError
from psycopg import Cursor, Error, InterfaceError, OperationalError, generators, pq, sql

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.console import ConsoleStatementValidationError
from schemii.common.backends.errors import CommitUncertainError, ConsoleCancelledError, ConsoleQueryError, QueryError

from ..query_plans import query_authorities
from .execution import valid_copy
from .incremental import console_errors
from .lease import RetainedLease


COPY_DOWNLOAD_BATCH_BYTES = 64 * 1024
COPY_DOWNLOAD_BATCH_BLOCKS = 256


def _acknowledged_command(statement: str, result: dict) -> bool:
    """A terminal command or successful autocommit has a known outcome."""
    if result["errorMessage"] or len(result["results"]) != 1:
        return False
    command = result["results"][0]["command"].partition(" ")[0]
    if command == "COMMIT":
        return True
    if result["transactionStatus"] != "idle" or command in {"SHOW", "FETCH"}:
        return False
    if command not in {"SELECT", "EXPLAIN"}:
        return True
    # PostgreSQL tags a data-modifying WITH by its outer SELECT, and a
    # measured plan by EXPLAIN even when it actually executed a write.
    try:
        parsed, = parse_sql(statement)
    except (ParseError, ValueError):
        return False
    node = parsed.stmt
    if command == "EXPLAIN":
        if "analyze" not in query_authorities(statement):
            return False
        node = node.query
    if type(node).__name__ != "SelectStmt":
        return True
    return bool(node.intoClause or (node.withClause and any(
        type(item.ctequery).__name__ != "SelectStmt" for item in node.withClause.ctes
    )))


def _copy_download_batches(source, cancelled):
    """Send the first block promptly, then bound both bytes and native reads per batch."""
    buffer = bytearray()
    blocks = 0
    for index, block in enumerate(source):
        if cancelled.is_set():
            raise ConsoleCancelledError()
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


class RawSession(RetainedLease):
    def __init__(self, lease, session, *, autocommit: bool, row_limit: int, byte_limit: int):
        super().__init__(lease, session)
        self._row_limit = row_limit
        self._byte_limit = self._remaining = byte_limit
        with console_errors(0, lease.check_access):
            lease.set_autocommit(True)
            with lease.cursor() as cursor:
                lease.check_access()
                cursor.execute(
                    sql.SQL("SET search_path TO {}, public").format(sql.Identifier(self._namespace))
                )
                if not autocommit:
                    lease.check_access()
                    cursor.execute("BEGIN")

    @property
    def transaction_status(self) -> str:
        return self._lease.info.transaction_status.name.lower()

    def begin_operation(self) -> None:
        # Called only at product admission. A signal racing dispatch remains
        # sticky across every command until the next admitted operation.
        with self._dispatch_lock:
            if self._closed:
                raise QueryError()
            self._cancelled.clear()
            self._remaining = self._byte_limit

    def begin(self, *, session) -> dict:
        return self.execute("BEGIN", lambda _: None, session=session)

    def commit(self, *, session) -> dict:
        return self.execute("COMMIT", lambda _: None, session=session)

    def rollback(self) -> None:
        # Explicit cleanup remains available after revocation or cancellation.
        with self._lock, console_errors(0):
            self._lease.rollback()

    @contextmanager
    def _command(self, session):
        with self._using(session):
            try:
                yield
            except Error as error:
                if isinstance(error, (OperationalError, InterfaceError)) and not error.sqlstate:
                    self._release()
                    raise CommitUncertainError(migration=False) from None
                raise ConsoleQueryError(
                    error.diag.message_primary or "PostgreSQL rejected the command",
                    statement_index=0, sqlstate=error.sqlstate,
                ) from None

    def execute(
        self, statement: str, publish: Callable[[dict], None], *,
        session, notices: list[dict] | None = None,
    ) -> dict:
        """Send one script using single-row mode. Never expose driver diagnostics."""
        pending_notices: list[dict] = []

        def notice(diagnostic):
            if notices is not None and len(notices) + len(pending_notices) < 100:
                pending_notices.append({
                    "severity": diagnostic.severity,
                    "message": (diagnostic.message_primary or "")[:2048],
                })

        with self._command(session):
            self._lease.add_notice_handler(notice)
            try:
                result = self._execute(statement, publish, session)
            finally:
                self._lease.remove_notice_handler(notice)
            try:
                self._authorize(session)
                if query_authorities(statement) != ("read",):
                    session._scope.require_also(Op.EXPLAIN)
            except Exception:
                # A late stop or grant loss can forbid RETURNING and notices,
                # but cannot undo an acknowledged write. Keep its receipt.
                if not _acknowledged_command(statement, result):
                    raise
                receipt = result["results"][0]
                receipt.update(rows=[], columns=[], truncated=bool(receipt["columns"]))
                return result
            if notices is not None:
                notices.extend(pending_notices)
            return result

    def _execute(self, statement, publish, session):
        try:
            parsed = parse_sql(statement)
        except ParseError:
            parsed = ()
        if any(type(node.stmt).__name__ == "CopyStmt" and node.stmt.filename is None for node in parsed):
            return {"results": [], "errorMessage": "COPY STDIN/STDOUT requires Upload or Download COPY data; no commands in this run were executed.", "sqlstate": "0A000", "transactionStatus": self.transaction_status, "elapsedMs": 0}
        pg = self._lease.pgconn
        encoding = self._lease.info.encoding
        def decode(value):
            return value.decode(encoding, errors="replace") if value is not None else None

        result: dict = {"results": [], "errorMessage": None, "sqlstate": None}
        current: dict | None = None
        used = 0
        started = time.monotonic()
        self._lease.check_access()
        if query_authorities(statement) != ("read",):
            session._scope.require_also(Op.EXPLAIN)
        with self._dispatch_lock:
            self._check_cancelled(session)
            pg.send_query(statement.encode(encoding))
            pg.set_single_row_mode()
            self._lease.wait(generators.send(pg))
        while (response := self._lease.wait(generators.fetch(pg))) is not None:
            status = response.status
            if status in (pq.ExecStatus.SINGLE_TUPLE, pq.ExecStatus.TUPLES_OK, pq.ExecStatus.COMMAND_OK):
                if current is None:
                    current = {"columns": [{"name": decode(response.fname(i)), "dataType": f"oid:{response.ftype(i)}"}
                                           for i in range(response.nfields)], "rows": [], "rowCount": 0,
                               "command": "", "truncated": False}
                for index in range(response.ntuples):
                    current["rowCount"] += 1
                    values = [response.get_value(index, column) for column in range(response.nfields)]
                    size = 64 + sum(32 + len(value) if value is not None else 8 for value in values)
                    if len(current["rows"]) < self._row_limit and used + size <= self._remaining:
                        current["rows"].append([decode(value) for value in values])
                        used += size
                    else:
                        current["truncated"] = True
                if status != pq.ExecStatus.SINGLE_TUPLE:
                    current["command"] = decode(response.command_status) or "OK"
                    if not current["columns"]:
                        current["rowCount"] = response.command_tuples or 0
                    if len(result["results"]) < 1000:
                        result["results"].append(current)
                    else:
                        result["resultsTruncated"] = True
                    current = None
                    publish({"completedStatements": len(result["results"]),
                             "elapsedMs": round((time.monotonic() - started) * 1000)})
            elif status == pq.ExecStatus.COPY_IN:
                self._lease.wait(generators.copy_end(pg, b"Use the console COPY upload endpoint for COPY FROM STDIN"))
                result.update(errorMessage="COPY FROM STDIN needs an upload. Use Upload COPY data.", sqlstate="57014")
            elif status == pq.ExecStatus.COPY_OUT:
                # Release COPY mode without retaining output. Download endpoint streams it.
                while not isinstance(self._lease.wait(generators.copy_from(pg)), pq.PGresult):
                    pass
                result.update(errorMessage="COPY TO STDOUT needs a download. Use Download COPY data.", sqlstate="0A000")
            elif status == pq.ExecStatus.FATAL_ERROR:
                result.update(errorMessage=decode(response.error_field(pq.DiagnosticField.MESSAGE_PRIMARY)) or "PostgreSQL rejected the command",
                              sqlstate=decode(response.error_field(pq.DiagnosticField.SQLSTATE)))
            elif status == pq.ExecStatus.BAD_RESPONSE:
                result.update(errorMessage=decode(response.error_message), sqlstate=None)
        result.update(transactionStatus=self.transaction_status,
                      elapsedMs=round((time.monotonic() - started) * 1000))
        self._remaining -= used
        return result

    def _copy_check(self, session, operation):
        session._scope.require_also(operation)
        self._check_cancelled(session)

    @contextmanager
    def _copy(self, statement, session, operation):
        direction = "upload" if operation is Op.BULK_IMPORT else "download"
        if not valid_copy(statement, direction):
            raise ConsoleStatementValidationError(
                "console_copy_direction",
                "Enter exactly one COPY FROM STDIN command for upload or COPY TO STDOUT command for download",
                0,
            )
        with self._command(session):
            self._copy_check(session, operation)
            with _RawDispatchCursor(self, session, operation) as cursor:
                result: dict[str, str | None] = {}
                with cursor.copy(statement) as copy:
                    yield result, copy
                result.update(command=cursor.statusmessage, transactionStatus=self.transaction_status)

    def copy_upload(self, statement: str, chunks: Iterable[bytes], *, session) -> dict:
        with self._copy(statement, session, Op.BULK_IMPORT) as (result, copy):
            for chunk in chunks:
                self._copy_check(session, Op.BULK_IMPORT)
                copy.write(chunk)
            # The final client read may have blocked. Authorize COPY completion,
            # including autocommit, separately from accepting the last chunk.
            self._copy_check(session, Op.BULK_IMPORT)
        return result

    def copy_download(self, statement: str, *, session) -> Iterator[bytes]:
        with self._copy(statement, session, Op.CSV_EXPORT) as (_, copy):
            for chunk in _copy_download_batches(copy, self._cancelled):
                self._copy_check(session, Op.CSV_EXPORT)
                yield bytes(chunk)
                self._copy_check(session, Op.CSV_EXPORT)


class _RawDispatchCursor(Cursor):
    """Fence the driver's actual COPY dispatch against the same cancellation gate."""

    def __init__(self, raw, session, operation):
        self._raw = raw
        self._session = session
        self._operation = operation
        super().__init__(raw._lease)

    def _execute_send(self, query, *, force_extended=False, binary=None):
        # Keep the gate only through libpq dispatch. Metadata checks and the
        # wait for PostgreSQL's COPY response must never block an owner signal.
        self._raw._copy_check(self._session, self._operation)
        with self._raw._dispatch_lock:
            self._raw._check_cancelled(self._session)
            super()._execute_send(query, force_extended=force_extended, binary=binary)
            self.connection.wait(generators.send(self.connection.pgconn))
