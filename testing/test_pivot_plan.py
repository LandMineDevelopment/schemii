"""Execute generated statements, including the count-only oversize path."""

import duckdb

from schemii.common.api.errors import ApiProblem
from schemii.schemer.pivot import PIVOT_COLUMNS, validate_pivot_row
from schemii.schemer.tile_queries import (
    DashboardPlanning,
    plan_tile_output,
    tile_report_query,
)
from testing.test_dashboard_measures import TAG
from testing.test_dashboard_pivot import LINE, OFF, PIVOT, PivotFixture
from testing.test_model_measures import alternatives


class PivotPlanTest(PivotFixture):
    def setUp(self):
        super().setUp()
        self.db = duckdb.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE orders(id INTEGER PRIMARY KEY, region TEXT, status TEXT);
            CREATE TABLE lines(id INTEGER PRIMARY KEY, order_id INTEGER, quantity BIGINT, note TEXT);
            CREATE TABLE tags(id INTEGER PRIMARY KEY, line_id INTEGER);
        """)

    def execute(self, plan):
        statement = plan.statement
        result = self.db.execute(statement.sql, statement.parameters)
        self.assertEqual(tuple(item[0] for item in result.description), PIVOT_COLUMNS)
        return result.fetchall()

    def test_complete_grains_preserve_authorized_scope_binds_and_null_axes(self):
        self.measure["label"] = "Units\nsold"
        self.scope.update(
            **alternatives(
                dict(TAG, operator="gte", parameterId="minimum"),
                inputs=[dict(id="minimum", type="integer")],
            )
        )
        self.rules["scopes"].append(
            dict(
                id="eligible",
                kind="conditional",
                rowBehavior="require_matching",
                **alternatives(self.condition),
            )
        )
        self.publish("duckdb")
        saved = self.dashboard(
            dict(
                PIVOT,
                reportFilters=[dict(conditions=[dict(LINE, operator="lt", value=10)])],
            ),
            optionalFilters=["completed"],
            selections=dict(completed=dict(active=False, values=dict(minimum="11"))),
        )
        # Two matching tags for line 1 and two equal facts in East/A. Three
        # large amounts are excluded by three independent filter mechanisms.
        self.db.execute("""
            INSERT INTO orders VALUES (1,'East','complete'),(2,'West','complete'),
                (3,NULL,'complete'),(4,'Total','complete'),(5,'Closed','void');
            INSERT INTO lines VALUES (1,1,4,'A'),(2,1,4,'A'),(3,1,3,''),
                (4,2,0,'A'),(5,2,5,NULL),(6,3,-2,'A'),(7,3,NULL,NULL),
                (8,4,NULL,'No value'),(9,5,100,'A'),(10,1,200,'A'),(0,1,400,'A');
            INSERT INTO tags SELECT id+10,id FROM lines WHERE id>0;
            INSERT INTO tags VALUES (50,1),(1,0);
        """)
        planning = DashboardPlanning(self.services, "author", saved)
        full = self.plan(saved, planning=planning)
        tile = saved.tiles[0]
        explore = tile_report_query(saved, tile).explore
        grouped = planning.planner.plan(explore, bounded=False).render()
        self.assertEqual(full.statement.parameters, grouped.statement.parameters)
        self.assertCountEqual(full.statement.parameters, ("complete", 10, 11))
        self.assertEqual(full.scope_inputs, grouped.scope_inputs)
        for key in (
            "measure",
            "outerNodes",
            "parameterValues",
            "activeScopes",
            "usedRelationships",
        ):
            self.assertEqual(full.document[key], grouped.document[key])
        self.assertNotIn("tag", full.document["outerNodes"])
        self.assertEqual(
            full.document["filterCoverage"]["prompts"][0]["appliedInputIds"],
            ["minimum"],
        )
        self.assertEqual(full.document["pivot"]["measureLabel"], "Units sold")
        self.assertNotIn("quantity", str(full.document["pivot"]))
        self.assertNotIn("order.region", full.document["grain"])
        self.assertEqual(full.document["outputLabels"], list(PIVOT_COLUMNS))

        rows = self.execute(full)
        for record in rows:
            validate_pivot_row(record)
            self.assertEqual(record[6:9], (4, 4, 1))
            self.assertEqual(record[9:15], tuple(int(v is None) for v in record[:6]))
            self.assertEqual(record[15:], (0, 7))
        self.assertEqual(
            [r[:6] for r in rows],
            [
                ("East", "", 3, 11, 3, 14),
                ("East", "A", 8, 11, 6, 14),
                ("Total", "No value", None, None, None, 14),
                ("West", "A", 0, 5, 6, 14),
                ("West", None, 5, 5, 5, 14),
                (None, "A", -2, -2, 6, 14),
                (None, None, None, -2, 5, 14),
            ],
        )
        bounded = plan_tile_output(planning.planner, tile, explore, bounded=True)
        self.assertEqual(self.execute(bounded.render()), rows[:1])

    def test_all_null_group_and_large_exact_sum(self):
        self.publish("duckdb")
        plan = self.plan(self.dashboard(PIVOT))
        self.db.execute("""
            INSERT INTO orders VALUES (1,NULL,'complete');
            INSERT INTO lines VALUES (1,1,NULL,NULL)
        """)
        (row,) = self.execute(plan)
        self.assertEqual(row[:6], (None,) * 6)
        self.assertEqual(row[8:16], (1, 1, 1, 1, 1, 1, 1, 0))
        validate_pivot_row(row)
        self.db.execute("""
            INSERT INTO lines VALUES (2,1,9007199254740992,NULL),(3,1,1,NULL)
        """)
        (row,) = self.execute(plan)
        self.assertEqual(row[2:6], (9007199254740993,) * 4)
        validate_pivot_row(row)

    def test_weighted_averages_and_overlapping_distinct_values_at_each_grain(self):
        # Equal inputs repeat within East/A and overlap both axes. The last
        # two facts fail the forced measure scope and report filter respectively.
        self.db.execute("""
            INSERT INTO orders VALUES (1,'East','complete'),(2,'West','complete'),
                (3,NULL,'complete'),(4,'Other','void');
            INSERT INTO lines VALUES (1,1,1,'A'),(2,1,1,'A'),(3,1,5,'A'),
                (4,1,NULL,'A'),(5,1,5,'B'),(6,2,5,'A'),(7,2,7,'A'),(8,2,9,'B'),
                (9,3,NULL,NULL),(10,4,100,'A'),(11,1,200,'A');
        """)
        tile = dict(
            PIVOT,
            reportFilters=[dict(conditions=[dict(LINE, operator="lt", value=11)])],
        )
        for operation, expected in (
            (
                "avg",
                [
                    ("East", "A", 7 / 3, 3, 19 / 5, 33 / 7),
                    ("East", "B", 5, 3, 7, 33 / 7),
                    ("West", "A", 6, 7, 19 / 5, 33 / 7),
                    ("West", "B", 9, 7, 7, 33 / 7),
                    (None, None, None, None, None, 33 / 7),
                ],
            ),
            (
                "count_distinct",
                [
                    ("East", "A", 2, 2, 3, 4),
                    ("East", "B", 1, 2, 2, 4),
                    ("West", "A", 2, 3, 3, 4),
                    ("West", "B", 1, 3, 2, 4),
                    (None, None, 0, 0, 0, 4),
                ],
            ),
        ):
            with self.subTest(operation=operation):
                self.measure.update(aggregate=operation, additivity="non_additive")
                self.publish("duckdb")
                saved = self.dashboard(tile)
                planning = DashboardPlanning(self.services, "author", saved)
                full = self.plan(saved, planning=planning)
                rows = self.execute(full)
                self.assertEqual([row[:6] for row in rows], expected)
                for row in rows:
                    validate_pivot_row(row)
                    self.assertEqual(row[9:15], tuple(int(v is None) for v in row[:6]))
                pivot = saved.tiles[0]
                explore = tile_report_query(saved, pivot).explore
                preview = plan_tile_output(
                    planning.planner, pivot, explore, bounded=True
                )
                self.assertEqual(self.execute(preview.render()), rows[:1])

    def test_count_ignores_null_inputs_and_optional_totals_keep_fixed_positions(self):
        self.measure["aggregate"] = "count"
        self.publish("duckdb")
        self.db.execute("""
            INSERT INTO orders VALUES (1,'A','complete');
            INSERT INTO lines VALUES (1,1,NULL,'x'),(2,1,0,'y'),(3,1,0,'y');
        """)
        for options in (
            OFF,
            dict(rowTotals=False),
            dict(columnTotals=False, grandTotal=False),
        ):
            with self.subTest(options=options):
                rows = self.execute(
                    self.plan(self.dashboard(dict(PIVOT, pivot=options)))
                )
                self.assertEqual([r[:3] for r in rows], [("A", "x", 0), ("A", "y", 2)])
                for row in rows:
                    validate_pivot_row(row)
                    self.assertEqual(
                        row[3:6],
                        tuple(
                            value if options.get(key, True) else None
                            for key, value in zip(OFF, (2, row[2], 2))
                        ),
                    )
                    self.assertEqual(row[11:15], (0, 0, 0, 0))

    def test_empty_exact_limits_and_sparse_oversize_return_no_partial_data(self):
        self.publish("duckdb")
        saved = self.dashboard(PIVOT)
        plan = self.plan(saved)
        self.assertEqual(self.execute(plan), [])
        for nr, nc, allowed in (
            (100, 10, True),
            (1, 32, True),
            (101, 1, False),
            (1, 33, False),
            (32, 32, False),
        ):
            with self.subTest(rows=nr, columns=nc):
                # A real NULL contributes one key to each axis. Use only a
                # sparse diagonal for the refused cross-product case.
                self.db.execute("DELETE FROM lines; DELETE FROM orders")
                self.db.execute(
                    """
                    INSERT INTO orders
                    SELECT i, CASE WHEN i>0 THEN i::TEXT END, 'complete' FROM range(?) t(i)
                """,
                    [nr],
                )
                count = nr * nc if allowed else max(nr, nc)
                self.db.execute(
                    """
                    INSERT INTO lines
                    SELECT i, i % ?, 1, CASE WHEN c>0 THEN c::TEXT END
                    FROM (SELECT i, (i // ?) % ? AS c FROM range(?) t(i)) AS src
                """,
                    [nr, nr if allowed else 1, nc, count],
                )
                rows = self.execute(plan)
                self.assertEqual(rows[0][6:8], (nr, nc))
                self.assertEqual(rows[0][16], count)
                if allowed:
                    self.assertEqual(len(rows), count)
                    validate_pivot_row(rows[-1])
                    self.assertEqual(rows[-1][5], count)
                else:
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0][:6], (None,) * 6)
                    self.assertEqual((rows[0][8], rows[0][15]), (0, 1))
                    with self.assertRaises(ApiProblem) as error:
                        validate_pivot_row(rows[0])
                    self.assertEqual(error.exception.code, "pivot_too_large")

    def test_reject_invalid_delivery_without_rounding_exact_results(self):
        row = [
            "a",
            None,
            "9007199254740993.05",
            4,
            None,
            -1,
            1,
            1,
            1,
            0,
            1,
            0,
            0,
            1,
            0,
            0,
            1,
        ]
        validate_pivot_row(row)
        for index, value in (
            (2, "NaN"),
            (3, float("inf")),
            (5, True),
            (8, 0),
            (9, 1),
            (10, False),
            (11, 1),
            (12, 1),
            (16, 2),
        ):
            with self.subTest(index=index), self.assertRaises(ApiProblem):
                changed = row.copy()
                changed[index] = value
                validate_pivot_row(changed)
        row[2] = "'-12.35"
        validate_pivot_row(row, export=True)
        with self.assertRaises(ApiProblem):
            validate_pivot_row(row)
