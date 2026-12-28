"""Serving lifetime controls. Run with PYTHONPATH=src python testing/test_serving.py."""

import asyncio
import os
from contextlib import closing
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch

from fastapi.testclient import TestClient

from schemii.common.api.models import ApiErrorResponse
from schemii.common.api.routes import ReadinessResponse
from schemii.common.ai.credential_lifecycle import CredentialExpiryWorker
from schemii.common.metadata import serving
from schemii.common.metadata.config import MetadataConfig
from schemii.main import create_app
from schemii.schemer.admission import ReportAdmission
from schemii.schemii.migrations.execution import MigrationExecutionCoordinator
from schemii.common.tasks import join


class ServingTest(IsolatedAsyncioTestCase):
    async def test_not_ready_outside_lifespan(self):
        with closing(TestClient(create_app(), base_url="https://localhost")) as client:
            probe = client.get("/api/v1/readiness")
            self.assertEqual(probe.status_code, 503)
            status = ReadinessResponse.model_validate(probe.json())
            self.assertFalse(status.ready)
            self.assertEqual(status.reason, "starting")
            self.assertEqual(probe.headers["retry-after"], "1")
            response = client.get("/api/v1/session")
            self.assertEqual(response.status_code, 503)
            error = ApiErrorResponse.model_validate(response.json()).error
            self.assertEqual(error.code, "not_serving")
            self.assertTrue(error.retryable)
            self.assertEqual(error.request_id, response.headers["x-request-id"])

    env = dict(
        SCHEMII_STORAGE_MODE="memory",
        SCHEMII_DEPLOYMENT_MODE="local-development",
        SCHEMII_TARGET_EGRESS_MODE="internal-only",
        SCHEMII_ALLOWED_TARGET_HOSTS="localhost",
    )

    async def test_ownership_loss_during_startup_never_admits_migrations(self):
        app = create_app()

        async def delayed_sweep(worker):
            await asyncio.sleep(0.03)
            app.state.services.metadata.serving._deadline = 0

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(CredentialExpiryWorker, "start", delayed_sweep),
            patch.object(
                MigrationExecutionCoordinator, "claim_next", return_value=None
            ) as claim,
            self.assertRaisesRegex(RuntimeError, "Lost ownership during startup"),
        ):
            async with app.router.lifespan_context(app):
                self.fail("admitted a stale process")
        claim.assert_not_called()
        self.assertFalse(app.state.accepting)

    async def test_no_claims_during_slow_report_drain(self):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def drain(admission):
            waiting.set()
            await release.wait()

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(ReportAdmission, "close", drain),
        ):
            app = create_app()
            scope = app.router.lifespan_context(app)
            await scope.__aenter__()
            state = app.state
            worker = state.migration_worker
            closing_task = asyncio.create_task(scope.__aexit__(None, None, None))
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                self.assertTrue(state.bulk_jobs.closed)
                with patch.object(
                    state.services.migrations.execution_coordinator,
                    "claim_next",
                    return_value=None,
                ) as claim:
                    worker.notify()
                    await asyncio.sleep(0.04)
                    claim.assert_not_called()
            finally:
                release.set()
                await closing_task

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
                {"installed": False, "login": "metadata_login"},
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
