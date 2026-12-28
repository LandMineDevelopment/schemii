"""Placement is metadata-only. Receiving an operation still requires a live provider."""

import unittest
from dataclasses import replace
from uuid import uuid4

from pydantic import BaseModel

from schemii.common.admin_config import AdminConfig
from schemii.common.auth.service import AuthService, password_hash
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetOperation as Op,
    TargetResource,
)
from schemii.common.backends.placement import (
    Locality,
    PlacementPolicy,
    SessionTrait as Trait,
)
from schemii.common.backends.registry import BackendRegistry, Registration
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ManagedFileMetadata,
    ManagedSnapshotMetadata,
    ManagedWorkingMetadata,
    PostgresConnectionCreate,
)
from schemii.common.connections.operations import (
    OperationPlacement,
    TargetBinding,
    TargetChangedError,
    TargetPermissions,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)

ACTOR = "reader"


class PlacementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = BackendRegistry.from_config(AdminConfig())
        cls.addClassCleanup(source.close)
        store = InMemoryConnectionRepository()
        cls.db = store.create(
            ACTOR,
            PostgresConnectionCreate(
                name="Network",
                host="example.invalid",
                database="analytics",
                username="user",
            ),
        )
        cls.archive = store.create_file(
            ManagedSnapshotMetadata(
                name="Archive",
                backend="sqlite",
                profile_version=1,
                snapshot_id="snapshot_" + "a" * 32,
                generation=2,
            ),
            sha256="3" * 64,
        )
        cls.reader = store.create_file(
            ManagedFileMetadata(
                name="Reader",
                backend="duckdb",
                profile_version=1,
                resource_id="resource_" + "b" * 32,
                generation=2,
            )
        )
        cls.working = store.create_file(
            ManagedWorkingMetadata(
                name="Edit",
                backend="sqlite",
                profile_version=1,
                writable_id="writable_" + "c" * 32,
            )
        )
        profiles = (cls.archive, cls.reader, cls.working)
        # This app serves a network class but owns no file mount.
        cls.registry = BackendRegistry(
            [
                source.saved_registration(cls.db),
                *(
                    replace(source.saved_registration(p), open=None, files=None)
                    for p in profiles
                ),
            ]
        )
        service = ConnectionService(store, (), backends=cls.registry)
        auth = AuthService(enabled=True, setup_token=uuid4().hex)
        password = uuid4().hex
        with auth.store.transaction(write=True) as tx:
            tx["users"][ACTOR] = dict(
                id=ACTOR,
                username=ACTOR,
                display_name=ACTOR,
                is_admin=False,
                disabled=False,
                password_hash=password_hash(password),
            )
            tx["roles"][ACTOR] = dict(
                id=ACTOR,
                name=ACTOR,
                user_ids=[ACTOR],
                dashboards=[],
                capabilities=[
                    "schemii:access",
                    "schemoo:access",
                    "schemer:access",
                    "schemer:author",
                ],
                connections=[
                    dict(
                        owner_id=SCHEMII_CONNECTION_OWNER_ID,
                        connection_id=p.id,
                        allow_authoring=True,
                        allow_analytics=True,
                        allow_import=p is cls.working,
                        allow_schema_changes=p is cls.working,
                        allow_schema_apply=p is cls.working,
                    )
                    for p in profiles
                ],
            )
        cls.service = service
        cls.auth = auth
        service.set_authority(auth)
        cls.session = WriteSession(auth, auth.login(ACTOR, password)[0])
        cls.console = service.for_product("schemii")
        cls.report = service.for_product("schemer")
        cls.model = service.for_product("schemoo")

    def test_report_only_selection(self):
        from schemii.schemer.report_decision import report_placement

        self.service.directory = object()
        self.addCleanup(setattr, self.service, "directory", None)
        profile = self.reader.model_dump(exclude={"database"})
        profile.update(dict.fromkeys((
            "host", "port", "database_name", "username", "ssl_mode", "connect_timeout",
            "writable_id", "snapshot_id", "snapshot_sha256",
        )))
        source_grant = dict(owner_id=SCHEMII_CONNECTION_OWNER_ID, role_id="viewer",
                            connection_id=self.reader.id, allow_authoring=False, allow_analytics=True)
        row = dict(model_id="report", model_database=self.reader.database, profile=profile, source=profile,
                   connection_id=self.reader.id, role_id="viewer", source_grant=source_grant,
                   grant_revision=7, can_export=False)
        plan = report_placement(self.service, ACTOR, row, export=False)
        self.assertEqual((plan.role_id, plan.grant_revision), ("viewer", 7))
        self.assertEqual(plan.requirement.traits, {Trait.PINNED_REPORT})
        self.assertNotIn(Op.REPORT_EXPORT, plan.requirement.operations)
        from schemii.common.connections.handoff import Action
        request = Action(plan, "/api/v1/schemer/dashboards/d/context", method="GET")
        for change in (dict(method="POST"), dict(path=request.path + "/other"),
                       dict(query=b"includeDashboard=true")):
            self.assertNotEqual(request.evidence(), replace(request, **change).evidence())
        # Viewer-only file grants never confer AI, even when a connection
        # happens to carry allow_ai for a different workflow.
        with self.assertRaises(ConnectionNotFoundError):
            report_placement(self.service, ACTOR,
                dict(row, source_grant=dict(source_grant,allow_ai=True)), export=False, assistant=True)
        with self.assertRaises(ConnectionNotFoundError):
            report_placement(self.service, ACTOR, row, export=True)
        with self.assertRaises(PermissionError):
            report_placement(self.service, ACTOR, dict(row, role_id="other"), export=False)
        row["can_export"] = True
        plan = report_placement(self.service, ACTOR, row, export=True)
        self.assertIn(Op.REPORT_EXPORT, plan.requirement.operations)

    def test_discovery_never_splices_offers(self):
        from types import SimpleNamespace
        from schemii.common.backends.placement import ResourceOffer

        plan = self.report.plan_operation(ACTOR, self.reader.id, Op.REPORT_EXPORT)
        need = plan.requirement
        first, second = (need.operations - {Op.REPORT_EXPORT}, frozenset({Op.REPORT_EXPORT}))
        offers = {}

        def describe():
            rows = self.report.describe(ACTOR)
            return next(item for item in rows if item.profile.id == self.reader.id)

        def owner(ops):
            return ResourceOffer(need.resource, need.profile_version, need.locality, ops, need.traits)

        self.service.directory = SimpleNamespace(offers=lambda visible: offers)
        self.addCleanup(setattr, self.service, "directory", None)
        self.assertFalse(describe().available)
        offers[self.reader.id] = (owner(first), owner(second))
        split = describe()
        self.assertIn(Op.REPORT_READ, split.actions)
        self.assertNotIn(Op.REPORT_EXPORT, split.actions)
        offers[self.reader.id] = (owner(need.operations),)
        joined = describe()
        self.assertIn(Op.REPORT_EXPORT, joined.actions)
        self.assertNotIn("publication", joined.model_dump_json())
        offers.clear()
        self.assertFalse(describe().actions)

    def test_unmounted_authority_and_generation(self):
        for profile in (self.archive, self.reader):
            with self.subTest(profile.backend):
                plan = self.report.plan_operation(ACTOR, profile.id, Op.REPORT_EXPORT)
                self.assertEqual(plan.role_id, ACTOR)
                need = plan.requirement
                self.assertEqual(
                    need.operations,
                    {Op.REPORT_READ, Op.REPORT_EXPORT, Op.INSPECT_READABLE},
                )
                self.assertEqual(need.traits, {Trait.PINNED_REPORT})
                policy = self.registry.saved_registration(profile).placement
                offer = policy.offer(
                    need.resource, profile.profile_version, policy.operations
                )
                need.require(offer)
                for conflict in (
                    replace(offer, resource=replace(offer.resource, generation=3)),
                    replace(offer, profile_version=2),
                    replace(offer, operations=offer.operations - {Op.REPORT_READ}),
                    replace(offer, traits=offer.traits - {Trait.PINNED_REPORT}),
                ):
                    with self.assertRaises(BackendUnavailableError):
                        need.require(conflict)
                with self.assertRaises(BackendUnavailableError):
                    with self.report.use_operation(
                        ACTOR, profile.id, Op.REPORT_EXPORT, placement=plan
                    ):
                        self.fail("opened an unmounted provider")
                with self.assertRaises(ConnectionTargetForbiddenError) as unsupported:
                    self.console.plan_operation(ACTOR, profile.id, Op.UPDATE_ROW)
                self.assertEqual(
                    unsupported.exception.code, "target_operation_unsupported"
                )
                with self.assertRaises(ConnectionNotFoundError):
                    self.console.plan_operation("other", profile.id, Op.UPDATE_ROW)

    def test_working_backup_and_operation_traits(self):
        def plan(op, *traits):
            return self.console.plan_operation(
                ACTOR,
                self.working.id,
                op,
                write_session=self.session,
                traits=frozenset(traits),
            ).requirement

        apply = plan(Op.MIGRATION_APPLY)
        self.assertEqual(apply.traits, {Trait.REBUILD, Trait.BACKUP})
        policy = self.registry.saved_registration(self.working).placement
        no_backup = policy.offer(
            apply.resource, 1, policy.operations - policy.backup_for
        )
        self.assertNotIn(Trait.BACKUP, no_backup.traits)
        self.assertFalse(apply.accepts(no_backup))
        plan(Op.BULK_IMPORT, Trait.TYPED_IMPORT).require(no_backup)
        for incompatible in ((), (Trait.SQL_BATCH,)):
            with self.assertRaises(ConnectionTargetForbiddenError):
                plan(Op.BULK_IMPORT, *incompatible)

    def test_execution_rechecks_exact_plan(self):
        key = self.db.id
        plan = self.console.plan_operation(
            ACTOR, key, Op.BULK_IMPORT, traits=frozenset({Trait.SQL_BATCH})
        )
        self.assertEqual(plan.requirement.locality, Locality.NETWORK)
        with self.console.use_operation(
            ACTOR, key, Op.BULK_IMPORT, placement=plan
        ) as active:
            self.assertEqual(active.adapter.identity, plan.binding.identity)
        for stale in (
            replace(plan, grant_revision=plan.grant_revision + 1),
            replace(plan, primary=Op.CSV_EXPORT),
        ):
            with self.assertRaises(TargetChangedError):
                with self.console.use_operation(
                    ACTOR, key, Op.BULK_IMPORT, placement=stale
                ):
                    self.fail("opened with inconsistent authority")
        with self.assertRaises(ConnectionTargetForbiddenError):
            self.console.plan_operation(
                ACTOR, key, Op.BULK_IMPORT, traits=frozenset({Trait.TYPED_IMPORT})
            )
        copy = self.console.plan_operation(
            ACTOR, key, Op.RAW_SESSION, also=(Op.BULK_IMPORT,)
        )
        self.assertEqual(copy.requirement.traits, {Trait.COPY, Trait.RAW})
        explain = self.model.plan_operation(
            ACTOR, self.archive.id, Op.EXPLAIN, traits=frozenset({Trait.RETAINED})
        )
        self.assertEqual(
            explain.requirement.operations,
            {Op.EXPLAIN, Op.MODEL_READ, Op.INSPECT_READABLE},
        )
        self.assertEqual(explain.requirement.traits, {Trait.RETAINED})

    def test_revocation_and_restoration_end_a_plan(self):
        args = (ACTOR, self.db.id, Op.CONSOLE_READ)
        before = self.console.plan_operation(*args)
        with self.auth.store.transaction(write=True) as tx:
            tx["roles"][ACTOR]["user_ids"] = []
        try:
            with self.assertRaises(ConnectionNotFoundError):
                self.console.plan_operation(*args)
        finally:
            with self.auth.store.transaction(write=True) as tx:
                tx["roles"][ACTOR]["user_ids"] = [ACTOR]
        current = self.console.plan_operation(*args)
        self.assertTrue(before.revoked)
        self.assertFalse(current.revoked)
        with self.assertRaises(TargetChangedError):
            with self.console.use_operation(*args, placement=before):
                self.fail("restoration revived the original plan")
        with self.console.use_operation(*args, placement=current) as active:
            self.assertEqual(active.binding, current.binding)

    def test_external_registration(self):
        class Profile(BaseModel):
            backend: str = "fixture"
            profile_version: int = 2

        class Target(Profile):
            pass

        resource = TargetResource("fixture", ("service",))
        profile = Profile()
        provider = Registration(
            backend="fixture",
            profile_version=2,
            profile_type=Profile,
            resolved_type=Target,
            placement=PlacementPolicy(
                Locality.NETWORK, frozenset({Op.CONSOLE_READ}), frozenset()
            ),
            identity_for=lambda _: TargetIdentity(
                resource, ACTOR, "example", 1, "role"
            ),
            open=None,
        )
        registry = BackendRegistry([provider])
        self.addCleanup(registry.close)
        binding = TargetBinding(ACTOR, "schemii", registry.saved_identity(profile))
        plan = OperationPlacement.describe(
            registry.saved_registration(profile),
            binding,
            TargetPermissions(),
            (Op.CONSOLE_READ,),
            frozenset(),
            False,
        )
        self.assertEqual(plan.requirement.profile_version, 2)
        self.assertEqual(plan.requirement.resource, resource)
        with self.assertRaises(BackendUnavailableError):
            provider.offer(resource)
        with self.assertRaises(BackendUnavailableError):
            replace(provider.placement, operations=frozenset({Op.BULK_IMPORT}))
