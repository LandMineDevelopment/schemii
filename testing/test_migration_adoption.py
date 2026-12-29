"""Offline adoption through the real review, HTTP contracts and memory checkpoint."""

import hashlib
import json
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.api.errors import install_api_error_handlers
from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.backends.ddl import DDLPlan, MigrationStep, MigrationWarning
from schemii.common.connections.operations import (
    AuthorizedTarget, GrantLifetime, TargetBinding, TargetChangedError, TargetPermissions,
)
from schemii.common.connections.service import ConnectionService, LockedConnection
from schemii.common.connections.store import ConnectionNotFoundError, InMemoryConnectionRepository
from schemii.common.metadata.models import get_current_principal
from schemii.schemii.designs.models import SchemiiDesignReplace
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.migrations.models import (
    MigrationAdoptionRequest, MigrationDriftResolutionRequest, MigrationExecution,
    MigrationExecutionCreate, MigrationPlanCreate,
)
from schemii.schemii.migrations.repository import (
    ExecutionRecord, InMemoryMigrationRepository, MigrationStorageUnavailableError,
    PostgresMigrationRepository,
)
from schemii.schemii.migrations.review import require_review
from schemii.schemii.migrations.routes import router
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.workspaces.models import WorkspaceCreateRecord, WorkspaceMetadataUpdate
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository
from testing.test_import_fidelity import DIALECT, catalog


OWNER = "owner"
PROFILE = "pg_" + "1" * 32
IDENTITY = TargetIdentity(TargetResource("postgresql", ("localhost", 5432, "library")), OWNER, PROFILE, 1, "role")
BINDING = TargetBinding(OWNER, "schemii", IDENTITY)


