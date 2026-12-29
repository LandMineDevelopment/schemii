"""Offline responses for migration recovery and SQL export."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.api.errors import install_api_error_handlers
from schemii.common.backends.design import DesignView, SchemiiDesignContent
from schemii.common.metadata.models import get_current_principal
from schemii.schemii.designs.models import SchemiiDesign
from schemii.schemii.designs.routes import router as design_router
from schemii.schemii.migrations.errors import migration_repository_conflict
from schemii.schemii.migrations.execution import MigrationExecutionCoordinator
from schemii.schemii.migrations.models import MigrationExecution
from schemii.schemii.migrations.repository import (
    ExecutionRecord,
    MigrationConflictError,
)
from schemii.schemii.migrations.routes import router as migration_router

WORKSPACE = "ws_" + "1" * 32


class MigrationResponses(TestCase):
    def setUp(self):
        app = FastAPI()
        install_api_error_handlers(app)
        app.include_router(migration_router)
        app.include_router(design_router)
        app.dependency_overrides[get_current_principal] = lambda: SimpleNamespace(
            user_id="owner"
        )
        self.services = app.state.services = Mock()
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_active_worker_reports_recovery_deadline_and_completed_receipt(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        deadline = now + timedelta(minutes=1)
        execution = MigrationExecution(
            id="mex_" + "2" * 32,
            plan_id="mpl_" + "3" * 32,
            workspace_id=WORKSPACE,
            revision=5,
            status="succeeded",
            completed_step_count=1,
            commit_outcome="committed",
            sync_status="pending",
            created_at=now,
            updated_at=now,
        )
        repository = Mock()
        record = ExecutionRecord(
            "owner",
            execution,
            "0" * 64,
            False,
            False,
            lease_owner="worker",
            lease_expires_at=deadline,
        )
        repository.get_execution.return_value = record
        coordinator = MigrationExecutionCoordinator(
            repository=repository,
            connection_access=Mock(),
            workspaces=Mock(),
            designs=Mock(),
            clock=lambda: now,
        )
        self.services.migrations.reconcile_execution = coordinator.reconcile
        path = f"/migration-executions/{execution.id}/reconciliation"
        response = self.client.post(path, json={"expectedExecutionRevision": 5})
        self.assertEqual(response.status_code, 409)
        error = response.json()["error"]
        self.assertEqual(error["code"], "migration_execution_lease_active")
        self.assertIs(error["retryable"], True)
        self.assertEqual(
            datetime.fromisoformat(error["details"]["recoveryAvailableAt"]), deadline
        )
        race = migration_repository_conflict(
            MigrationConflictError(error["code"], "worker active")
        )
        self.assertIs(race.retryable, True)

        completed = execution.model_copy(
            update={"revision": 6, "sync_status": "succeeded"}
        )
        repository.get_execution.return_value = replace(
            record,
            execution=completed,
            lease_owner=None,
            lease_expires_at=None,
        )
        response = self.client.post(path, json={"expectedExecutionRevision": 6})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), completed.model_dump(mode="json", by_alias=True)
        )
        repository.get_plan.assert_not_called()

    def test_export_names_the_destination_without_rewriting_view_sources(self):
        definition = "SELECT id FROM bookstore.authors"
        view = DesignView(
            id="view_" + "4" * 32, name="names", kind="view", definition=definition
        )
        self.services.designs.get.return_value = SchemiiDesign(
            workspace_id=WORKSPACE,
            revision=1,
            fingerprint="0" * 64,
            content=SchemiiDesignContent(views=[view]),
        )

        def export(namespace):
            self.services.workspaces.get.return_value.namespace = namespace
            response = self.client.post(
                f"/workspaces/{WORKSPACE}/design/exports",
                json={"expectedDesignRevision": 1},
            )
            self.assertEqual(response.status_code, 200)
            return response.json()["content"]

        sql = export("bookstore")
        self.assertIn('-- Destination schema "bookstore"', sql)
        self.assertIn('BEGIN;\n\nSET LOCAL search_path TO "bookstore", pg_temp;', sql)
        self.assertIn('CREATE VIEW "bookstore"."names"', sql)
        self.assertTrue(sql.endswith("COMMIT;\n"))
        self.assertIn(definition, sql)
        self.assertNotIn("search_path", export(None))
        quoted = export('weird"schema\nsecond line')
        self.assertIn('-- Destination schema "weird""schema\n-- second line"', quoted)
        self.assertIn('CREATE VIEW "weird""schema\nsecond line"."names"', quoted)
