"""Check Stop through native claims, command outcomes and report delivery."""

import asyncio
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as ACTOR
from schemii.common.query_executions.commands import Commands, registered
from schemii.common.query_executions.control_http import QueryControlMiddleware


def controlled_request(commands, path):
    key = commands.reserve(ACTOR, "POST " + path)
    services = SimpleNamespace(console=SimpleNamespace(commands=commands))
    return key, dict(
        type="http",
        method="POST",
        path=path,
        headers=[(b"query-control", key.encode())],
        app=SimpleNamespace(state=SimpleNamespace(services=services)),
    )


class QueryControlTests(IsolatedAsyncioTestCase):
    async def test_disconnect_joins_and_retires_the_claim(self):
        started, release = Event(), Event()

        class HeldClaim(Commands):
            def claim(self, *args):
                live = super().claim(*args)
                started.set()
                assert release.wait(2)
                return live

        commands = HeldClaim()
        key, scope = controlled_request(commands, "/api/v1/schemer/query/stream")
        dispatched = []

        async def run(*args):
            dispatched.append(True)

        request = asyncio.create_task(QueryControlMiddleware(run)(scope, None, None))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            request.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertFalse(dispatched)
        self.assertEqual(commands.status(ACTOR, key), "confirmed")

    async def test_successful_sql_does_not_complete_an_interrupted_report(self):
        commands = Commands()
        key, scope = controlled_request(commands, "/api/v1/schemer/query/export")
        frames = []

        async def send(frame):
            frames.append(frame["type"])

        async def stream(scope, receive, deliver):
            registered(lambda: None, lambda: "succeeded", delivery=True)
            await deliver({"type": "http.response.start", "status": 200})
            await deliver({"type": "http.response.body", "body": b"id\n", "more_body": True})
            self.assertEqual(commands.status(ACTOR, key, stop=True), "requested")
            await deliver({"type": "http.response.body", "body": b"1\n"})

        with self.assertRaises(asyncio.CancelledError):
            await QueryControlMiddleware(stream)(scope, None, send)
        self.assertEqual(frames, ["http.response.start", "http.response.body"])
        self.assertEqual(commands.status(ACTOR, key), "confirmed")

    def test_successful_command_survives_late_stop(self):
        commands = Commands()
        key = commands.reserve(ACTOR, "POST /command")
        live = commands.claim(ACTOR, key, "POST /command")
        with live.listen():
            registered(lambda: None, lambda: "succeeded")
            self.assertEqual(commands.status(ACTOR, key, stop=True), "requested")
        live.finish()
        self.assertEqual(commands.status(ACTOR, key), "completed")
