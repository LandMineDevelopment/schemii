"""Nested pivot axes use complete filtered facts for each enabled grain."""

from datetime import date

import duckdb

from schemii.common.api.errors import ApiProblem
from schemii.schemer.pivot import (
    NESTED_PIVOT_COLUMNS,
    PIVOT_COLUMNS,
    validate_pivot_row,
)
from schemii.schemer.streaming import viewer_plan
from schemii.schemer.tile_queries import (
    DashboardPlanning,
    plan_tile_output,
    tile_report_query,
)
from testing.test_dashboard_measures import INPUT, REGION
from testing.test_dashboard_pivot import LINE, NOTE, OFF, PIVOT, PivotFixture
from testing.test_model_measures import field

DAY = field("order", "day")
TENANT = field("sale", "tenant")
BOTH = dict(rowLevels=2, columnLevels=2)
NESTED = dict(PIVOT, dimensions=[REGION, DAY, NOTE, TENANT], pivot=BOTH)


class PivotGroupsTest(PivotFixture):
    def setUp(self):
        super().setUp()
        self.rules["exposedFields"].append(TENANT)
        self.measure["dimensions"] = NESTED["dimensions"]

    def test_nested_plan_budget_and_public_metadata_on_every_dialect(self):
        for engine in ("postgresql", "sqlite", "duckdb"):
            with self.subTest(engine=engine):
                self.publish(engine)
                condition = dict(LINE, operator="in", value=list(range(63)))
                tile = dict(NESTED, reportFilters=[dict(conditions=[condition])])
                plan = self.plan(self.dashboard(tile))
                self.assertEqual(plan.statement.engine, engine)
                self.assertEqual(len(plan.statement.parameters), 64)
                self.assertLessEqual(len(plan.statement.sql.encode()), 8192)
                self.assertEqual(plan.document["measure"]["outputIndex"], 2)
                view = viewer_plan(plan.document)
                self.assertEqual(view["outputLabels"], list(NESTED_PIVOT_COLUMNS))
                self.assertEqual(
                    view["pivot"],
                    dict(
                        **BOTH,
                        **dict.fromkeys(OFF, True),
                        rowSubtotals=True,
                        columnSubtotals=True,
                        maxRows=100,
                        maxColumns=32,
                        maxCells=1000,
                        rowLabel="Order.region",
                        rowChildLabel="Order.day",
                        columnLabel="Sale.note",
                        columnChildLabel="Sale.tenant",
                        measureLabel="Units sold",
                    ),
                )
                self.assertFalse(view["drillAvailable"])
                self.assertNotIn("measure", view)
                self.assertNotIn("sql", view)
                condition["value"].append(63)
                with self.assertRaisesRegex(ApiProblem, "64 parameters"):
                    self.dashboard(tile)
                with self.assertRaises(ApiProblem) as error:
                    self.dashboard(dict(NESTED, dimensions=[REGION, DAY, NOTE, INPUT]))
                self.assertEqual(error.exception.code, "invalid_measure_dimension")

    def database(self):
        self.publish("duckdb")
        self.db = duckdb.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE orders(id INTEGER PRIMARY KEY, region TEXT COLLATE NOCASE,
                                day DATE, status TEXT);
            CREATE TABLE lines(id INTEGER PRIMARY KEY, order_id INTEGER,
                               quantity INTEGER, note TEXT, tenant INTEGER);
        """)

    def execute(self, plan):
        result = self.db.execute(plan.statement.sql, plan.statement.parameters)
        self.assertEqual(
            tuple(item[0] for item in result.description), NESTED_PIVOT_COLUMNS
        )
        return result.fetchall()

    def test_each_subtotal_has_its_own_grain_before_the_preview_limit(self):
        self.database()
        # Equal inputs in the first cell, repeated children under different
        # parents, an all-NULL cell, a void order and a report-filtered fact.
        self.db.execute("""
            INSERT INTO orders VALUES
                (1,'East','2024-01-01','complete'), (2,'East','2024-01-02','complete'),
                (3,'West','2024-01-01','complete'), (4,NULL,NULL,'complete'),
                (5,'East','2024-01-01','void');
            INSERT INTO lines VALUES
                (1,1,2,'A',1), (2,1,2,'A',1), (3,1,3,'A',2), (4,1,5,'B',1),
                (5,2,7,'A',1), (6,2,11,'A',2), (7,3,13,'A',1), (8,4,NULL,NULL,NULL),
                (9,5,100,'A',1), (10,1,200,'A',1);
        """)
        condition = dict(LINE, operator="lt", value=10)
        saved = self.dashboard(
            dict(NESTED, reportFilters=[dict(conditions=[condition])])
        )
        planning = DashboardPlanning(self.services, "author", saved)
        plan = self.plan(saved, planning=planning)
        self.assertCountEqual(plan.statement.parameters, (10, "complete"))
        rows = self.execute(plan)
        extra = (
            "rowChild",
            "columnChild",
            "rowSubtotal",
            "columnSubtotal",
            "groupSubtotal",
            "rowSubtotalTotal",
            "columnSubtotalTotal",
        )
        self.assertEqual(
            NESTED_PIVOT_COLUMNS,
            (*PIVOT_COLUMNS, *extra, *(key + "IsNull" for key in extra)),
        )
        self.assertEqual(len(rows), 7)
        for row in rows:
            validate_pivot_row(row)
            self.assertEqual(row[6:9], (4, 4, 1))
            self.assertEqual(row[15:17], (0, 7))
            self.assertEqual(row[24:], tuple(int(v is None) for v in row[17:24]))
        self.assertEqual(rows[0][:6], ("East", "A", 4, 12, 24, 43))
        self.assertEqual(rows[0][17:24], (date(2024, 1, 1), 1, 11, 7, 25, 30, 38))
        self.assertEqual(rows[-1][:6], (None,) * 5 + (43,))
        self.assertEqual(rows[-1][17:24], (None,) * 7)
        self.assertEqual(rows[-1][24:], (1,) * 7)
        tile = saved.tiles[0]
        explore = tile_report_query(saved, tile).explore
        preview = plan_tile_output(planning.planner, tile, explore, bounded=True)
        self.assertEqual(self.execute(preview.render()), rows[:1])
        for index, bad in ((19, "NaN"), (24, True), (25, 1), (30, 2)):
            with self.subTest(index=index), self.assertRaises(ApiProblem):
                changed = list(rows[0])
                changed[index] = bad
                validate_pivot_row(changed)

    def test_drill_each_enabled_scope_with_ordered_parent_and_leaf_keys(self):
        self.measure.update(aggregate="count_distinct", additivity="non_additive")
        self.database()
        self.db.execute("""
            INSERT INTO orders VALUES
                (1,'East','2024-01-01','complete'),(2,'East','2024-01-02','complete'),
                (3,'West','2024-01-01','complete'),(4,'East',NULL,'void');
            INSERT INTO lines VALUES
                (1,1,2,'A',1), (2,1,2,'A',1), (3,1,3,'A',2), (4,1,5,'B',1),
                (5,2,7,'A',1), (6,2,11,'A',2), (7,3,13,'A',1), (8,1,NULL,'A',1),
                (9,4,99,'A',1), (10,1,100,'A',1);
        """)
        tile = dict(
            NESTED,
            detailFields=[LINE],
            reportFilters=[dict(conditions=[dict(LINE, operator="lt", value=10)])],
        )
        saved = self.dashboard(tile)
        first = self.execute(self.plan(saved))[0]
        self.assertEqual(first[2:6], (1, 3, 3, 6))
        self.assertEqual(first[19:24], (2, 2, 4, 5, 5))
        axes = [
            dict(field, value=value)
            for field, value in zip(
                tile["dimensions"], ["East", "2024-01-01", "A", 1], strict=True
            )
        ]

        def at(scope, keys):
            selection = dict(
                pivotScope=scope, measureIndex=0, dimensions=[axes[k] for k in keys]
            )
            return self.plan(saved, selection=selection)

        for scope, keys, ids in (
            ("cell", [0, 1, 2, 3], [1, 2]),
            ("row", [0, 1], [1, 2, 3, 4]),
            ("column", [2, 3], [1, 2, 5, 7]),
            ("rowSubtotal", [0, 2, 3], [1, 2, 5]),
            ("columnSubtotal", [0, 1, 2], [1, 2, 3]),
            ("groupSubtotal", [0, 2], [1, 2, 3, 5, 6]),
            ("rowSubtotalTotal", [0], [1, 2, 3, 4, 5, 6]),
            ("columnSubtotalTotal", [2], [1, 2, 3, 5, 6, 7]),
            ("grand", [], [1, 2, 3, 4, 5, 6, 7]),
        ):
            with self.subTest(scope=scope):
                drill = at(scope, keys)
                self.assertEqual(drill.document["pivotScope"], scope)
                rows = self.db.execute(
                    drill.statement.sql, drill.statement.parameters
                ).fetchall()
                self.assertEqual([row[0] for row in rows], ids)
        for keys in ([0, 1], [2, 0], [0, 2, 3]):
            with self.assertRaises(ApiProblem):
                at("groupSubtotal", keys)
        saved = self.update(saved, dict(tile, pivot=dict(BOTH, rowSubtotals=False)))
        with self.assertRaises(ApiProblem):
            at("groupSubtotal", [0, 2])

    def test_children_share_the_same_parent_key_even_without_parent_totals(self):
        self.measure["aggregate"] = "count"
        self.database()
        self.db.execute("""
            INSERT INTO orders VALUES (1,'East','2024-01-01','complete'),
                                      (2,'east','2024-01-02','complete');
            INSERT INTO lines VALUES (1,1,3,'A',NULL), (2,1,3,'A',NULL),
                                     (3,2,NULL,'A',NULL);
        """)
        tile = dict(NESTED, pivot=dict(BOTH, rowTotals=False))
        rows = self.execute(self.plan(self.dashboard(tile)))
        self.assertEqual([row[2] for row in rows], [2, 0])
        self.assertEqual(rows[0][0], rows[1][0])
        for row in rows:
            self.assertEqual(row[3:8], (None, 2, 2, 2, 1))
            self.assertEqual(row[18:24], (None, 2, row[2], 2, None, 2))
            self.assertEqual(row[24:], (0, 1, 0, 0, 0, 0, 0))

    def test_absent_children_and_independent_subtotal_switches(self):
        self.database()
        self.db.execute("""
            INSERT INTO orders VALUES (1,NULL,NULL,'complete');
            INSERT INTO lines VALUES (1,1,NULL,NULL,NULL);
        """)
        for dimensions, options, expected in (
            ([REGION, DAY, NOTE], dict(rowLevels=2), (1, 0, 1, 0, 0, 1, 0)),
            ([REGION, NOTE, TENANT], dict(columnLevels=2), (0, 1, 0, 1, 0, 0, 1)),
            (NESTED["dimensions"], dict(BOTH, **OFF), (1, 1, 1, 1, 1, 0, 0)),
            (
                NESTED["dimensions"],
                dict(BOTH, rowSubtotals=False),
                (1, 1, 0, 1, 0, 0, 1),
            ),
            (
                NESTED["dimensions"],
                dict(BOTH, columnSubtotals=False),
                (1, 1, 1, 0, 0, 1, 0),
            ),
        ):
            with self.subTest(options=options):
                saved = self.dashboard(
                    dict(PIVOT, dimensions=dimensions, pivot=options)
                )
                (row,) = self.execute(self.plan(saved))
                validate_pivot_row(row)
                self.assertEqual(row[17:24], (None,) * 7)
                self.assertEqual(row[24:], expected)

    def test_empty_and_sparse_overflow_use_leaf_tuples_not_parent_counts(self):
        self.database()
        plan = self.plan(self.dashboard(NESTED))
        self.assertEqual(self.execute(plan), [])
        for nr, nc in ((101, 1), (1, 33), (32, 32)):
            with self.subTest(rows=nr, columns=nc):
                self.db.execute("DELETE FROM lines; DELETE FROM orders")
                self.db.execute(
                    """
                    INSERT INTO orders
                    SELECT i, 'East', DATE '2024-01-01' + i::INT, 'complete'
                    FROM range(?) t(i)
                """,
                    [nr],
                )
                self.db.execute(
                    """
                    INSERT INTO lines SELECT i, i % ?, 1, 'A', i % ? FROM range(?) t(i)
                """,
                    [nr, nc, max(nr, nc)],
                )
                (row,) = self.execute(plan)
                self.assertEqual(row[6:9], (nr, nc, 0))
                self.assertEqual(row[15:17], (1, max(nr, nc)))
                self.assertEqual(row[17:24], (None,) * 7)
                with self.assertRaises(ApiProblem) as error:
                    validate_pivot_row(row)
                self.assertEqual(error.exception.code, "pivot_too_large")
