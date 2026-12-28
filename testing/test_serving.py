"""Serving lifetime controls. Run with PYTHONPATH=src python testing/test_serving.py."""

import asyncio
from contextlib import closing
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch

from fastapi.testclient import TestClient

from schemii.common.metadata import serving
from schemii.common.metadata.config import MetadataConfig
from schemii.main import create_app
from schemii.common.tasks import join


class ServingTest(IsolatedAsyncioTestCase):
    async def test_not_ready_outside_lifespan(self):
        with closing(TestClient(create_app(), base_url="https://localhost")) as client:
            self.assertEqual(client.get("/api/v1/readiness").status_code, 503)

    async def test_lost_owner_stops_lifetime_before_releasing_session(self):
        owner = serving.ServingOwner(MetadataConfig("unused", "/unused", "/unused"))
        with (
            patch.object(serving, "MetadataConnectionFactory") as factory,
            patch.object(serving, "MetadataMigrator"),
            patch.object(serving, "packaged_migrations"),
            patch.object(serving, "_PROBE_SECONDS", 0.001),
        ):
            session = factory.return_value.return_value
            session.execute.return_value.fetchone.side_effect = [
                {"admitted": True},
                {"owned": True},
                {"owned": False},
            ]
            with self.assertRaisesRegex(RuntimeError, "Lost metadata serving"):
                async with owner.admit(()):
                    self.assertTrue(owner.live)
                    try:
                        await asyncio.sleep(1)
                        self.fail("lost ownership did not stop the server")
                    finally:
                        self.assertFalse(owner.live)
                        session.close.assert_not_called()
            session.close.assert_called_once()

    async def test_cancelled_startup_joins_unfinished_work(self):
        done = asyncio.Event()
        work = asyncio.create_task(done.wait())
        lifetime = asyncio.create_task(join(work))
        await asyncio.sleep(0)
        lifetime.cancel()
        await asyncio.sleep(0)
        self.assertFalse(lifetime.done())
        done.set()
        with self.assertRaises(asyncio.CancelledError):
            await lifetime
        self.assertTrue(work.result())


if __name__ == "__main__":
    main()
