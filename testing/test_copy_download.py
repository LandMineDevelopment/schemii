"""Offline COPY response and session cleanup regressions. Run with PYTHONPATH=src."""

import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import anyio

from schemii.common.backends.errors import ConsoleCancelledError
from schemii.schemii.console.raw_session import (
    RawSessionService,
    SqlCreate,
    download_copy_direct,
)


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
