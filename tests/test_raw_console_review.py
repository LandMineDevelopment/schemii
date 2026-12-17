"""Regression checks for raw COPY ownership and release on interrupted downloads."""
from builtins import ExceptionGroup
import threading

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.schemii.console.raw_session import SqlCreate
from tests.test_raw_console import policy_fixture


class CopySource:
    transaction_status = "idle"

    def __init__(self, error=None):
        self.error = error
        self.closed_streams = 0
        self.closed = False
        self.executed = []

    def execute(self, sql, publish):
        self.executed.append(sql)
        if sql == "BEGIN":
            self.transaction_status = "intrans"
        return {"results": [], "errorMessage": None, "sqlstate": None}

    def copy_download(self, sql):
        try:
            if self.error:
                raise self.error
            yield b"first row\n"
            yield b"second row\n"
        finally:
            self.closed_streams += 1

    def cancel(self):
        pass

    def close(self):
        self.closed = True

    def begin_operation(self):
        pass


def copy_fixture(error=None):
    manager, session = policy_fixture()
    session["raw"] = CopySource(error)
    ticket = {
        "id": "cpy_test", "sql": "COPY (SELECT 1) TO STDOUT",
        "direction": "download", "status": "ready", "errorMessage": None,
        "commitMode": "manual",
    }
    return manager, session, ticket


def test_copy_response_closed_before_first_byte_releases_session():
    manager, session, ticket = copy_fixture()
    stream = manager.download(session, ticket)
    stream.close()
    assert not session["operation"].locked()
    assert session["status"] == "open"
    assert ticket["status"] == "failed"
    assert ticket["errorMessage"]


def test_reserved_download_rechecks_profile_before_opening_copy():
    manager, session, ticket = copy_fixture()
    stream = manager.download(session, ticket)
    manager.connections.get().revision += 1
    with pytest.raises(ApiProblem, match="Connection changed"):
        next(stream)
    assert session["raw"].executed == [] and session["raw"].closed_streams == 0
    assert session["raw"].closed
    assert ticket["status"] == "failed" and not session["operation"].locked()


def test_copy_response_interrupted_between_chunks_closes_postgres_stream():
    manager, session, ticket = copy_fixture()
    stream = manager.download(session, ticket)
    assert next(stream) == b"first row\n"
    stream.close()
    assert session["raw"].closed_streams == 1
    assert not session["operation"].locked()
    assert ticket["status"] == "failed"


def test_copy_postgres_error_is_visible_and_releases_session():
    manager, session, ticket = copy_fixture(ValueError("permission denied for table private"))
    stream = manager.download(session, ticket)
    with pytest.raises(ValueError, match="permission denied"):
        next(stream)
    assert not session["operation"].locked()
    assert ticket["status"] == "failed"
    assert "permission denied" in ticket["errorMessage"]


@pytest.mark.parametrize(("sql", "direction"), [
    ("DELETE FROM events", "download"),
    ("COPY events FROM STDIN", "download"),
    ("COPY events TO STDOUT", "upload"),
    ("COPY events TO '/tmp/events.csv'", "download"),
    ("COPY events TO STDOUT; DELETE FROM events", "download"),
])
def test_copy_ticket_rejects_wrong_protocol_without_executing(sql, direction):
    manager, session, _ = copy_fixture()
    with pytest.raises(ApiProblem):
        manager.ticket(session, SqlCreate(sql=sql), direction)
    assert session["raw"].executed == []
    assert not session["operation"].locked()


def test_copy_response_disconnect_cancels_blocked_read_and_releases_session():
    import anyio
    from schemii.schemii.console.raw_session import CopyStreamingResponse

    started, cancelled = threading.Event(), threading.Event()
    manager, session, ticket = copy_fixture()

    def blocking_copy(sql):
        started.set()
        assert cancelled.wait(2), "disconnect did not cancel the PostgreSQL read"
        raise ValueError("canceling statement due to user request")
        yield b"unreachable"

    session["raw"].copy_download = blocking_copy
    session["raw"].cancel = cancelled.set
    response = CopyStreamingResponse(manager.download(session, ticket))

    async def run():
        async def receive():
            assert await anyio.to_thread.run_sync(started.wait, 2)
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        with pytest.raises(ExceptionGroup):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    anyio.run(run)
    assert cancelled.is_set()
    assert not session["operation"].locked()
    assert ticket["status"] == "failed"


@pytest.mark.parametrize("stop", ["cancel", "revoked", "approval"])
def test_stopped_upload_waits_for_write_and_aborts_protocol(monkeypatch, stop):
    import anyio
    from types import SimpleNamespace
    from schemii.schemii.console import raw_session

    started, proceed, finished = threading.Event(), threading.Event(), threading.Event()
    manager, session, ticket = copy_fixture()
    ticket.update(sql="COPY events FROM STDIN", direction="upload")
    session["tickets"][ticket["id"]] = ticket
    cleanups = []

    def approve():
        if stop == "approval" and finished.is_set():
            manager.cancel(session)
        return True

    ticket["isAuthorized"] = approve

    class Transfer:
        def __enter__(self):
            return self

        def write(self, chunk):
            started.set()
            assert proceed.wait(2)
            finished.set()

        def __exit__(self, *error):
            cleanups.append(("abort" if error[0] else "commit", finished.is_set()))

    class Cursor:
        statusmessage = "COPY 1"

        def copy(self, sql):
            return Transfer()

        def close(self):
            cleanups.append(("close", finished.is_set()))

    session["raw"].connection = SimpleNamespace(cursor=Cursor)
    session["raw"].cursor = Cursor
    monkeypatch.setattr(raw_session, "owned", lambda *args: session)
    monkeypatch.setattr(raw_session, "service", lambda request: manager)

    class Request:
        app = SimpleNamespace(state=SimpleNamespace(auth=SimpleNamespace(enabled=False)))

        async def stream(self):
            yield b"1\n"
            if stop == "revoked":
                manager.connections.get().revision += 1
            elif stop == "cancel":
                await anyio.sleep_forever()

    async def run():
        if stop != "cancel":
            proceed.set()
            message = "Connection changed" if stop == "revoked" else "cancelled"
            with pytest.raises(ApiProblem, match=message):
                await raw_session.upload_copy("ws", "session", ticket["id"], Request(), None)
            return
        async with anyio.create_task_group() as group:
            with anyio.CancelScope() as scope:
                async def cancel():
                    assert await anyio.to_thread.run_sync(started.wait, 2)
                    scope.cancel()
                    proceed.set()
                group.start_soon(cancel)
                await raw_session.upload_copy("ws", "session", ticket["id"], Request(), None)

    anyio.run(run)
    assert cleanups == [("abort", True), ("close", True)]
    assert ticket["status"] == "failed"
    assert not session["operation"].locked()
