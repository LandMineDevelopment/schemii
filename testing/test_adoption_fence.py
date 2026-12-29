"""Post-lock catalog consistency and unambiguous adoption evidence, offline."""

import re
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch

from pglast import parse_sql

from schemii.common.admin_config import AdminConfig
from schemii.common.backends import TargetOperation
from schemii.common.backends.ddl import AdoptionSession, DDLRequest
from schemii.common.backends.design import SchemiiDesignContent
from schemii.common.backends.errors import CatalogLimitError, MigrationStaleError
from schemii.common.backends.registry import BackendRegistry
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import OperationScope, TargetBinding, TargetChangedError
from schemii.schemii.migrations.adoption import _delta
from schemii.schemii.migrations.planner import catalog_design


GROUPS = ("types", "tables", "columns", "constraints", "indexes", "triggers", "functions", "views")


def parse_statement(query):
    # Preserve escaped PostgreSQL format strings when replacing driver parameters.
    sql = re.sub(r"%%|%s", lambda m: "%" if m[0] == "%%" else "NULL", query)
    (statement,) = parse_sql(sql)
    return type(statement.stmt).__name__


class CatalogLease:
    """Feed identical catalog facts to ordinary review and the post-lock cursor."""

    def __init__(self):
        self.header = dict(
            database="library",
            server_version="17.1",
            server_version_num=170001,
            server_timezone="UTC",
            namespace_exists=True,
            catalog_overlaps=[],
            namespace_oid="73",
        )
        self.identity = dict(
            database="library",
            database_oid="42",
            server_version_num="170001",
            server_address="local",
            server_port=5432,
            server_started="1",
        )
        self.groups = {name: [] for name in GROUPS}
        self.groups["types"] = [
            dict(type_name="phase", type_kind="enum", definition="CREATE TYPE phase AS ENUM ('open')")
        ]
        self.groups["tables"] = [dict(table_name="items", relation_kind="r", is_partition=False)]
        self.groups["columns"] = [
            dict(
                relation_name="items",
                relation_kind="r",
                column_name="label",
                ordinal=1,
                data_type="text",
                nullable=True,
            )
        ]
        self.groups["functions"] = [
            dict(
                function_name="answer",
                function_kind="f",
                identity_arguments="",
                arguments="",
                return_type="integer",
                language="sql",
                definition="CREATE FUNCTION answer() RETURNS integer LANGUAGE sql AS $$SELECT 1$$",
            )
        ]
        self.calls = []
        self.on_lock = Mock()
        self.check_access = Mock()
        self.rollback = Mock()
        self.close = Mock()
        self.commit = Mock()

    def rows(self, sql):
        if "LOCK TABLE" in sql:
            self.on_lock()
        if "can_identify_cluster" in sql:
            return [dict(self.identity, can_identify_cluster=False)]
        for group in ("types", "functions"):
            for row in self.groups[group]:
                for field in ("definition", "arguments", "identity_arguments", "return_type"):
                    if field in row:
                        row[field + "_bytes"] = len(row[field].encode())
        if "pg_catalog.row_to_json" in sql:
            return [dict(section=0, item=self.header)] + [
                dict(section=index, item=row)
                for index, name in enumerate(GROUPS, 1)
                for row in self.groups[name]
            ]
        if (
            "schemii_catalog_metadata" in sql
            or "schemii_namespace_exists" in sql
            or "AS namespace_oid" in sql
        ):
            return [self.header]
        for name in GROUPS:
            if f"schemii_catalog_{name} " in sql:
                return self.groups[name]
        return []

    def cursor(self, *, name=None):
        cursor = Mock()

        def execute(sql, parameters=()):
            self.calls.append((sql, parameters, name))
            rows = deepcopy(self.rows(sql))
            cursor.fetchall.return_value = rows
            # Force a separate fetch for every row of the same statement.
            cursor.fetchmany.side_effect = [[item] for item in rows] + [[]]

        cursor.execute.side_effect = execute
        return cursor


