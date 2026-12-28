"""Cancellation while the native claim is in flight, before HTTP dispatch."""

import asyncio
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as ACTOR
from schemii.common.query_executions.commands import Commands
from schemii.common.query_executions.control_http import QueryControlMiddleware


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
        path = "/api/v1/schemer/query/stream"
        key = commands.reserve(ACTOR, "POST " + path)
        services = SimpleNamespace(console=SimpleNamespace(commands=commands))
        scope = dict(
            type="http",
            method="POST",
            path=path,
            headers=[(b"query-control", key.encode())],
            app=SimpleNamespace(state=SimpleNamespace(services=services)),
        )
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
