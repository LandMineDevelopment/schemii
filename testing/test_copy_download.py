"""Offline COPY response and session cleanup regressions. Run with PYTHONPATH=src."""

import asyncio
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import anyio

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.errors import ConsoleCancelledError, CommitUncertainError
from schemii.common.connections.handoff import Intent
from schemii.common.metadata.membership import MembershipLost
from schemii.common.query_executions.commands import Commands
from schemii.product_placement import resolve
from schemii.schemii.console.copy_upload import transfer
from schemii.schemii.console.raw_session import (
    RawSessionService,
    SqlCreate,
    download_copy_direct,
)


class SessionPlacementTest(unittest.TestCase):
    def test_retired_and_blocked_sessions_are_distinct(self):
        cursor = Mock()
        for action in ("view", "close"):
            request = Intent("retained.session." + action, "raw_session", "workspace")
            cursor.fetchone.return_value = None
            with self.assertRaises(ApiProblem) as expired:
                resolve(Mock(), cursor, "actor", None, request)
            self.assertEqual(expired.exception.status_code, 410)
            cursor.fetchone.return_value = {"blocked": True}
            with self.assertRaises(MembershipLost):
                resolve(Mock(), cursor, "actor", None, request)


class CopyDownloadTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = RawSessionService(None, None)
        for method, value in [
            ("_check_access", None),
            ("scoped", nullcontext()),
            ("prepare_policy", None),
        ]:
            replacement = patch.object(self.manager, method, return_value=value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.raw = Mock(transaction_status="idle")
        self.ticket = dict(
            id="copy",
            sql="COPY demo TO STDOUT",
            commitMode="manual",
            direction="download",
            status="ready",
            errorMessage=None,
        )
        self.session = dict(
            status="open",
            revision=1,
            signalLock=threading.RLock(),
            operation=threading.Lock(),
            raw=self.raw,
            tickets={"copy": self.ticket},
        )

    def assert_released(self):
        self.assertEqual(self.session["status"], "open")
        self.assertFalse(self.session["operation"].locked())
        self.assertEqual(self.session["revision"], 3)

    async def stream(self, stop_at=None):
        messages = []
        request = Mock(headers={"X-Schemii-Copy-Receipt": "required"})
        request.app.state.auth.enabled = False
        request.app.state.raw_console = self.manager
        body = SqlCreate(sql=self.ticket["sql"])
        with (
            patch.object(self.manager, "get", return_value=self.session),
            patch.object(
                self.manager,
                "ticket",
                return_value=self.manager.ticket_view(self.ticket),
            ),
        ):
            response = download_copy_direct(
                "work", "session", body, request, Mock(user_id="owner")
            )

        def source(*args, **kwargs):
            yield b"first"
            if stop_at == "read":
                self.manager.cancel(self.session)
                raise ConsoleCancelledError()
            yield b"second"

        async def send(message):
            messages.append(message)
            if stop_at == "dispatch" and message["type"] == "http.response.start":
                self.manager.cancel(self.session)
            if stop_at == "chunk" and message.get("body") == b"first":
                self.manager.cancel(self.session)

        self.raw.copy_download.side_effect = source
        self.assertEqual(response.headers["X-Schemii-Copy-Ticket"], "copy")
        await response({"type": "http"}, anyio.sleep_forever, send)
        self.assertFalse(messages[-1]["more_body"])
        self.assert_released()
        return b"".join(frame.get("body", b"") for frame in messages)

    async def test_stop_before_dispatch(self):
        self.assertEqual(await self.stream("dispatch"), b"")
        self.raw.copy_download.assert_not_called()
        self.assertEqual(self.ticket["status"], "failed")

    async def test_stop_after_first_chunk(self):
        self.assertEqual(await self.stream("chunk"), b"first")
        self.assertEqual(self.ticket["status"], "failed")

    async def test_stop_during_native_read(self):
        self.assertEqual(await self.stream("read"), b"first")
        self.assertEqual(self.ticket["status"], "failed")
        self.raw.cancel.assert_called_once_with()

    def test_previous_stop_does_not_follow_a_reused_session(self):
        self.manager.claim(self.session)
        self.session["currentExecutionId"] = "old"
        revision = self.session["revision"]
        self.manager.release(self.session)
        self.manager.claim(self.session)
        self.session["currentExecutionId"] = "next"
        self.assertFalse(self.manager.cancel(self.session, execution="old"))
        self.assertFalse(self.manager.cancel(self.session, revision=revision))
        self.raw.cancel.assert_not_called()
        self.assertFalse(self.session["cancelled"].is_set())
        self.assertTrue(self.manager.cancel(self.session, execution="next"))
        self.raw.cancel.assert_called_once()
        self.assertEqual(self.ticket["status"], "ready")
        self.manager.release(self.session)

    async def test_blocked_upload_joins_after_stop(self):
        waiting, joined = asyncio.Event(), asyncio.Event()

        async def chunks():
            try:
                waiting.set()
                await asyncio.Future()
                yield b"never"
            finally:
                joined.set()

        self.raw.copy_upload.side_effect = lambda _, data, **kw: next(data)
        self.ticket.update(direction="upload")
        request = Mock(stream=chunks)
        controls = Commands()
        key = controls.reserve("actor", "upload")
        live = controls.claim("actor", key, "upload")
        with live.listen():
            task = asyncio.create_task(
                transfer(
                    self.manager,
                    self.session,
                    self.ticket,
                    request,
                    None,
                    None,
                    nullcontext,
                )
            )
            await asyncio.wait_for(waiting.wait(), 1)
            self.assertEqual(controls.status("actor", key, stop=True), "requested")
            with self.assertRaises(ApiProblem) as failure:
                await asyncio.wait_for(task, 1)
            self.assertEqual(failure.exception.status_code, 409)
            self.assertTrue(joined.is_set())
        live.finish()
        self.assertEqual(controls.status("actor", key), "confirmed")
        self.assert_released()

    async def test_late_stop_cannot_overwrite_a_write_outcome(self):
        controls = Commands()
        for state in ("completed", "unconfirmed"):
            self.ticket.update(status="ready", direction="upload")
            key = controls.reserve("actor", "upload")
            live = controls.claim("actor", key, "upload")

            def accepted(*args, **kwargs):
                controls.status("actor", key, stop=True)
                if state == "unconfirmed":
                    raise CommitUncertainError(migration=False)
                return {"command": "COPY 1"}

            self.raw.copy_upload.side_effect = accepted
            with live.listen():
                result = transfer(
                    self.manager,
                    self.session,
                    self.ticket,
                    Mock(),
                    None,
                    None,
                    nullcontext,
                )
                if state == "unconfirmed":
                    with self.assertRaises(ApiProblem) as error:
                        await result
                    self.assertEqual(error.exception.status_code, 502)
                else:
                    self.assertEqual((await result)["status"], "succeeded")
            live.finish()
            self.assertEqual(controls.status("actor", key), state)

    async def test_success(self):
        self.assertEqual(await self.stream(), b"firstsecond")
        self.assertEqual(self.ticket["status"], "succeeded")
        self.raw.cancel.assert_not_called()

    def test_unverified_client_must_not_see_normal_eof(self):
        transfer = self.manager.download(self.session, self.ticket)
        self.assertNotIn("X-Schemii-Copy-Ticket", transfer.response().headers)
        self.raw.copy_download.return_value = (chunk for chunk in [b"partial"])
        self.assertEqual(next(transfer), b"partial")
        self.manager.cancel(self.session)
        with self.assertRaises(ConsoleCancelledError):
            next(transfer)
        self.assert_released()

    def test_unexpected_error_during_stop_propagates(self):
        transfer = self.manager.download(self.session, self.ticket, verify_receipt=True)

        def failure(*args, **kwargs):
            self.manager.cancel(self.session)
            raise RuntimeError("unexpected failure")

        self.raw.copy_download.side_effect = failure
        with self.assertRaisesRegex(RuntimeError, "unexpected failure"):
            next(transfer)
        self.assert_released()
        self.assertEqual(self.ticket["status"], "failed")


if __name__ == "__main__":
    unittest.main()