class CatalogFence(TestCase):
    def setUp(self):
        registry = self.enterContext(closing(BackendRegistry.from_config(AdminConfig())))
        target = ResolvedPostgresConnection(
            id="pg_" + "1" * 32,
            name="Offline",
            revision=1,
            host="example.invalid",
            database="library",
            username="reader",
        )
        binding = TargetBinding("author", "schemii", registry.for_target(target).identity_for(target))
        scope = OperationScope(binding, TargetOperation.MIGRATION_REVIEW, lambda: binding)
        adapter = self.enterContext(registry.open(target, scope))
        self.session = self.enterContext(adapter.session("books"))
        self.assertIsInstance(self.session, AdoptionSession)
        self.gateway = self.session._gateway
        self.lease = CatalogLease()
        self.connect = self.enterContext(patch.object(self.gateway, "_connect", return_value=self.lease))
        self.review = self.session.inspect_catalog()
        live, warnings, complete = catalog_design(self.review)
        self.assertTrue(complete, warnings)
        self.plan = self.session.plan_ddl(DDLRequest(self.review, live, live))
        self.assertFalse(self.plan.steps or self.plan.blockers)
        self.review_calls = self.lease.calls
        self.lease.calls = []
        self.connect.reset_mock()

    def test_all_groups_and_namespace_share_one_post_wait_statement_and_one_lease(self):
        with self.session.lock_adoption(self.plan) as inspect:
            self.lease.on_lock.assert_called_once()
            locked_at = len(self.lease.calls)
            self.assertEqual(inspect().fingerprint, self.review.fingerprint)
        self.connect.assert_called_once()
        self.lease.commit.assert_not_called()
        reads = [
            (sql, args, name)
            for sql, args, name in self.lease.calls[locked_at:]
            if "schemii_catalog_" in sql or "pg_namespace" in sql
        ]
        ((sql, params, cursor),) = reads
        self.assertTrue(cursor)
        self.assertEqual(parse_statement(sql), "SelectStmt")
        self.assertIn("AS namespace_oid", sql)
        self.assertIn("schemii_namespace_exists", sql)
        self.assertIn("schemii_catalog_metadata", sql)
        self.assertEqual(params[:3], ("books", '"books", pg_temp', "books"))
        expected = []
        for index, group in enumerate(GROUPS, 1):
            marker = f"schemii_catalog_{group} "
            ((query, values),) = [(q, args) for q, args, _ in self.review_calls if marker in q]
            self.assertIn(
                f"SELECT {index} AS section, pg_catalog.row_to_json(facts) AS item FROM ({query})", sql
            )
            expected.extend(values)
        self.assertEqual(tuple(expected), params[3:])

    def test_routine_type_or_recreated_schema_during_lock_wait_invalidates_the_review(self):
        initial = deepcopy(self.lease.groups)
        for group in ("functions", "types", "namespace"):
            with self.subTest(group=group):
                self.lease.groups = deepcopy(initial)

                def changed():
                    if group == "namespace":
                        self.lease.header["namespace_oid"] = "74"
                    else:
                        definition = self.lease.groups[group][0]["definition"]
                        self.lease.groups[group][0]["definition"] = definition.replace("1", "2").replace(
                            "open", "done"
                        )

                self.lease.on_lock.side_effect = changed
                error = TargetChangedError if group == "namespace" else MigrationStaleError
                with self.assertRaises(error), self.session.lock_adoption(self.plan) as inspect:
                    inspect()
        self.lease.commit.assert_not_called()

    def test_shared_group_and_stream_limits_still_apply(self):
        limits = self.gateway._limits
        for category, changes in (
            ("catalog_text", {"maximum_definition_bytes": 8}),
            ("catalog_text_total", {"maximum_total_text_bytes": 44}),
            ("total_objects", {"maximum_total_objects": 2}),
            ("types", {"maximum_types": 1}),
        ):
            with self.subTest(category=category):
                if category == "types":
                    self.lease.groups["types"] *= 2
                self.gateway._limits = replace(limits, **changes)
                with (
                    self.assertRaises(CatalogLimitError) as raised,
                    self.session.lock_adoption(self.plan) as inspect,
                ):
                    inspect()
                self.assertEqual(raised.exception.category, category)


