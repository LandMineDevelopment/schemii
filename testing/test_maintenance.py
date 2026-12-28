"""Focused owner lifetime checks. PostgreSQL takeover runs in --owners N --controls."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as State
import unittest

from schemii.maintenance import maintain
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.migrations.execution import MigrationExecutionCoordinator
from schemii.schemii.migrations.repository import ExecutionRecord
from schemii.schemii.migrations.worker import MigrationExecutionWorker


class MaintenanceLifetime(unittest.IsolatedAsyncioTestCase):
    async def test_start_and_drain(self):
        for clustered in (False, True):
            with self.subTest(clustered=clustered):
                calls = []
                stale = State(accepting=True, live=True)
                worker = MigrationExecutionWorker(
                    State(
                        lease_ttl=timedelta(minutes=2),
                        claim_next=lambda _: calls.append("claim"),
                    ),
                    can_claim=lambda: True,
                )

                async def raw(stop):
                    await stop.wait()
                    calls.append("joined")

                chats = State(turns=State(permits=clustered), maintain=lambda: None)
                services = State(
                    metadata=State(
                        member=stale if clustered else None,
                        serving=stale,
                        lanes=State(ordinary=None),
                        ai_credentials=State(
                            expire_inactive=lambda: calls.append("expire"),
                            maintain=None,
                        ),
                    ),
                    admin_config=State(
                        ai=State(credential_expiration_enabled=True),
                        console_results=State(result_ttl_seconds=10),
                    ),
                    console=State(prune=lambda: None),
                    migrations=State(set_execution_waker=calls.append),
                )
                state = State(
                    services=services,
                    migration_worker=worker,
                    raw_console=State(maintain=raw),
                    snapshot_reads=State(prune=lambda: None),
                    ai_model_catalog=None,
                    schemoo_ai=State(store=chats, maintain=lambda: None),
                    schemer_ai=State(store=chats, maintain=lambda: None),
                    ai_service=State(repository=chats),
                    pi_client=State(reap=lambda: None),
                )
                async with maintain(State(state=state)):
                    self.assertEqual(calls.count("expire"), int(not clustered))
                    names = {task.get_name() for task in asyncio.all_tasks()}
                    self.assertIn("owner-cleanup", names)
                    self.assertEqual("fleet-maintenance" in names, clustered)
                    self.assertEqual("pi-controls" in names, clustered)
                    stale.accepting = False
                    if clustered:
                        self.assertFalse(await worker.run_once())
                        self.assertNotIn("claim", calls)
                self.assertIn("joined", calls)
                self.assertIsNone(calls[-1])
                self.assertFalse(
                    names.intersection(
                        {"owner-cleanup", "pi-controls", "fleet-maintenance"}
                    )
                    & {task.get_name() for task in asyncio.all_tasks()}
                )

    async def test_database_clock_wins_over_a_fast_reconciler(self):
        now = datetime.now(timezone.utc)
        active = ExecutionRecord(
            "owner",
            State(revision=2),
            "digest",
            False,
            False,
            lease_owner="worker",
            lease_observed_at=now,
            lease_expires_at=now + timedelta(seconds=30),
        )
        coordinator = MigrationExecutionCoordinator(
            repository=State(get_execution=lambda *_: active),
            connection_access=None,
            workspaces=None,
            designs=None,
            clock=lambda: now + timedelta(days=1),
        )
        with self.assertRaises(MigrationServiceError) as rejected:
            coordinator.reconcile(
                "owner", "execution", State(expected_execution_revision=2)
            )
        self.assertEqual(rejected.exception.code, "migration_execution_lease_active")
