"""Offline checks for private operation evidence. Real role/race checks run in --recovery."""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import MagicMock, Mock, patch

from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.backends import (
    TargetIdentity,
    TargetOperation as Op,
    TargetResource,
)
from schemii.common.backends.placement import Locality, PlacementRequirement
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.operations import (
    OperationPlacement,
    TargetBinding,
    TargetPermissions,
)
from schemii.common.connections.owner_handoff import (
    DesignScope,
    OwnerBinding,
    OwnerHandoffs,
    OwnerScope,
)


def binding():
    return OwnerBinding("a" * 64, "b" * 64, 1, "c" * 64, "CALL", "d" * 64, 100)


def scope(primary=Op.CONSOLE_READ, *also):
    resource = TargetResource("sqlite", ("writable_" + "0" * 32,))
    identity = TargetIdentity(
        resource, SCHEMII_CONNECTION_OWNER_ID, "work_" + "1" * 32, 1, "working"
    )
    requirement = PlacementRequirement(
        resource, 1, Locality.EXCLUSIVE, frozenset((primary, *also)), frozenset()
    )
    plan = OperationPlacement(
        TargetBinding("actor", "schemii", identity),
        primary,
        "role",
        1,
        False,
        requirement,
        TargetPermissions(role_id="role", grant_revision=1),
    )
    return OwnerScope(plan, "e" * 64)


