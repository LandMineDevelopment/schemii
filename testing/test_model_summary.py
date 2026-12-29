"""Exercise the saved-model planner on actual rows, including scope-only joins."""

import unittest
from itertools import product

import duckdb

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.registry import dialect
from schemii.common.backends.schema import SchemaColumn
from schemii.schemoo.catalog import ModelCatalog
from schemii.schemoo.models import DerivedOutput, ExploreState, ModelDefinition
from schemii.schemoo.service import QueryPlanner, document, plan_query


def model(composite, connected, scopes):
    keys = ["tenant", "id"] if composite else ["id"]
    columns, tables, nodes, edges, relations = {}, [], [], [], []
    for alias, table, fields in (
        ("order", "orders", []),
        ("line", "lines", ["order_id", "quantity"]),
        ("tag", "tags", ["line_id", "active"]),
    ):
        columns[table] = {
            name: SchemaColumn(
                name=name,
                ordinal=index,
                data_type="integer",
                family="integer",
                nullable=name.endswith("_id"),
            )
            for index, name in enumerate(["tenant", "id", *fields], 1)
        }
        tables.append(
            dict(
                name=table,
                primaryKey=keys,
                columns=[dict(name=name, equalityGroup=1) for name in columns[table]],
            )
        )
        nodes.append(dict(id=alias, table=table, label=table.title()))
        if fields:
            parent = nodes[-2]
            relations.append(
                dict(
                    id=alias,
                    sourceTable=table,
                    targetTable=parent["table"],
                    sourceNamespace="main",
                    targetNamespace="main",
                    pairs=[
                        dict(sourceColumn=fields[0] if key == "id" else key, targetColumn=key) for key in keys
                    ],
                )
            )
            edges.append(dict(id=alias + "-fk", relationshipId=alias, source=alias, target=parent["id"]))
    output = dict(id="units", label="Units", nodeId="line", column="quantity", operation="sum")
    summary = dict(kind="aggregate", source="order", groupBy=keys, outputs=[output])
    if connected:
        mapping = [dict(source="order_id" if key == "id" else key, target=key) for key in keys]
        summary.update(
            source="line",
            groupBy=[item["source"] for item in mapping],
            connection=dict(target="order", columns=mapping),
        )
    nodes.append(
        dict(id="summary", label="Summary", table="lines" if connected else "orders", derivation=summary)
    )
    catalog = ModelCatalog(
        document=dict(namespace="main", fingerprint="fixture", tables=tables, relationships=relations),
        columns=columns,
        dialect=dialect("duckdb"),
    )
    definition = ModelDefinition(root="order", nodes=nodes, edges=edges, scopes=scopes)
    return catalog, definition


def active(behavior, requirement="required"):
    condition = dict(table="tag", column="active", value=1)
    return dict(
        id=behavior,
        kind="required",
        requirement=requirement,
        rowBehavior=behavior,
        alternatives=[dict(id="on", conditions=[condition])],
    )


TAG = dict(table="tag", column="id")
TOTAL = dict(table="summary", column="units")
ORDER = dict(table="order", column="id")
QUANTITY = dict(table="line", column="quantity")


class ModelSummaryTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE orders(tenant INTEGER, id INTEGER);
            CREATE TABLE lines(tenant INTEGER, id INTEGER, order_id INTEGER, quantity INTEGER);
            CREATE TABLE tags(tenant INTEGER, id INTEGER, line_id INTEGER, active INTEGER);
            INSERT INTO orders VALUES (1,1), (1,2), (1,3), (1,4);
            INSERT INTO lines VALUES (1,1,1,5), (1,2,2,5), (1,3,2,5), (1,4,3,7);
            INSERT INTO tags VALUES (1,1,1,1), (1,2,1,1), (1,3,2,1), (1,4,2,1),
                                    (1,5,3,1), (1,6,4,0), (1,7,NULL,1);
        """)

    def rows(self, plan):
        return self.db.execute(plan.statement.sql, plan.statement.parameters).fetchall()

    def test_scope_does_not_repeat_facts_inside_summary(self):
        matched = [(1, 5), (2, 5), (3, 10), (4, 10), (5, 10)]
        for composite in (False, True):
            if composite:
                # Both halves of each relationship are needed to isolate this order.
                self.db.execute("""
                    INSERT INTO orders VALUES (2,1);
                    INSERT INTO lines VALUES (2,1,1,25);
                    INSERT INTO tags VALUES (2,8,1,1);
                """)
                matched.append((8, 25))
            for root, connected, behavior, requirement in product(
                ("order", "tag"),
                (False, True),
                ("keep_unmatched", "require_matching"),
                ("required", "optional"),
            ):
                with self.subTest(
                    root=root,
                    composite=composite,
                    connected=connected,
                    behavior=behavior,
                    requirement=requirement,
                ):
                    catalog, definition = model(composite, connected, [active(behavior, requirement)])
                    explore = ExploreState(
                        root=root, fields=[TAG, TOTAL], selections={behavior: dict(active=True)}
                    )
                    plan = plan_query(catalog, definition, explore)
                    self.assertEqual(plan.document["activeScopes"], [behavior])
                    expected = matched.copy()
                    if root == "tag":
                        expected.append((7, None))  # The active tag itself has no line.
                    elif behavior == "keep_unmatched":
                        expected.extend([(None, 7), (None, None)])
                    self.assertCountEqual(self.rows(plan), expected)

    def test_unselected_optional_scope_keeps_detail_and_equal_facts(self):
        catalog, definition = model(False, False, [active("keep_unmatched", "optional")])
        plan = plan_query(catalog, definition, ExploreState(fields=[TAG, TOTAL]))
        self.assertEqual(plan.document["activeScopes"], [])
        self.assertCountEqual(
            self.rows(plan),
            [
                (1, 5),
                (2, 5),
                (3, 10),
                (4, 10),
                (5, 10),
                (6, 7),
                (None, None),
            ],
        )

    def test_source_filter_and_membership_still_constrain_their_own_rows(self):
        scope = dict(
            id="lines",
            kind="conditional",
            alternatives=[
                dict(id="limited", conditions=[dict(table="line", column="id", operator="ne", value=3)])
            ],
        )
        catalog, definition = model(False, False, [active("keep_unmatched"), scope])
        # The report tests tag membership independently of the summary. The
        # prefilter must still exclude the inactive tag on the third order.
        membership = dict(mode="exists", conditions=[dict(table="tag", column="id", operator="not_null")])
        explore = ExploreState(fields=[ORDER, TOTAL], reportFilters=[membership])
        plan = plan_query(catalog, definition, explore)
        self.assertCountEqual(self.rows(plan), [(1, 5), (2, 5)])
        self.assertEqual(plan.document["activeScopes"], ["keep_unmatched", "lines"])

    def test_scope_only_join_does_not_multiply_direct_measures_or_drill_rows(self):
        catalog, definition = model(False, False, [active("keep_unmatched")])
        planner = QueryPlanner(catalog, definition)
        measure = dict(QUANTITY, aggregate="sum")
        for field in (TOTAL, measure):
            with self.subTest(field=field):
                explore = ExploreState(fields=[ORDER, field])
                plan = planner.plan(explore).render()
                self.assertCountEqual(self.rows(plan), [(1, 5), (2, 10), (3, 7), (4, None)])
                self.assertIn("tag", plan.document["requiredNodes"])
                self.assertNotIn("tag", plan.document["outerNodes"])
                if field == measure:
                    drill = planner.plan(
                        ExploreState(fields=[ORDER, QUANTITY]),
                        participation_fields=[ORDER, measure],
                        scope_outer_nodes=plan.document["outerNodes"],
                    ).render()
                    self.assertCountEqual(self.rows(drill), [(1, 5), (2, 5), (2, 5), (3, 7), (4, None)])

    def test_tag_prefilter_keeps_unselected_line_match_as_membership(self):
        line = dict(table="line", column="id")
        matching = dict(
            id="has-line",
            kind="required",
            rowBehavior="require_matching",
            alternatives=[dict(id="any", conditions=[dict(line, operator="not_null")])],
        )
        for connected in (False, True):
            with self.subTest(connected=connected):
                catalog, definition = model(True, connected, [active("keep_unmatched"), matching])
                plan = plan_query(catalog, definition, ExploreState(fields=[ORDER, TOTAL]))
                self.assertCountEqual(self.rows(plan), [(1, 5), (2, 10), (3, 7)])
                self.assertEqual(plan.document["outerNodes"], ["order", "summary"])
                self.assertEqual(plan.document["activeScopes"], ["keep_unmatched", "has-line"])

                # Selecting the line makes both occurrences of order 2 intentional.
                detail = plan_query(catalog, definition, ExploreState(fields=[ORDER, line, TOTAL]))
                self.assertCountEqual(self.rows(detail), [(1, 1, 5), (2, 2, 10), (2, 3, 10), (3, 4, 7)])

    def test_matching_null_requires_a_real_related_row(self):
        self.db.execute("UPDATE lines SET quantity = NULL WHERE id = 4")
        line = dict(table="line", column="id")
        for connected, condition in product(
            (False, True), (dict(QUANTITY, operator="is_null"), dict(QUANTITY, value=7, allowNull=True))
        ):
            with self.subTest(connected=connected, condition=condition):
                rule = dict(
                    id="matching",
                    kind="required",
                    rowBehavior="require_matching",
                    alternatives=[dict(id="null", conditions=[condition])],
                )
                catalog, definition = model(True, connected, [active("keep_unmatched"), rule])
                # Order 3 has a real NULL quantity. Order 4 has no line.
                for fields, expected in (
                    ([ORDER, TOTAL], [(3, None)]),
                    ([ORDER, line, TOTAL], [(3, 4, None)]),
                    ([ORDER, dict(line, aggregate="count")], [(3, 1)]),
                ):
                    query = plan_query(catalog, definition, ExploreState(fields=fields))
                    self.assertEqual(self.rows(query), expected)

    def test_matching_scopes_share_each_line_but_report_groups_are_independent(self):
        self.db.execute("UPDATE lines SET quantity = 7 WHERE id = 3")
        by_id = dict(table="line", column="id", value=2)
        by_quantity = dict(QUANTITY, value=7)
        matches = [
            dict(
                id=condition["column"],
                kind="required",
                rowBehavior="require_matching",
                alternatives=[dict(id="yes", conditions=[condition])],
            )
            for condition in (by_id, by_quantity)
        ]
        for connected, prefilter in product((False, True), repeat=2):
            with self.subTest(connected=connected, prefilter=prefilter):
                base = [active("keep_unmatched")] if prefilter else []
                catalog, definition = model(True, connected, [*base, *matches])
                for fields, expected in (
                    ([ORDER, TOTAL], []),
                    ([dict(ORDER, aggregate="count_distinct")], [(0,)]),
                ):
                    plan = plan_query(catalog, definition, ExploreState(fields=fields))
                    self.assertEqual(self.rows(plan), expected)
                catalog, definition = model(True, connected, base)
                groups = [dict(mode="exists", conditions=[c]) for c in (by_id, by_quantity)]
                query = ExploreState(fields=[ORDER, TOTAL], reportFilters=groups)
                self.assertEqual(self.rows(plan_query(catalog, definition, query)), [(2, 12)])

    def test_shared_line_alias_cannot_repeat_a_projected_summary_unnoticed(self):
        line = dict(table="line", column="id")

        def rule(name, behavior, operator, value):
            condition = dict(line, operator=operator, value=value)
            return dict(
                id=name,
                kind="required",
                rowBehavior=behavior,
                alternatives=[dict(id="on", conditions=[condition])],
            )

        scopes = [
            rule("positive", "keep_unmatched", "gt", 0),
            rule("early", "require_matching", "lt", 4),
            rule("late", "require_matching", "gt", 1),
        ]
        catalog, definition = model(True, True, scopes)
        with self.assertRaisesRegex(ApiProblem, "Summary.Units.*Orders → Lines.*line-fk") as caught:
            plan_query(catalog, definition, ExploreState(fields=[ORDER, TOTAL]))
        self.assertEqual(caught.exception.code, "invalid_model_query")
        detail = plan_query(catalog, definition, ExploreState(fields=[ORDER, line, TOTAL]))
        self.assertCountEqual(self.rows(detail), [(2, 2, 10), (2, 3, 10)])
        grouped = ExploreState(fields=[TOTAL, dict(ORDER, aggregate="count_distinct")])
        self.assertEqual(self.rows(plan_query(catalog, definition, grouped)), [(10, 1)])

    def test_shared_matching_alias_refuses_unproved_grain_with_path(self):
        # Matching scopes reuse an outer alias. Dropping it can change which
        # related record must satisfy the combination of predicates.
        scopes = [active("keep_unmatched"), active("require_matching")]
        catalog, definition = model(True, False, scopes)
        with self.assertRaisesRegex(ApiProblem, "SUM.*Lines → Tags"):
            plan_query(catalog, definition, ExploreState(fields=[dict(QUANTITY, aggregate="sum")]))
        for connected, operation in product((False, True), ("count", "sum", "avg", "list")):
            with self.subTest(connected=connected, operation=operation):
                catalog, definition = model(True, connected, scopes)
                definition.nodes[-1].derivation.outputs[0].operation = operation
                explore = ExploreState(fields=[TAG, TOTAL])
                before = document(definition)
                with self.assertRaisesRegex(
                    ApiProblem, operation.upper() + ".*Lines → Tags.*tag-fk"
                ) as caught:
                    plan_query(catalog, definition, explore)
                self.assertEqual(caught.exception.code, "invalid_model_query")
                self.assertEqual(document(definition), before)

    def test_selected_output_can_also_add_a_multiplying_branch(self):
        catalog, definition = model(False, False, [])
        summary = definition.nodes[-1].derivation
        summary.outputs.append(
            DerivedOutput(id="tags", label="Tag count", nodeId="tag", column="id", operation="count")
        )
        tags = dict(table="summary", column="tags")
        plan = plan_query(catalog, definition, ExploreState(fields=[ORDER, tags]))
        self.assertCountEqual(self.rows(plan), [(1, 2), (2, 3), (3, 1), (4, 0)])
        with self.assertRaisesRegex(ApiProblem, "SUM.*Orders → Lines → Tags"):
            plan_query(catalog, definition, ExploreState(fields=[TOTAL, tags]))

    def test_selected_detail_and_repetition_invariant_outputs_remain_available(self):
        scopes = [active("keep_unmatched"), active("require_matching")]
        catalog, definition = model(False, False, scopes)
        for operation, expected in (("min", 5), ("max", 5), ("count_distinct", 1)):
            with self.subTest(operation=operation):
                definition.nodes[-1].derivation.outputs[0].operation = operation
                plan = plan_query(catalog, definition, ExploreState(fields=[TAG, TOTAL]))
                self.assertCountEqual(self.rows(plan), [(tag, expected) for tag in range(1, 6)])
        # A selected join can intentionally repeat a direct measure and still
        # carries the existing warning.
        explore = ExploreState(fields=[TAG, dict(QUANTITY, aggregate="sum")])
        plan = plan_query(catalog, definition, explore)
        self.assertCountEqual(self.rows(plan), [(tag, 5) for tag in range(1, 6)])
        self.assertEqual(plan.document["repetitionDiagnostics"][0]["relationships"][0]["id"], "tag-fk")


if __name__ == "__main__":
    unittest.main()
