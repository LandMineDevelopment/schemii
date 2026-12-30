"""Reviewed design copies through the registered PostgreSQL planner and a read-only fixture."""

from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.admin_config import AdminConfig
from schemii.common.api.errors import install_api_error_handlers
from schemii.common.backends import TargetOperation
from schemii.common.backends.design import SchemiiDesignContent
from schemii.common.backends.registry import BackendRegistry
from schemii.common.connections.models import PostgresConnectionCreate, PostgresConnectionUpdate
from schemii.common.connections.operations import TargetChangedError
from schemii.common.connections.service import ConnectionService, LockedConnection
from schemii.common.connections.store import InMemoryConnectionRepository, WriteCancelledError
from schemii.common.metadata.models import get_current_principal
from schemii.schemii.designs.identity import aligned_content, identities
from schemii.schemii.designs.models import DesignHistoryTransitionRequest, SchemiiDesignReplace
from schemii.schemii.designs.postgres_store import PostgresDesignRepository
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.migrations.models import MigrationPlanCreate
from schemii.schemii.migrations.reconciliation import publish_transfer
from schemii.schemii.migrations.repository import InMemoryMigrationRepository, PostgresMigrationRepository
from schemii.schemii.migrations.routes import router
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.migrations.transfer_models import TransferConfirm, TransferInputs, TransferRequest
from schemii.schemii.workspaces.models import WorkspaceCreateRecord, WorkspaceMetadataUpdate
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository
from testing.test_adoption_fence import CatalogLease, parse_statement

OWNER = "author"
COLUMN = "col_" + "1" * 32


def detached(name=COLUMN):
    return SchemiiDesignContent.model_validate(dict(
        tables=[dict(
            id="tbl_" + "2" * 32, name=name,
            columns=[dict(id=COLUMN, name="n", data_type="integer")],
            keys=[dict(id="key_" + "3" * 32, name="copy_pk", kind="primary", column_ids=[COLUMN])],
        )],
    ))