class OwnerHandoffTests(TestCase):
    def test_restricted_imports_preserve_desktop_exports(self):
        from schemii.common import api, metadata
        from schemii.common.api import errors, middleware, routes
        from schemii.common.connections import action, handoff
        from schemii.common.metadata import factory, models

        self.assertIs(handoff.Action, action.Action)
        for package, modules in (
            (api, (errors, middleware, routes)),
            (metadata, (factory, models)),
        ):
            for name in package.__all__:
                source = next(module for module in modules if hasattr(module, name))
                self.assertIs(getattr(package, name), getattr(source, name))
            with self.assertRaises(AttributeError):
                getattr(package, "unknown_export")

    def test_closed_binding(self):
        request = binding()
        for field, value in dict(
            installation="A" * 64,
            epoch="0" * 63,
            seq=True,
            handle=None,
            verb="RELEASE",
            input_digest=b"a" * 64,
            deadline_ms=1.5,
        ).items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(request, **{field: value})
        for field in ("seq", "deadline_ms"):
            for invalid in (0, 2**53):
                self.assertRaises(ValueError, replace, request, **{field: invalid})
        self.assertRaises(ValueError, replace, request, verb="VALIDATE_DESIGN")

    def test_authority_changes_are_distinct(self):
        initial = scope()
        plan = initial.plan
        target = plan.binding
        identities = [
            replace(target.identity, revision=2),
            replace(target.identity, profile_id="work_" + "2" * 32),
            replace(target.identity, role="snapshot"),
        ]
        changes = [
            replace(plan, role_id="other"),
            replace(plan, grant_revision=2),
            replace(plan, require_schema=True),
            replace(plan, binding=replace(target, product="schemoo")),
            *(
                replace(plan, binding=replace(target, identity=value))
                for value in identities
            ),
            replace(
                plan,
                requirement=replace(
                    plan.requirement,
                    operations=frozenset({Op.CONSOLE_READ, Op.EXPLAIN}),
                ),
            ),
        ]
        scopes = [initial, *(replace(initial, plan=change) for change in changes)]
        for field in (
            "resource_digest",
            "workspace_digest",
            "review_digest",
            "approval_digest",
            "custody_digest",
        ):
            scopes.append(replace(initial, **{field: "f" * 64}))
        self.assertEqual(
            len({item.evidence("actor", binding()) for item in scopes}), len(scopes)
        )
        self.assertRaises(PermissionError, initial.evidence, "another", binding())

    def test_no_write_or_target_authority_from_reads_or_designs(self):
        design = DesignScope(1, "1" * 64)
        request = replace(binding(), verb="VALIDATE_DESIGN", handle=None)
        self.assertEqual(len(design.evidence("actor", request)), 32)
        self.assertRaises(PermissionError, design.evidence, "actor", binding())
        self.assertRaises(PermissionError, scope().evidence, "actor", request)
        self.assertRaises(
            PermissionError, scope(Op.UPDATE_ROW).evidence, "actor", binding()
        )
        self.assertRaises(
            PermissionError,
            scope().evidence,
            "actor",
            replace(binding(), verb="MUTATE"),
        )

    def test_reviewed_assistant_write_requires_all_evidence(self):
        request = replace(binding(), verb="MUTATE")
        approved = replace(
            scope(Op.MIGRATION_APPLY, Op.AI_WRITE),
            workspace_digest="1" * 64,
            review_digest="2" * 64,
            approval_digest="3" * 64,
        )
        self.assertEqual(len(approved.evidence("actor", request)), 32)
        for field in ("workspace_digest", "review_digest", "approval_digest"):
            incomplete = replace(approved, **{field: None})
            self.assertRaises(PermissionError, incomplete.evidence, "actor", request)

    def test_disabled_memory_and_foreign_sessions_fail_closed(self):
        auth = SimpleNamespace(enabled=False, store=SimpleNamespace(factory=None))
        self.assertRaises(
            PermissionError, OwnerHandoffs, binding().installation, auth, Mock()
        )
        auth.enabled = True
        self.assertRaises(
            PermissionError, OwnerHandoffs, binding().installation, auth, Mock()
        )
        auth.store.factory = Mock()
        issuer = OwnerHandoffs(binding().installation, auth, Mock())
        self.assertRaises(
            SessionEndedError, issuer.issue, WriteSession(object(), "cookie"), binding()
        )
        self.assertRaises(
            SessionEndedError, issuer.issue, WriteSession(auth, None), binding()
        )
        auth.store.factory.assert_not_called()

    def setUp(self):
        clock = patch(
            "schemii.common.connections.owner_handoff.time.clock_gettime_ns",
            return_value=1_000_000,
        )
        self.addCleanup(clock.stop)
        self.clock = clock.start()
        self.factory = MagicMock()
        self.auth = SimpleNamespace(
            enabled=True, store=SimpleNamespace(factory=self.factory)
        )
        self.connection = self.factory.return_value.__enter__.return_value
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.connection.autocommit = False
        self.resolve = Mock(return_value=scope())
        self.api = OwnerHandoffs(binding().installation, self.auth, self.resolve)

    def test_missing_approval_consumes_permit_before_denial(self):
        self.cursor.fetchone.side_effect = [
            dict(session_ref="1" * 64, expires_at=datetime.max),
            dict(actor="actor", expires_at=datetime.max),
        ]
        self.resolve.return_value = None
        self.assertRaises(PermissionError, self.api.redeem, "2" * 64, binding())
        self.connection.commit.assert_called_once()
        _, actor, session, request = self.resolve.call_args.args
        self.assertEqual((actor, request), ("actor", binding()))
        self.assertEqual(session._handoff_reference(self.auth), "1" * 64)

    def test_elapsed_deadline_after_wait_blocks_issue(self):
        self.cursor.fetchone.return_value = dict(
            actor="actor", expires_at=datetime.max.replace(tzinfo=timezone.utc)
        )

        def wait(*args):
            self.clock.return_value = 100_000_000
            return scope()

        self.resolve.side_effect = wait
        self.assertRaises(
            TimeoutError, self.api.issue, WriteSession(self.auth, "cookie"), binding()
        )
        self.cursor.execute.assert_called_once()
        self.assertRaises(TimeoutError, self.api.redeem, "1" * 64, binding())
        self.factory.assert_called_once()

    def test_ambiguous_consumption_never_releases_authority(self):
        self.cursor.fetchone.return_value = dict(session_ref="1" * 64)
        self.connection.commit.side_effect = ConnectionError
        self.assertRaises(ConnectionError, self.api.redeem, "2" * 64, binding())
        self.resolve.assert_not_called()
        self.connection.commit.assert_called_once()


if __name__ == "__main__":
    main()
