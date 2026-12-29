"""Offline PostgreSQL creation and migration through the registered public APIs."""

from contextlib import closing
from itertools import permutations, product
from unittest import TestCase
from unittest.mock import patch

from pglast import parse_sql

from schemii.common.admin_config import AdminConfig
from schemii.common.backends import TargetOperation
from schemii.common.backends.ddl import DDLRequest, DDLSession
from schemii.common.backends.design import (
    DesignColumn,
    DesignFunction,
    DesignRelationship,
    DesignTrigger,
    DesignType,
    DesignValidationError,
    DesignView,
    SchemiiDesignContent,
)
from schemii.common.backends.registry import BackendRegistry
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import ResolvedPostgresConnection
from schemii.common.connections.operations import OperationScope, TargetBinding
from testing.test_migration_sources import DIALECT, EMPTY, compare, table_design


def review(desired, live=EMPTY):
    """Supply synthetic inspection and emptiness evidence. Never open a database."""
    with closing(BackendRegistry.from_config(AdminConfig())) as registry:
        target = ResolvedPostgresConnection(
            id="pg_" + "1" * 32,
            name="Offline",
            revision=1,
            host="example.invalid",
            database="library",
            username="reader",
        )
        identity = registry.for_target(target).identity_for(target)
        binding = TargetBinding("author", "schemii", identity)
        scope = OperationScope(
            binding, TargetOperation.MIGRATION_REVIEW, lambda: binding
        )
        catalog = SchemaModel(
            engine="postgresql",
            namespace="books",
            database=target.database,
            objects=(),
            identity=identity,
            fingerprint="0" * 64,
        )
        with (
            registry.open(target, scope) as adapter,
            adapter.session("books") as session,
        ):
            assert isinstance(session, DDLSession)
            with (
                patch.object(session, "_review", (catalog.fingerprint, {})),
                patch.object(session, "_gateway") as gateway,
            ):
                gateway.table_emptiness.return_value = {
                    t.name: True for t in live.tables
                }
                gateway.table_column_rebuild_blockers.return_value = {}
                return session.plan_ddl(DDLRequest(catalog, live, desired))


def view(i, name, sql, kind="view"):
    return DesignView(id=f"view_{i:032x}", name=name, kind=kind, definition=sql)


def design_type(i, sql):
    return DesignType.model_validate(dict(id=f"type_{i:032x}", definition=sql))


def function(definition):
    return DesignFunction.model_validate(
        dict(id="routine_" + "1" * 32, definition=definition)
    )


def export(design, drops=False):
    return DIALECT.export_design(design, "sql", namespace="books", include_drops=drops)


def two_columns(kind="text"):
    design = table_design(kind)
    design.tables[0].columns.append(
        DesignColumn(id="column_" + "2" * 32, name="id", data_type="integer")
    )
    return design