class Transfer(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.designs = InMemoryDesignRepository()
        self.workspaces = InMemoryWorkspaceRepository(designs=self.designs)
        self.repository = InMemoryMigrationRepository(self.designs)
        self.store = InMemoryConnectionRepository()
        self.profile = self.store.create(OWNER, PostgresConnectionCreate(
            name="Offline", host="example.invalid", database="library", username="role",
        ))
        stack = ExitStack()
        self.addCleanup(stack.close)
        registry = stack.enter_context(closing(BackendRegistry.from_config(AdminConfig())))
        connections = ConnectionService(self.store, (), backends=registry)
        self.auth = Mock(enabled=True)
        self.auth.store.observe_grants.return_value = None
        self.auth.capability_revision.return_value = 7
        connections.set_authority(self.auth)
        self.access = connections.for_product("schemii")
        self.service = self.new_service()
        self.lease = CatalogLease()
        with (
            self.access.use_operation(OWNER, self.profile.id, TargetOperation.MIGRATION_REVIEW) as target,
            target.adapter.session("books") as session,
        ):
            gateway = getattr(session, "_gateway")
            stack.enter_context(patch.object(type(gateway), "_connect", return_value=self.lease))
            workspace = self.service.create_import_workspace(
                OWNER, WorkspaceCreateRecord(connection_id=self.profile.id, database="library", namespace="books"),
                target.binding, session.inspect_catalog(),
            )
        self.dst = OWNER, workspace.id
        self.src = OWNER, self.workspaces.create(OWNER, WorkspaceCreateRecord(name="Draft")).id
        self.body = dict(expectedDesignRevision=0, targetWorkspaceId=self.dst[1],
                         expectedTargetWorkspaceRevision=1, expectedTargetDesignRevision=1)
        self.save(self.src, detached())

    def new_service(self):
        return MigrationService(
            repository=self.repository, designs=self.designs, workspaces=self.workspaces,
            connection_access=self.access, clock=lambda: self.now,
        )

    def save(self, key: tuple[str, str], content: SchemiiDesignContent):
        saved = self.designs.replace(*key, SchemiiDesignReplace(
            expected_design_revision=self.designs.get(*key).revision, content=content,
        ))
        self.body["expectedDesignRevision" if key == self.src else "expectedTargetDesignRevision"] = saved.revision

    def preview(self):
        return self.service.transfer_design(*self.src, TransferRequest.model_validate(self.body))

    def confirm(self, preview, **kwargs):
        body = self.body | dict(reviewDigest=preview.review_digest, expiresAt=preview.expires_at, confirmCopy=True)
        return self.service.transfer_design(*self.src, TransferConfirm.model_validate(body | kwargs))

    def rejected(self, preview, code, **changes):
        before = self.service.design_snapshot(*self.dst)
        with self.assertRaises(MigrationServiceError) as caught:
            self.confirm(preview, **changes)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.service.design_snapshot(*self.dst), before)
        self.assertFalse(self.repository._plans or self.repository._executions)

    def test_http_saved_union_reopens_and_undo_preserves_existing_work(self):
        current = self.designs.get(*self.dst).content
        current.tables[0].columns[0].default_expression = "'pending'"
        self.save(self.dst, current)
        baseline = self.repository.current_baseline(*self.dst)
        original = self.service.design_snapshot(*self.src)
        destination = self.service.design_snapshot(*self.dst)
        app = FastAPI()
        app.include_router(router)
        install_api_error_handlers(app)
        app.dependency_overrides[get_current_principal] = lambda: SimpleNamespace(user_id=OWNER)
        app.state.services = SimpleNamespace(migrations=self.service)
        path = f"/workspaces/{self.src[1]}/design-transfer/"
        with TestClient(app) as client:
            response = client.post(path + "preview", json=self.body)
            self.assertEqual(response.status_code, 200, response.text)
            preview = response.json()
            self.assertTrue(preview["canConfirm"], preview)
            self.assertTrue(preview["permissions"])
            self.assertEqual(preview["existingChanges"][0]["after"], "'pending'")
            self.assertEqual(preview["copyChanges"][0]["objectPath"], f"tables.{COLUMN}")
            self.assertTrue(any("CREATE TABLE" in step["sql"] for step in preview["steps"]))
            self.assertNotIn("id", preview)
            self.assertEqual(self.service.design_snapshot(*self.dst), destination)
            self.assertFalse(self.repository._plans or self.repository._executions)
            self.lease.on_lock.assert_not_called()
            receipt = self.body | {key: preview[key] for key in ("reviewDigest", "expiresAt")}
            for extra in ({}, {"confirmCopy": 1}, {"confirmCopy": True, "sql": "untrusted"}):
                self.assertEqual(client.post(path + "confirm", json=receipt | extra).status_code, 422)
            app.state.services.migrations = self.new_service()
            response = client.post(path + "confirm", json=receipt | dict(confirmCopy=True))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["workspaceId"], self.dst[1])
            self.assertEqual(response.json()["designRevision"], 3)
            self.assertEqual(client.post(path + "confirm", json=receipt | dict(confirmCopy=True)).status_code, 409)
        self.lease.on_lock.assert_called_once()
        self.lease.commit.assert_not_called()
        for sql, _, _ in self.lease.calls:
            self.assertIn(parse_statement(sql), {"TransactionStmt", "VariableSetStmt", "SelectStmt", "LockStmt"})
        self.assertFalse(self.repository._plans or self.repository._executions)
        self.assertEqual(self.service.design_snapshot(*self.src), original)
        self.assertIsNone(self.workspaces.get(*self.src).connection_id)
        self.assertEqual(self.repository.current_baseline(*self.dst), baseline)
        saved = self.service.design_snapshot(*self.dst)
        self.assertEqual(saved.layout.design_revision, 3)
        self.assertTrue(saved.history.can_undo)
        previous, copied = saved.design.content.tables
        self.assertEqual(previous, current.tables[0])
        self.assertEqual(copied.name, COLUMN)
        self.assertNotEqual(copied.columns[0].id, COLUMN)
        self.assertEqual(copied.keys[0].column_ids, [copied.columns[0].id])
        review = self.service.create_plan(*self.dst, MigrationPlanCreate(
            expected_workspace_revision=1, expected_design_revision=3,
        ))
        self.assertTrue(review.apply_capable)
        self.assertNotEqual(review.review_digest, preview["reviewDigest"])
        self.assertEqual([step.model_dump(by_alias=True) for step in review.steps], preview["steps"])
        undo = self.service.undo_design(*self.dst, DesignHistoryTransitionRequest(expected_design_revision=3))
        self.assertEqual(undo.design.content, destination.design.content)

    def test_identity_alignment_does_not_change_labels_or_expressions(self):
        source = detached()
        source.tables[0].columns[0].default_expression = COLUMN
        other = aligned_content(source, new_id=lambda key: key.split("_")[0] + "_" + "f" * 32)
        mapped = aligned_content(source, other)
        self.assertEqual(identities(mapped), identities(other))
        self.assertEqual(mapped.tables[0].name, COLUMN)
        self.assertEqual(mapped.tables[0].columns[0].default_expression, COLUMN)
        self.assertEqual(mapped.tables[0].keys[0].column_ids, [mapped.tables[0].columns[0].id])

    def test_identical_objects_are_shared_but_overlap_and_pending_deletes_are_blocked(self):
        union = detached()
        union.tables.append(self.designs.get(*self.dst).content.tables[0])
        self.save(self.src, union)
        preview = self.preview()
        self.assertTrue(preview.can_confirm, preview.blocking_differences)
        self.assertEqual(len(preview.copy_changes), 1)
        self.save(self.src, detached("items"))
        preview = self.preview()
        self.assertFalse(preview.can_confirm)
        self.assertIn("items", preview.blocking_differences[0].message)
        self.rejected(preview, "design_transfer_changed")
        self.save(self.src, detached())
        target = self.designs.get(*self.dst).content
        target.tables.clear()
        self.save(self.dst, target)
        preview = self.preview()
        self.assertFalse(preview.can_confirm)
        self.assertIn("deletions", preview.blocking_differences[0].message)
        self.assertTrue(preview.existing_changes)

    def test_incomplete_import_and_live_drift(self):
        rows = self.repository._baselines[self.dst]
        original = rows[0]
        rows[0] = replace(original, complete=False)
        self.assertFalse(self.preview().can_confirm)
        rows[0] = original
        self.lease.groups["columns"][0].update(default_expression="'external'", default_expression_bytes=10)
        preview = self.preview()
        self.assertEqual(preview.drift_status, "compatible")
        self.assertTrue(preview.external_changes)
        self.rejected(preview, "design_transfer_changed")
        edited = self.designs.get(*self.dst).content
        edited.tables[0].columns[0].default_expression = "'mine'"
        self.save(self.dst, edited)
        preview = self.preview()
        self.assertFalse(preview.can_confirm)
        self.assertEqual(preview.drift_status, "conflicting")
        self.assertTrue(preview.conflicts)

    def test_confirmation_actor_expiry_digest_grant_and_physical_identity(self):
        preview = self.preview()
        with self.assertRaises(MigrationServiceError) as denied:
            self.service.transfer_design("other", self.src[1], TransferRequest.model_validate(self.body))
        self.assertEqual(denied.exception.status, 404)
        self.rejected(preview, "copy_confirmation_required", confirmCopy=False)
        self.rejected(preview, "design_transfer_changed", reviewDigest="0" * 64)
        self.rejected(preview, "design_transfer_changed", expiresAt=preview.expires_at - timedelta(seconds=1))
        self.rejected(preview, "design_transfer_expired", expiresAt=self.now + timedelta(days=1))
        self.auth.capability_revision.return_value = 8
        self.rejected(preview, "design_transfer_changed")
        self.auth.capability_revision.return_value = 7
        self.lease.header["namespace_oid"] = "82"
        self.rejected(preview, "design_transfer_changed")
        self.lease.on_lock.assert_not_called()

    def test_lock_wait_rechecks_design_pair_and_workspace_revision(self):
        preview = self.preview()
        self.lease.on_lock.side_effect = lambda: self.save(self.src, detached("new_name"))
        self.rejected(preview, "design_transfer_changed")
        preview = self.preview()
        self.lease.on_lock.side_effect = lambda: self.workspaces.rename(
            *self.src, WorkspaceMetadataUpdate(name="Changed", expected_revision=1),
        )
        self.rejected(preview, "design_transfer_changed")
        preview = self.preview()
        changed = self.designs.get(*self.dst).content
        changed.tables[0].columns[0].default_expression = "'concurrent'"
        self.lease.on_lock.side_effect = lambda: self.save(self.dst, changed)
        with self.assertRaises(MigrationServiceError):
            self.confirm(preview)
        self.assertEqual(self.designs.get(*self.dst).content, changed)

    def test_failures_after_wait_restore_design_history_and_layout(self):
        preview = self.preview()
        self.lease.on_lock.side_effect = lambda: self.lease.header.update(namespace_oid="82")
        self.rejected(preview, "connection_changed")
        self.lease.header["namespace_oid"] = "73"
        column = self.lease.groups["columns"][0]
        self.lease.on_lock.side_effect = lambda: column.update(default_expression="'late'", default_expression_bytes=6)
        self.rejected(preview, "catalog_changed")
        column.pop("default_expression")
        column.pop("default_expression_bytes")
        self.lease.on_lock.side_effect = lambda: setattr(self.auth.capability_revision, "return_value", None)
        self.rejected(preview, "connection_not_found")
        self.auth.capability_revision.return_value = 7
        self.lease.on_lock.side_effect = lambda: setattr(self, "now", preview.expires_at)
        self.rejected(preview, "design_transfer_expired")

    def test_profile_changed_during_lock_wait(self):
        preview = self.preview()
        self.lease.on_lock.side_effect = lambda: self.store.update(
            OWNER, self.profile.id, PostgresConnectionUpdate(expected_revision=1, host="changed.invalid"),
        )
        self.rejected(preview, "connection_changed")

    def test_writer_reuses_its_own_pin_and_late_delivery_is_not_a_retry(self):
        preview = self.preview()
        pin = LockedConnection(object(), self.profile)
        original = self.access.use_operation

        @contextmanager
        def denied_after_commit(*args, **kwargs):
            with original(*args, **kwargs) as target:
                yield target
            raise TargetChangedError()

        def writer(*args):
            with patch.object(self.store, "get", side_effect=AssertionError("nested checkout")):
                args[-1](pin)
                self.assertIs(self.auth.capability_revision.call_args.kwargs["cursor"], pin.cursor)
            raise MigrationServiceError(409, "cancelled", "Cancelled")

        with patch("schemii.schemii.migrations.transfer.publish_transfer", writer):
            self.rejected(preview, "cancelled")
        with patch.object(self.access, "use_operation", denied_after_commit):
            with self.assertRaises(MigrationServiceError) as error:
                self.confirm(preview)
        self.assertEqual(error.exception.details, {"committed": True})
        self.assertEqual(self.designs.get(*self.dst).revision, 2)

    def test_portable_warnings_and_incomplete_destination_provenance_are_visible(self):
        source = self.workspaces._records[OWNER][self.src[1]]
        warnings = ["The original catalog import reported incomplete coverage."]
        warned = source.model_copy(update={"portable_warnings": warnings})
        self.workspaces._records[OWNER][self.src[1]] = warned
        preview = self.preview()
        self.assertEqual(preview.source_warnings, warnings)
        self.assertFalse(preview.can_confirm)
        self.workspaces._records[OWNER][self.src[1]] = source
        summary = self.workspaces._records[OWNER][self.dst[1]].import_summary
        assert summary is not None
        summary.complete = False
        self.assertFalse(self.preview().can_confirm)

    def test_late_baseline_change_and_cancelled_session_do_not_publish(self):
        preview = self.preview()
        rows = self.repository._baselines[self.dst]
        self.lease.on_lock.side_effect = lambda: rows.append(replace(rows[0], revision=2))
        with self.assertRaises(MigrationServiceError):
            self.confirm(preview)
        self.assertEqual(self.designs.get(*self.dst).revision, 1)
        self.lease.on_lock.side_effect = None
        preview = self.preview()
        body = TransferConfirm.model_validate(self.body | dict(
            reviewDigest=preview.review_digest, expiresAt=preview.expires_at, confirmCopy=True,
        ))
        before = self.service.design_snapshot(*self.dst)
        check = Mock(side_effect=[None, None, WriteCancelledError()])
        with self.assertRaises(MigrationServiceError) as failure:
            self.service.transfer_design(*self.src, body, check_session=check)
        self.assertEqual(failure.exception.code, "design_transfer_cancelled")
        self.assertEqual(self.service.design_snapshot(*self.dst), before)

    def test_durable_writer_rolls_back_a_late_refusal_on_the_only_checkout(self):
        baseline = self.repository.current_baseline(*self.dst)
        assert baseline is not None
        inputs = TransferInputs(
            self.workspaces.get(*self.src), self.designs.get(*self.src),
            self.workspaces.get(*self.dst), self.designs.get(*self.dst),
            baseline,
        )
        content = inputs.current.content.model_copy(deep=True)
        content.tables += detached().tables
        checkout = MagicMock()
        connection = checkout.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        nested = Mock(side_effect=AssertionError("nested metadata checkout"))
        workspaces = PostgresWorkspaceRepository(nested)
        designs = PostgresDesignRepository(nested)
        migrations = PostgresMigrationRepository(checkout)
        statements = []

        def execute(query, params):
            sql = " ".join(query.split())
            statements.append(sql)
            parse_statement(query)
            cursor.fetchall.return_value = []
            if "FROM schemii.workspaces WHERE" in sql and "ORDER BY id" in sql:
                cursor.fetchall.return_value = [{"id": w.id} for w in (inputs.source, inputs.target)]
            elif "FROM schemii.workspace_targets WHERE" in sql:
                cursor.fetchall.return_value = [{"workspace_id": inputs.target.id}]
            elif "SELECT revision, content, fingerprint" in sql:
                design = inputs.original if params[1] == inputs.source.id else inputs.current
                cursor.fetchone.return_value = design.model_dump()
            else:
                cursor.fetchone.return_value = dict(
                    active=False, workspace_exists=True, id=2, cursor_id=1, revision=1, objects=[],
                )

        def reject(locked):
            self.assertIs(locked.cursor, cursor)
            self.assertIn("UPDATE schemii.workspace_design_layouts", statements[-1])
            self.assertTrue(any("INSERT INTO schemii.workspace_design_history_entries" in sql for sql in statements))
            raise TargetChangedError()

        cursor.execute.side_effect = execute
        rows = [dict(w.model_dump(), connection_owner_id=w.connection_owner_id, database_name=w.database)
                for w in (inputs.source, inputs.target)]
        with (
            patch("schemii.schemii.migrations.reconciliation.lock_migration_target",
                  return_value=LockedConnection(cursor, self.profile)),
            patch.object(workspaces, "_select_workspace", side_effect=rows),
            patch.object(workspaces, "_workspace_import_summary", side_effect=[None, inputs.target.import_summary]),
            patch.object(migrations, "_baseline", return_value=inputs.baseline),
            self.assertRaises(TargetChangedError),
        ):
            publish_transfer(migrations, workspaces, designs, inputs, content, reject)
        checkout.assert_called_once()
        nested.assert_not_called()
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()
        self.assertFalse(any("baseline" in sql and not sql.startswith("SELECT") for sql in statements))