def design(*, changed):
    def key(kind, i):
        return f"{kind}_{i:032x}"

    tables, relationships, triggers, functions = [], [], [], []
    for i, (name, argument) in enumerate((("notes", "text"), ('team."work', "integer")), 1):
        table, column = key("table", i), key("column", i)
        tables.append(
            dict(
                id=table,
                name=name,
                columns=[
                    dict(id=column, name="order", dataType="integer", nullable=changed),
                ],
            )
        )
        relationships.append(
            dict(
                id=key("relationship", i),
                name="owner_fk",
                sourceTableId=table,
                sourceColumnIds=[column],
                targetTableId=key("table", 1),
                targetColumnIds=[key("column", 1)],
                deferrable=changed,
            )
        )
        timing = "AFTER" if changed else "BEFORE"
        relation = name.replace('"', '""')
        triggers.append(
            dict(
                id=key("trigger", i),
                definition=f'CREATE TRIGGER mark {timing} INSERT ON "{relation}" FOR EACH ROW EXECUTE FUNCTION audit()',
            )
        )
        functions.append(
            dict(
                id=key("routine", i),
                definition=f"CREATE FUNCTION label({argument}) RETURNS int LANGUAGE SQL AS $$SELECT {int(changed)}$$",
            )
        )
    if changed:
        for items in (tables, relationships, triggers, functions):
            items.reverse()
    return SchemiiDesignContent.model_validate(
        dict(
            tables=tables,
            relationships=relationships,
            triggers=triggers,
            functions=functions,
        )
    )


class AdoptionEvidence(TestCase):
    def test_names_are_scoped_and_escaped_in_values_and_order(self):
        before, after = design(changed=False), design(changed=True)
        changes = _delta(before, after)
        paths = {item.object_path: item for item in changes}
        self.assertEqual(len(paths), len(changes))
        for group, names, field in (
            ("relationships", ["notes.owner_fk", '"team.""work".owner_fk'], "deferrable"),
            ("triggers", ["notes.mark", '"team.""work".mark'], "definition"),
            ("functions", [f"label({f.identity_arguments})" for f in before.functions], "definition"),
        ):
            self.assertNotEqual(names[0], names[1])
            for name in names:
                self.assertIn(f"{group}.{name}.{field}", paths)
            order = paths[f"{group}.order"]
            self.assertEqual(order.before, names)
            self.assertEqual(order.after, names[::-1])
        self.assertIn('tables."team.""work".columns."order".nullable', paths)
        self.assertIn('tables.notes.columns."order".nullable', paths)

    def test_order_key_cannot_alias_an_object_named_order(self):
        before = design(changed=False)
        after = before.model_copy(deep=True)
        added = after.tables[0].model_copy(update={"id": "table_" + "f" * 32, "name": "order"})
        after.tables = [*reversed(after.tables), added]
        changes = {change.object_path: change for change in _delta(before, after)}
        self.assertEqual(set(changes), {"tables.order", 'tables."order"'})
        self.assertEqual(changes["tables.order"].after[-1], '"order"')

    def test_order_uses_each_revisions_own_source_table_names(self):
        before = design(changed=False)
        after = before.model_copy(deep=True)
        after.tables[0].name = "new.notes"
        after.relationships.reverse()
        changes = {change.object_path: change for change in _delta(before, after)}
        order = changes["relationships.order"]
        self.assertEqual(order.before[0], "notes.owner_fk")
        self.assertEqual(order.after[-1], '"new.notes".owner_fk')