class PostgreSQLDependencies(TestCase):
    def test_downstream_reads_see_the_final_shape_of_new_wildcards(self):
        live = two_columns()
        desired = live.model_copy(deep=True)
        desired.tables[0].columns.pop(0)
        projections = ("SELECT * FROM items", "SELECT (NULL::books.items).*")
        for field, query in product(("label", "id"), projections):
            desired.views = [
                view(1, "a", f"SELECT {field} FROM middle"),
                view(2, "middle", "SELECT q.* FROM (SELECT * FROM z) q"),
                view(3, "z", query),
            ]
            plan = review(desired, live)
            self.assertEqual(bool(plan.blockers), field == "label")
            if plan.blockers:
                self.assertIn("middle.label", plan.blockers[0].message)

    def test_function_cast_binds_its_designed_type(self):
        a = design_type(1, "CREATE DOMAIN a AS text DEFAULT books.z('draft')")
        z = design_type(2, "CREATE DOMAIN z AS text")
        design = SchemiiDesignContent(types=[a, z])
        sql = export(design)
        self.assertLess(sql.index('DOMAIN "books".z'), sql.index('DOMAIN "books".a'))
        paths = ["types.z", "types.a"]
        self.assertEqual([s.object_path for s in review(design).steps], paths)
        self.assertEqual(
            [s.object_path for s in review(EMPTY, design).steps], paths[::-1]
        )
        desired = SchemiiDesignContent(types=[a])
        for live in (design, SchemiiDesignContent(types=[z])):
            self.assertTrue(review(desired, live).blockers)

    def test_mixed_chains_in_all_orders_share_one_create_and_reverse_drop_order(self):
        views = [
            view(1, "a", "SELECT * FROM books.middle"),
            view(2, "middle", 'SELECT * FROM books."Z"', "materialized_view"),
            view(3, "Z", "SELECT 'second'::a_domain AS label"),
        ]
        types = [
            design_type(1, 'CREATE DOMAIN a_domain AS books."Middle"'),
            design_type(2, 'CREATE DOMAIN "Middle" AS Z_ENUM'),
            design_type(3, "CREATE TYPE z_enum AS ENUM ('second', 'first')"),
        ]
        paths = [
            "types.z_enum",
            "types.Middle",
            "types.a_domain",
            "views.Z",
            "views.middle",
            "views.a",
        ]
        expected = None
        for view_order in permutations(views):
            for type_order in permutations(types):
                design = SchemiiDesignContent(
                    views=list(view_order), types=list(type_order)
                )
                saved = DIALECT.export_design(design, "json")
                sql = export(design, True)
                if expected is None:
                    expected = sql
                self.assertEqual(sql, expected)
                self.assertNotIn("prerequisite", sql)
                self.assertIn("('second', 'first')", sql)
                self.assertEqual(len(parse_sql(sql)), 15)
                self.assertEqual(DIALECT.export_design(design, "json"), saved)
                for plan, order in (
                    (review(design), paths),
                    (review(EMPTY, design), paths[::-1]),
                ):
                    self.assertFalse(plan.blockers)
                    self.assertEqual([step.object_path for step in plan.steps], order)
                    self.assertEqual(
                        [step.index for step in plan.steps], list(range(1, 7))
                    )
        assert expected
        lines = [
            line
            for line in expected.splitlines()
            if line.startswith(("CREATE ", "DROP "))
        ]
        self.assertEqual(
            [line.removesuffix(";") for line in lines[:6]],
            [
                'DROP VIEW IF EXISTS "books"."a"',
                'DROP MATERIALIZED VIEW IF EXISTS "books"."middle"',
                'DROP VIEW IF EXISTS "books"."Z"',
                'DROP DOMAIN IF EXISTS "books"."a_domain"',
                'DROP DOMAIN IF EXISTS "books"."Middle"',
                'DROP TYPE IF EXISTS "books"."z_enum"',
            ],
        )
        for line, name in zip(
            lines[6:],
            ["z_enum", '"Middle"', "a_domain", '"Z"', '"middle"', '"a"'],
            strict=True,
        ):
            self.assertIn(name, line)

    def test_folded_names_nonrecursive_shadowing_and_legal_recursion(self):
        design = SchemiiDesignContent(
            views=[
                view(1, "a", "WITH x AS (SELECT * FROM X) SELECT * FROM x"),
                view(
                    2,
                    "x",
                    "WITH RECURSIVE a(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM a WHERE n<3) SELECT * FROM a",
                ),
                view(3, "X", 'WITH x AS (SELECT * FROM "books".x) SELECT * FROM x'),
            ]
        )
        sql = export(design)
        self.assertNotIn("prerequisite", sql)
        self.assertLess(sql.index('VIEW "books"."x"'), sql.index('VIEW "books"."a"'))
        self.assertLess(sql.index('VIEW "books"."x"'), sql.index('VIEW "books"."X"'))
        plan = review(design)
        self.assertFalse(plan.blockers)
        self.assertEqual(
            [step.object_path for step in plan.steps], ["views.x", "views.X", "views.a"]
        )

    def test_cycles_retain_source_and_suppress_unrelated_steps(self):
        for objects, path, code in [
            (
                dict(
                    views=[
                        view(1, "a", "SELECT * FROM b"),
                        view(2, "b", "SELECT * FROM c", "materialized_view"),
                        view(3, "c", "SELECT * FROM a"),
                    ]
                ),
                "a -> b -> c -> a",
                "dependency_cycle",
            ),
            (
                dict(
                    types=[
                        design_type(1, "CREATE DOMAIN a AS b[]"),
                        design_type(2, "CREATE DOMAIN b AS a"),
                    ]
                ),
                "a -> b -> a",
                "dependency_cycle",
            ),
            (
                dict(
                    views=[
                        view(
                            1,
                            "preview",
                            "WITH preview AS (SELECT * FROM PREVIEW) SELECT * FROM preview",
                        )
                    ]
                ),
                "preview -> preview",
                "recursive_reference",
            ),
        ]:
            design = table_design().model_copy(update=objects)
            saved = DIALECT.export_design(design, "json")
            with self.assertRaisesRegex(DesignValidationError, path):
                export(design, True)
            plan = review(design)
            self.assertFalse(plan.steps)
            self.assertEqual(plan.blockers[0].code, code)
            self.assertIn(path, plan.blockers[0].message)
            self.assertEqual(DIALECT.export_design(design, "json"), saved)

    def test_external_names_stay_in_comments_and_out_of_local_edges(self):
        source = (
            'SELECT * FROM other.preview, "Preview", shared, "a\nDROP TABLE victim;--"'
        )
        design = SchemiiDesignContent(
            views=[view(1, "preview", source)],
            types=[design_type(1, 'CREATE DOMAIN d AS other."D"[]')],
        )
        plan = review(design)
        self.assertFalse(plan.blockers)
        self.assertEqual(len(plan.steps), 2)
        for sql, count in ((export(design), 5), ("\n".join(step.sql for step in plan.steps), 2)):
            self.assertEqual(len(parse_sql(sql)), count)
            self.assertIn(source, sql)
            notes = [
                line
                for line in sql.splitlines()
                if line.startswith("-- External prerequisite")
            ]
            self.assertEqual(len(notes), 5)
            for name in [
                '"other"."preview"',
                '"Preview"',
                '"shared" on search_path',
                r'"a\nDROP TABLE victim;--"',
                '"other"."D"',
            ]:
                self.assertTrue(any(name in note for note in notes), notes)

    def test_surviving_objects_block_early_drops_even_before_a_late_replacement(self):
        live = table_design('books."Label"[]')
        live.types = [design_type(1, 'CREATE DOMAIN "Label" AS text')]
        live.views = [
            view(1, "a", "SELECT * FROM z"),
            view(2, "z", "SELECT label FROM items"),
        ]
        for updates, owner in [
            (dict(types=[]), "tables.items.columns.label"),
            (dict(tables=[]), "views.z"),
            (dict(views=live.views[:1]), "views.a"),
            (dict(views=[view(1, "a", "SELECT 1 AS label")]), "views.a"),
        ]:
            with self.subTest(owner=owner):
                result = compare(live.model_copy(update=updates), live)
                self.assertEqual(result.remaining_step_count, 0)
                self.assertEqual(result.blockers[0].object_path, owner)
                self.assertEqual(result.blockers[0].code, "dependent_object")

        for dependent, owner in [
            (
                dict(types=[*live.types, design_type(2, 'CREATE DOMAIN d AS "Label"')]),
                "types.d",
            ),
            (
                dict(
                    types=live.types,
                    views=[view(1, "v", 'SELECT NULL::"Label" AS label')],
                ),
                "views.v",
            ),
        ]:
            before = SchemiiDesignContent.model_validate(dependent)
            after = before.model_copy(update={"types": before.types[1:]})
            self.assertEqual(compare(after, before).blockers[0].object_path, owner)

    def test_column_type_prerequisites_and_independent_column_removal(self):
        live = two_columns('other."Label"[]')
        for sql in [export(live), review(live).steps[0].sql]:
            self.assertIn('-- External prerequisite: type "other"."Label"', sql)
        live.views = [view(1, "v", "SELECT label FROM ITEMS")]
        for index, blocked in [(0, True), (1, False)]:
            desired = live.model_copy(deep=True)
            desired.tables[0].columns.pop(index)
            plan = review(desired, live)
            self.assertEqual(bool(plan.blockers), blocked)
            self.assertEqual(len(plan.steps), int(not blocked))
            if blocked:
                self.assertIn("items.label", plan.blockers[0].message)

    def test_physical_rebuilds_share_cte_scope_and_identifier_folding(self):
        for query, blocked in [
            ("WITH items AS (SELECT 1) SELECT * FROM items", False),
            ("WITH items AS (SELECT * FROM ITEMS) SELECT * FROM items", True),
            ("SELECT * FROM other.items", False),
        ]:
            live = two_columns()
            live.views = [view(1, "v", query)]
            desired = live.model_copy(deep=True)
            desired.tables[0].columns.reverse()
            plan = review(desired, live)
            self.assertEqual(plan.rebuilds[0].eligible, not blocked)
            self.assertEqual(bool(plan.rebuild_table_ids), not blocked)
            if blocked:
                self.assertIn(
                    "dependent views first: v", plan.rebuilds[0].blocking_reasons[0]
                )

    def test_reorder_precedes_even_a_removed_routine(self):
        live = two_columns()
        signature = "CREATE FUNCTION f() RETURNS int LANGUAGE SQL "
        desired = live.model_copy(deep=True)
        desired.tables[0].columns.reverse()
        bodies = (
            "RETURN (SELECT length(label) FROM items)",
            "RETURN length((NULL::books.items).label)",
        )
        for body, keep in product(bodies, (True, False)):
            live.functions = [function(signature + body)]
            desired.functions = live.functions if keep else []
            plan = review(desired, live)
            self.assertFalse(plan.rebuild_table_ids)
            self.assertIn("routines first: f", plan.rebuilds[0].blocking_reasons[0])

    def test_domain_over_row_type_is_editable_but_cannot_precede_its_table(self):
        design = table_design()
        design.types = [design_type(1, "CREATE DOMAIN row_value AS items")]
        DIALECT.validate_design(design)
        with self.assertRaisesRegex(DesignValidationError, "row_value.*items"):
            export(design)
        plan = review(design)
        self.assertFalse(plan.steps)
        self.assertEqual(plan.blockers[0].object_path, "types.row_value")

    def test_replacing_and_creating_views_uses_the_new_dependencies(self):
        live = SchemiiDesignContent(views=[view(1, "a", "SELECT 1 AS n")])
        desired = SchemiiDesignContent(
            views=[view(1, "a", "SELECT * FROM z"), view(2, "z", "SELECT 2 AS n")]
        )
        plan = review(desired, live)
        self.assertFalse(plan.blockers)
        self.assertEqual(
            [(step.object_path, step.operation) for step in plan.steps],
            [("views.z", "create"), ("views.a", "replace")],
        )

    def test_rebuilds_detach_cyclic_fks_once_preserve_order_and_recheck_edits(self):
        tables = []
        for i in range(2):
            columns = [
                dict(
                    id=f"column_{2 * i + j:032x}",
                    name=name,
                    data_type="integer",
                    nullable=False,
                )
                for j, name in enumerate(("id", "parent"))
            ]
            tables.append(
                dict(
                    id=f"table_{i:032x}",
                    name=f"t{i}",
                    columns=columns,
                    keys=[
                        dict(
                            id=f"key_{i:032x}",
                            name=f"pk{i}",
                            kind="primary",
                            column_ids=[columns[0]["id"]],
                        )
                    ],
                )
            )
        live = SchemiiDesignContent.model_validate(dict(tables=tables))
        for i, source in enumerate(live.tables):
            target = live.tables[1 - i]
            live.relationships.append(
                DesignRelationship(
                    id=f"fk_{i:032x}",
                    name=f"fk{i}",
                    source_table_id=source.id,
                    source_column_ids=[source.columns[1].id],
                    target_table_id=target.id,
                    target_column_ids=[target.columns[0].id],
                    deferrable=True,
                    initially_deferred=True,
                )
            )
        live.triggers = [
            DesignTrigger.model_validate(
                dict(
                    id="trigger_" + "1" * 32,
                    definition="CREATE TRIGGER tr BEFORE UPDATE ON t0 FOR EACH ROW EXECUTE FUNCTION audit()",
                )
            )
        ]
        sql = export(live)
        self.assertLess(sql.rindex("CREATE TABLE"), sql.index("FOREIGN KEY"))
        self.assertEqual(sql.count("DEFERRABLE INITIALLY DEFERRED"), 2)
        create_order = ["table", "table", "relationship", "relationship"]
        for plan, expected in (
            (review(live), create_order),
            (review(EMPTY, live), create_order[::-1]),
        ):
            self.assertFalse(plan.blockers)
            kinds = [s.object_kind for s in plan.steps if s.object_kind != "trigger"]
            self.assertEqual(kinds, expected)
        desired = live.model_copy(deep=True)
        for table in desired.tables:
            table.columns.reverse()
        plan = review(desired, live)
        self.assertFalse(plan.blockers)
        self.assertEqual(len(plan.rebuild_table_ids), 2)
        self.assertEqual(
            [
                step.object_kind
                for step in plan.steps
                if step.object_kind in ("trigger", "relationship")
            ],
            ["relationship", "relationship", "trigger"] * 2,
        )
        self.assertEqual(
            [
                step.object_path
                for step in plan.steps
                if step.operation == "restore_in_physical_order"
            ],
            [
                f"tables.t{i}.columns.{name}"
                for name in ("parent", "id")
                for i in range(2)
            ],
        )
        for step in plan.steps:
            if step.object_kind == "relationship" and step.operation.startswith(
                "restore"
            ):
                self.assertIn("DEFERRABLE INITIALLY DEFERRED", step.sql)
        desired.relationships[0].on_delete = "CASCADE"
        desired.triggers = []
        plan = review(desired, live)
        self.assertFalse(plan.rebuild_table_ids)
        self.assertEqual([len(r.blocking_reasons) for r in plan.rebuilds], [2, 1])