def source(default=None, *, nullable=True):
    document = json.loads(DIALECT.dump_schema(catalog(17)))
    document["tables"][0]["columns"][0].update(default_expression=default, nullable=nullable)
    facts = {k: v for k, v in document.items() if k not in {"captured_at", "fingerprint"}}
    document["fingerprint"] = hashlib.sha256(
        json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return DIALECT.load_schema(json.dumps(document)).model_copy(update={"identity": IDENTITY})


class ReviewSession:
    steps = ()
    blockers = ()

    def __init__(self, live):
        self.live = live
        self.physical = {"database_oid": "42", "namespace_oid": "73"}

    def inspect_catalog(self):
        return self.live

    def plan_ddl(self, request):
        return DDLPlan(
            binding=BINDING, target_identity=self.physical.copy(), namespace="books",
            catalog_fingerprint=self.live.fingerprint, live=request.live, desired=request.desired,
            steps=self.steps, conversions=(), rebuilds=(), required_empty_tables=(),
            rebuild_table_ids=(), blockers=self.blockers,
        )

    def apply_ddl(self, *args):
        raise AssertionError("An adoption must never dispatch DDL")

    def transaction_status(self, *args):
        raise AssertionError("An adoption must never create a target receipt")


class AdoptionSession(ReviewSession):
    @contextmanager
    def lock_adoption(self, ddl):
        self.wait()
        self.locked = True

        def inspect():
            assert self.locked
            self.after_wait()
            if self.physical != ddl.target_identity:
                raise TargetChangedError()
            return self.live

        try:
            yield inspect
        finally:
            self.locked = False


class Adoption(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.designs = InMemoryDesignRepository()
        self.workspaces = InMemoryWorkspaceRepository(designs=self.designs)
        self.repository = InMemoryMigrationRepository(self.designs)
        self.grant = TargetPermissions(role_id="author", grant_revision=5)
        self.session = AdoptionSession(source("7"))
        self.session.wait = Mock()
        self.session.after_wait = Mock()
        self.access = Mock()
        self.access.check_operation.return_value = BINDING
        self.access.check_permissions.side_effect = lambda *a, **kw: (BINDING, self.grant)
        adapter = SimpleNamespace(database="library", session=lambda name: nullcontext(self.session))
        self.access.use_operation.side_effect = lambda owner, key, op, **kw: nullcontext(
            AuthorizedTarget(BINDING, op, adapter, self.grant)
        )
        self.service = MigrationService(
            repository=self.repository, designs=self.designs, workspaces=self.workspaces,
            connection_access=self.access, clock=lambda: self.now,
        )
        self.workspace = self.service.create_import_workspace(
            OWNER, WorkspaceCreateRecord(connection_id=PROFILE, database="library", namespace="books"),
            BINDING, source(),
        )
        self.key = OWNER, self.workspace.id

    def plan(self):
        return self.service.create_plan(*self.key, MigrationPlanCreate(
            expected_workspace_revision=self.workspace.revision,
            expected_design_revision=self.designs.get(*self.key).revision,
        ))

    def adopt(self, plan, **changes):
        body = dict(expected_design_revision=plan.design_revision, review_digest=plan.review_digest,
                    confirm_external_changes=True)
        return self.service.resolve_drift(OWNER, plan.id, MigrationAdoptionRequest(**(body | changes)))

    def rejected(self, plan, code, **changes):
        before = self.service.design_snapshot(*self.key)
        with self.assertRaises(MigrationServiceError) as error:
            self.adopt(plan, **changes)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(self.service.design_snapshot(*self.key), before)
        self.assertEqual(self.repository.get_plan(OWNER, plan.id).plan.status, "reviewable")

    def save(self, content):
        self.designs.replace(*self.key, SchemiiDesignReplace(expected_design_revision=1, content=content))

    def client(self):
        app = FastAPI()
        install_api_error_handlers(app)
        app.include_router(router)
        app.dependency_overrides[get_current_principal] = lambda: SimpleNamespace(user_id=OWNER)
        app.state.services = SimpleNamespace(migrations=self.service)
        return TestClient(app)

    def test_http_acknowledges_only_this_review_and_reopens_a_noop(self):
        plan = self.plan()
        self.assertFalse(plan.apply_capable)
        self.assertEqual(plan.adoption.database, "library")
        self.assertEqual(plan.adoption.namespace, "books")
        self.assertEqual(plan.adoption.design_changes, plan.adoption.baseline_changes)
        change, = plan.adoption.design_changes
        self.assertEqual((change.object_path, change.before, change.after),
                         ("tables.items.columns.label.defaultExpression", None, "7"))
        path = f"/migration-plans/{plan.id}"
        payload = dict(reviewDigest=plan.review_digest, expectedDesignRevision=1)
        with self.client() as client:
            for extra in ({}, {"confirmExternalChanges": 1}, {"confirmExternalChanges": True, "sql": "ignored"}):
                self.assertEqual(client.post(path + "/adoptions", json=payload | extra).status_code, 422)
            self.session.wait.assert_not_called()
            result = client.post(path + "/adoptions", json=payload | dict(confirmExternalChanges=True))
            self.assertEqual(result.status_code, 201, result.text)
            saved = result.json()
            self.assertEqual((saved["designRevision"], saved["baselineRevision"]), (2, 2))
            self.assertIsNone(client.get(path).json()["adoption"])
        self.assertFalse(self.session.locked)
        self.assertEqual(self.repository.list_executions(*self.key, 10), [])
        self.assertTrue(all(call.args[2] == TargetOperation.MIGRATION_REVIEW for call in self.access.use_operation.call_args_list))
        snapshot = self.service.design_snapshot(*self.key)
        self.assertEqual(snapshot.design.content.tables[0].columns[0].default_expression, "7")
        self.assertEqual(snapshot.history.baseline.fingerprint, snapshot.design.fingerprint)
        self.assertTrue(snapshot.history.can_undo)
        self.assertEqual(snapshot.layout.design_revision, 2)
        self.assertEqual(self.plan().drift_status, "none")
        with self.assertRaises(MigrationServiceError):
            self.adopt(plan)

    def test_revocation_on_exit_acknowledges_the_commit_without_disclosing_saved_facts(self):
        self.check_denied_delivery(ConnectionNotFoundError())

    def test_changed_profile_on_exit_acknowledges_the_commit_without_disclosing_saved_facts(self):
        self.check_denied_delivery(TargetChangedError())

    def check_denied_delivery(self, denial):
        plan = self.plan()
        admit = self.access.use_operation.side_effect

        @contextmanager
        def revoked(*args, **kwargs):
            with admit(*args, **kwargs) as target:
                yield target
            self.assertEqual(self.repository.get_plan(OWNER, plan.id).plan.status, "resolved")
            raise denial

        self.access.use_operation.side_effect = revoked
        payload = dict(reviewDigest=plan.review_digest, expectedDesignRevision=1, confirmExternalChanges=True)
        with self.client() as client:
            result = client.post(f"/migration-plans/{plan.id}/adoptions", json=payload)
        self.assertEqual(result.status_code, 409)
        error = result.json()["error"]
        self.assertEqual(error["code"], "migration_adoption_committed_reload_required")
        self.assertEqual(error["details"], {"committed": True})
        self.assertFalse(error["retryable"])
        self.assertNotIn("items", result.text)
        self.assertEqual(self.designs.get(*self.key).revision, 2)
        self.assertEqual(self.repository.current_baseline(*self.key).revision, 2)
        self.session.wait.assert_called_once()

    def test_review_and_persisted_authority_round_trip(self):
        plan = self.plan()
        record = self.repository.get_plan(OWNER, plan.id)
        sql = PostgresMigrationRepository(Mock())
        row = dict(
            owner_id=OWNER, baseline_id=record.baseline_id, status="reviewable",
            review_document=plan.model_dump(mode="json"),
            authority_document=sql._authority_document(record.authority),
        )
        restored = sql._plan(json.loads(json.dumps(row)))
        self.assertEqual(restored, sql._plan(json.loads(json.dumps(row, sort_keys=True))))
        self.assertEqual(require_review(restored, BINDING, plan.review_digest), self.session.physical)
        self.assertEqual(restored.authority.adoption_grant, ("author", 5))
        restored.plan.adoption.design_changes[0].after = "8"
        with self.assertRaises(MigrationServiceError):
            require_review(restored, BINDING, plan.review_digest)

    def test_apply_is_inactive_even_for_acknowledged_and_legacy_empty_plans(self):
        for live in (source(), source("7")):
            self.session.live = live
            plan = self.plan()
            self.assertFalse(plan.apply_capable)
            if not plan.external_changes:
                self.assertIsNone(plan.adoption)
                self.rejected(plan, "migration_adoption_unavailable")
            self.repository.get_plan(OWNER, plan.id).plan.apply_capable = True
            with self.assertRaises(MigrationServiceError) as error:
                self.service.create_execution(OWNER, plan.id, MigrationExecutionCreate(
                    review_digest=plan.review_digest, confirm_external_changes=True,
                ))
            self.assertEqual(error.exception.code, "migration_plan_not_executable")
        self.assertFalse(self.repository.has_active_execution(*self.key))

    def test_mixed_ddl_blockers_and_absent_capability(self):
        self.session.steps = (MigrationStep(
            index=1, object_kind="table", object_path="items", operation="change",
            sql="ALTER TABLE items ADD note text", destructive=False, requires_lock=True,
        ),)
        plan = self.plan()
        self.assertTrue(plan.apply_capable)
        self.assertIsNone(plan.adoption)
        self.rejected(plan, "migration_adoption_unavailable")
        self.session.steps = ()
        self.session.blockers = (MigrationWarning(code="blocked", message="Unavailable"),)
        self.assertIsNone(self.plan().adoption)
        self.session.blockers = ()
        old = self.plan()
        self.session = ReviewSession(self.session.live)
        self.assertIsNone(self.plan().adoption)
        self.rejected(old, "target_backend_unavailable")

    def test_ordinary_conflict_requires_a_separate_resolution(self):
        edited = self.designs.get(*self.key).content
        edited.tables[0].columns[0].default_expression = "9"
        self.save(edited)
        plan = self.plan()
        self.assertIsNone(plan.adoption)
        self.assertEqual(plan.status, "blocked")
        with self.assertRaises(MigrationServiceError):
            self.adopt(plan)
        self.service.resolve_drift(OWNER, plan.id, MigrationDriftResolutionRequest(
            review_digest=plan.review_digest, expected_design_revision=2,
            resolutions=[dict(conflictId=item.id, resolution="keep_design") for item in plan.conflicts],
        ))
        self.assertEqual(self.designs.get(*self.key).content, edited)
        self.assertEqual(self.repository.current_baseline(*self.key).content.tables[0].columns[0].default_expression, "7")

    def test_preserves_unrelated_order_and_layout(self):
        edited = self.designs.get(*self.key).content
        edited.tables[0].columns.reverse()
        self.save(edited)
        plan = self.plan()
        self.assertEqual(len(plan.adoption.design_changes), 1)
        self.adopt(plan)
        result = self.designs.get(*self.key).content
        self.assertEqual([c.name for c in result.tables[0].columns], ["amount", "label"])
        self.assertEqual(result.tables[0].columns[1].default_expression, "7")
        self.assertEqual(self.plan().drift_status, "none")

    def test_preview_separates_already_matching_design_edits_from_baseline_changes(self):
        edited = self.designs.get(*self.key).content
        edited.tables[0].columns[0].nullable = False
        self.save(edited)
        self.session.live = source("7", nullable=False)
        plan = self.plan()
        change, = plan.adoption.design_changes
        self.assertEqual(change.object_path, "tables.items.columns.label.defaultExpression")
        self.assertIn(change, plan.adoption.baseline_changes)
        other, = [item for item in plan.adoption.baseline_changes if item != change]
        self.assertEqual((other.object_path, other.before, other.after), ("tables.items.columns.label.nullable", True, False))
        self.adopt(plan)
        self.assertEqual(self.plan().drift_status, "none")

    def test_rejects_unconfirmed_wrong_digest_revision_and_actor(self):
        plan = self.plan()
        self.rejected(plan, "external_changes_confirmation_required", confirm_external_changes=False)
        self.rejected(plan, "migration_review_changed", review_digest=self.plan().review_digest)
        self.rejected(plan, "design_changed", expected_design_revision=2)
        with self.assertRaises(MigrationServiceError) as error:
            self.service.get_plan("other", plan.id)
        self.assertEqual(error.exception.status, 404)
        self.session.wait.assert_not_called()

    def test_rechecks_grant_identity_catalog_and_expiry_after_waits(self):
        ended = Event()
        self.grant = replace(self.grant, lifetime=GrantLifetime(object(), ended))
        plan = self.plan()
        self.session.wait.side_effect = lambda: self.session.physical.update(namespace_oid="74")
        self.rejected(plan, "connection_changed")
        self.session.physical.update(namespace_oid="73")
        self.session.wait.side_effect = lambda: setattr(self.session, "live", source("8"))
        self.rejected(plan, "catalog_changed")
        self.session.live = source("7")
        self.session.wait.side_effect = None
        self.session.after_wait.side_effect = lambda: setattr(self, "grant", replace(self.grant, grant_revision=6))
        self.rejected(plan, "connection_changed")
        self.grant = replace(self.grant, grant_revision=5)
        self.session.after_wait.side_effect = ended.set
        self.rejected(plan, "connection_changed")
        self.grant = TargetPermissions()
        current = self.plan()
        self.session.after_wait.side_effect = lambda: setattr(self, "now", self.now + timedelta(minutes=16))
        self.rejected(current, "migration_plan_expired")
        self.assertIsNone(self.service.get_plan(OWNER, current.id).adoption)

    def test_lost_access_during_inspection_rolls_back_the_checkpoint(self):
        plan = self.plan()
        self.session.after_wait.side_effect = lambda: setattr(
            self.access.check_permissions, "side_effect", ConnectionNotFoundError()
        )
        self.rejected(plan, "connection_not_found")
        self.assertFalse(self.session.locked)

    def test_acknowledgement_is_checked_again_immediately_before_publication(self):
        plan = self.plan()
        body = MigrationAdoptionRequest(
            expected_design_revision=plan.design_revision, review_digest=plan.review_digest,
            confirm_external_changes=True,
        )
        self.session.after_wait.side_effect = lambda: setattr(body, "confirm_external_changes", False)
        before = self.service.design_snapshot(*self.key)
        with self.assertRaises(MigrationServiceError) as error:
            self.service.resolve_drift(OWNER, plan.id, body)
        self.assertEqual(error.exception.code, "external_changes_confirmation_required")
        self.assertEqual(self.service.design_snapshot(*self.key), before)

    def test_workspace_and_design_changed_while_waiting(self):
        plan = self.plan()
        self.session.wait.side_effect = lambda: self.workspaces.rename(
            *self.key, WorkspaceMetadataUpdate(expected_revision=1, name="Renamed"),
        )
        self.rejected(plan, "workspace_changed")
        self.assertIsNone(self.service.get_plan(OWNER, plan.id).adoption)
        with self.assertRaises(MigrationServiceError):
            self.plan()
        self.workspace = self.workspaces.get(*self.key)
        plan = self.plan()
        edited = self.designs.get(*self.key).content
        edited.tables[0].columns[0].default_expression = "11"
        self.session.wait.side_effect = lambda: self.save(edited)
        with self.assertRaises(MigrationServiceError) as error:
            self.adopt(plan)
        self.assertEqual(error.exception.code, "design_changed")
        self.assertIsNone(self.service.get_plan(OWNER, plan.id).adoption)
        self.assertEqual(self.designs.get(*self.key).content, edited)
        self.assertEqual(self.repository.current_baseline(*self.key).revision, 1)

    def test_uncertain_execution_and_stale_baseline(self):
        plan = self.plan()
        execution = MigrationExecution(
            id="mex_" + "7" * 32, plan_id="mpl_" + "9" * 32, workspace_id=self.workspace.id,
            revision=1, status="uncertain", completed_step_count=0, created_at=self.now, updated_at=self.now,
        )
        self.repository._executions[(OWNER, execution.id)] = ExecutionRecord(OWNER, execution, "0" * 64, False, False)
        self.assertIsNone(self.service.get_plan(OWNER, plan.id).adoption)
        self.rejected(plan, "migration_execution_active")
        self.repository._executions.clear()
        rows = self.repository._baselines[self.key]
        original = rows[0]
        rows[0] = replace(original, catalog=source("1"))
        self.rejected(plan, "baseline_changed")
        self.assertIsNone(self.service.get_plan(OWNER, plan.id).adoption)
        rows[0] = original
        rows.append(replace(rows[0], id="mbl_" + "8" * 32, revision=2))
        self.rejected(plan, "baseline_changed")

    def test_failure_after_checkpoint_restores_history_layout_and_baseline(self):
        plan = self.plan()
        original = self.repository.create_baseline

        def fail(**values):
            original(**values)
            raise MigrationStorageUnavailableError()

        with patch.object(self.repository, "create_baseline", fail):
            self.rejected(plan, "migration_metadata_unavailable")
        self.assertEqual(self.adopt(plan).baseline_revision, 2)

    def test_writer_pin_is_limited_to_the_final_inspection_even_on_error(self):
        plan = self.plan()
        pin = LockedConnection(object(), Mock())
        held = []

        def observe():
            held.append(self.access.use_operation.call_args.kwargs["recheck_pin"]())
            raise TargetChangedError()

        self.session.after_wait.side_effect = observe
        with patch.object(self.repository, "reconcile_drift", side_effect=lambda **kw: kw["authorize"](pin)):
            self.rejected(plan, "connection_changed")
        self.assertEqual(held, [pin])
        self.assertIsNone(self.access.use_operation.call_args.kwargs["recheck_pin"]())

    def test_registered_session_locks_read_only_and_rechecks_on_the_writer_cursor(self):
        from testing.test_adoption_fence import CatalogLease, parse_statement
        from schemii.common.admin_config import AdminConfig
        from schemii.common.backends.ddl import AdoptionSession as AdoptionCapability
        from schemii.common.backends.errors import MigrationStaleError
        from schemii.common.backends.registry import BackendRegistry
        from schemii.common.connections.models import PostgresConnectionCreate
        from schemii.schemii.migrations.review import reviewed_plan

        plan = self.plan()
        ddl = reviewed_plan(self.repository.get_plan(OWNER, plan.id), BINDING, plan.review_digest)
        store = InMemoryConnectionRepository()
        profile = store.create(OWNER, PostgresConnectionCreate(
            name="Offline", host="example.invalid", database="library", username="role",
        ))
        pin = None
        with closing(BackendRegistry.from_config(AdminConfig())) as registry:
            connections = ConnectionService(store, (), backends=registry)
            auth = Mock(enabled=True)
            auth.store.observe_grants.return_value = None
            auth.capability_revision.return_value = 7
            connections.set_authority(auth)
            access = connections.for_product("schemii")
            with (
                access.use_operation(OWNER, profile.id, TargetOperation.MIGRATION_REVIEW,
                                     recheck_pin=lambda: pin) as target,
                target.adapter.session("books") as session,
            ):
                self.assertIsInstance(session, AdoptionCapability)
                gateway = session._gateway
                lease = CatalogLease()
                lease.check_access.side_effect = gateway.scope.recheck
                identity = dict(lease.identity, namespace_oid=lease.header["namespace_oid"])
                with (
                    patch.object(gateway, "_connect", return_value=lease),
                    session.lock_adoption(replace(ddl, binding=target.binding, target_identity=identity)) as inspect,
                ):
                    self.assertIsNone(auth.capability_revision.call_args.kwargs["cursor"])
                    pin = LockedConnection(object(), profile)
                    with patch.object(store, "get", side_effect=AssertionError("nested metadata checkout")):
                        with self.assertRaises(MigrationStaleError):
                            inspect()
                        self.assertIs(auth.capability_revision.call_args.kwargs["cursor"], pin.cursor)
                        auth.capability_revision.return_value = 8
                        with self.assertRaises(ConnectionNotFoundError):
                            inspect()
                    auth.capability_revision.return_value = 7
                    pin = None
                statements = [sql for sql, _, _ in lease.calls]
                self.assertIn("READ COMMITTED, READ ONLY", statements[0])
                self.assertTrue(any("pg_advisory_xact_lock" in sql for sql in statements))
                self.assertIn('LOCK TABLE ONLY "books"."items" IN ACCESS SHARE MODE', statements)
                for sql in statements:
                    self.assertIn(parse_statement(sql), {
                        "TransactionStmt", "VariableSetStmt", "SelectStmt", "LockStmt",
                    })
                lease.rollback.assert_called_once()
                lease.commit.assert_not_called()
            self.assertIsNone(auth.capability_revision.call_args.kwargs["cursor"])
