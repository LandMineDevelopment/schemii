"""Calendar reports over authorized, revision-pinned base measures."""

from datetime import date
from unittest.mock import patch

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.schemer import dashboard_routes, routes
from schemii.schemer.access import ReportCatalogs
from schemii.schemer.dashboard_models import DashboardTile
from schemii.schemoo.service import document
from testing import test_model_summary as summary
from testing.test_calculated_measures import calculation
from testing.test_dashboard_measures import INPUT, KPI, POINT, REGION, TAG
from testing.test_measure_queries import pin
from testing.test_model_impact import DAY, ImpactFixture, findings
from testing.test_model_measures import alternatives, edge, field, readable

LINE = field("sale", "id")
MONTH = dict(
    DAY,
    granularity="month",
    timezone="America/New_York",
    weekStart="monday",
    comparison="previous_period",
    runningTotal=True,
)
TREND = dict(
    KPI,
    kind="line",
    dimensions=[REGION, DAY],
    timeAnalysis=MONTH,
    detailFields=[LINE],
    reportFilters=[dict(conditions=[dict(LINE, operator="lt", value=11)])],
    limit=1,
)


def point(day="2024-02-01", region="East"):
    return dict(POINT, dimensions=[dict(REGION, value=region), dict(DAY, value=day)])


class DashboardTrendTest(ImpactFixture):
    def setUp(self):
        super().setUp()
        self.rules["exposedFields"].append(LINE)
        self.measure.update(dimensions=[REGION, DAY], factKey=["id"])

    def test_complete_filtered_buckets_comparisons_and_contributors(self):
        self.scope.update(
            **alternatives(
                dict(TAG, operator="lte", parameterId="last"),
                inputs=[dict(id="last", type="integer")],
            )
        )
        for key, aggregate in (("mean", "avg"), ("unique", "count_distinct")):
            self.rules["measures"].append(
                dict(
                    self.measure, id=key, aggregate=aggregate, additivity="non_additive"
                )
            )
        self.publish("duckdb")
        # The optional scope is forced by the measure. Two matching tags for
        # each of the first two lines must not multiply the grouped facts.
        settings = dict(
            optionalFilters=["completed"],
            selections={"completed": dict(active=False, values={"last": "14"})},
        )
        saved = self.dashboard(TREND, **settings)
        facts = summary.ModelSummaryTest()
        self.addCleanup(facts.doCleanups)
        facts.setUp()
        facts.db.execute("""
            ALTER TABLE orders ADD COLUMN day DATE;
            ALTER TABLE orders ADD COLUMN region TEXT;
            UPDATE orders SET region='East', day=CASE id
                WHEN 1 THEN DATE '2024-01-31' WHEN 2 THEN DATE '2024-02-01'
                WHEN 3 THEN DATE '2024-02-29' ELSE DATE '2024-04-10' END;
            INSERT INTO orders VALUES (1,5,'2024-01-20',NULL),(1,6,'2024-02-01',NULL),
                                      (1,7,NULL,'East');
            UPDATE lines SET quantity=0 WHERE id=1;
            UPDATE lines SET quantity=8 WHERE id=4;
            INSERT INTO lines VALUES (1,5,4,7),(1,6,5,2),(1,7,6,3),(1,8,7,200),
                                     (1,9,2,NULL),(1,10,2,300),(1,11,2,400);
            INSERT INTO tags VALUES (1,8,5,1),(1,9,6,1),(1,10,7,1),(1,11,8,1),
                                    (1,12,9,1),(1,15,10,1),(1,14,11,1);
        """)
        plan = self.plan(saved)
        self.assertEqual(plan.document["rowLimit"], 1)
        self.assertEqual(plan.document["measure"]["outputIndex"], 2)
        self.assertEqual(plan.document["parameterValues"], {"completed": {"last": 14}})
        self.assertNotIn("LIMIT", plan.statement.sql)
        jan, feb, apr = (date(2024, month, 1) for month in (1, 2, 4))
        self.assertEqual(
            facts.rows(plan),
            [
                ("East", jan, 0, None, None, None, 0),
                ("East", feb, 18, 0, 18, None, 18),
                ("East", apr, 7, None, None, None, 25),
                (None, jan, 2, None, None, None, 2),
                (None, feb, 3, 2, 1, 50, 5),
            ],
        )
        drill = self.plan(saved, selection=point())
        self.assertEqual(facts.rows(drill), [(2,), (3,), (4,)])
        self.assertEqual(
            facts.rows(self.plan(saved, selection=point(region=None))), [(7,)]
        )
        for bad in (point("2024-02-29"), point(None), dict(point(), measureIndex=1)):
            with self.assertRaises(ApiProblem) as invalid:
                self.plan(saved, selection=bad)
            self.assertEqual(invalid.exception.code, "invalid_tile_drill")
        # Two 5s on Feb 1 and one 8 on Feb 29 average to 6 across facts.
        mean = dict(
            TREND,
            measure=dict(pin(), id="mean"),
            timeAnalysis=dict(MONTH, runningTotal=False),
        )
        updated = self.update(saved, mean, **settings)
        self.assertEqual(
            facts.rows(self.plan(updated))[1], ("East", feb, 6, 0, 6, None)
        )
        distinct = dict(TREND, measure=dict(pin(), id="unique"), timeAnalysis=DAY)
        counts = self.plan(self.update(updated, distinct, **settings))
        self.assertEqual(counts.document["computedOutputs"], [])
        self.assertEqual(facts.rows(counts)[1], ("East", feb, 2))

    def test_shared_metadata_and_grants(self):
        self.publish()
        saved = self.dashboard(TREND)
        self.services.model_catalogs = ReportCatalogs(
            self.services.model_catalogs, self.access
        )
        prepared = saved, self.services, dict(edit=False, drill=True, export=False)
        args = self.request, self.principal
        with (
            patch.object(dashboard_routes, "prepare_dashboard", return_value=prepared),
            patch.object(routes, "prepare_dashboard", return_value=prepared) as prepare,
        ):
            visible = dashboard_routes.get_dashboard(saved.id, *args)
            body = routes.TileRequest(expectedRevision=1)
            plan = routes.plan_tile(saved.id, "units", body, *args)
            self.assertEqual(plan["timeAnalysis"], MONTH)
            self.assertEqual(plan["timeDimensionIndex"], 1)
            self.assertNotIn("order.", plan["grain"])
            self.assertEqual(
                plan["outputLabels"],
                [
                    "Order.region",
                    "Order.day",
                    "Units sold",
                    "Units sold · Previous period",
                    "Units sold · Change",
                    "Units sold · Change (%)",
                    "Units sold · Running total",
                ],
            )
            kinds = ["comparison", "change", "percent_change", "running_total"]
            self.assertEqual(
                plan["computedOutputs"],
                [
                    dict(outputIndex=i, measureIndex=0, kind=k)
                    for i, k in enumerate(kinds, 3)
                ],
            )
            self.assertTrue(plan["filterCoverage"]["policyApplied"])
            body.selection = point()
            drill = routes.plan_tile(saved.id, "units", body, *args)
            self.assertTrue(prepare.call_args.kwargs["drill"])
            self.assertEqual(drill["outputLabels"], ["Sale.id"])
            tile = document(visible)["tiles"][0]
            self.assertEqual(tile["timeAnalysis"], MONTH)
            self.assertEqual(tile["reportFilters"], [])
            for hidden in (
                "'measure':",
                "modelRevision",
                "quantity",
                "factKey",
                "completed",
                "status",
                "sql",
                "usedRelationships",
                "outerNodes",
                "expression",
            ):
                self.assertNotIn(hidden, str([tile, plan, drill]))
            self.session.inspect_readable.return_value = readable(denied="quantity")
            with self.assertRaises(ApiProblem) as drift:
                routes.plan_tile(saved.id, "units", body, *args)
            self.assertEqual(drift.exception.code, "model_source_drift")
            self.assertFalse(drift.exception.details)
            self.access.check.side_effect = ApiProblem(
                403, "report_access_revoked", "Revoked"
            )
            with self.assertRaisesRegex(ApiProblem, "Revoked"):
                routes.plan_tile(saved.id, "units", body, *args)

    def test_count_uses_the_output_type_even_for_a_text_input(self):
        self.rules["exposedFields"].append(field("sale", "note"))
        self.measure.update(
            aggregate="count", input=dict(table="sale", column="note", family="text")
        )
        self.rules["measures"].append(
            dict(
                self.measure,
                id="unique",
                aggregate="count_distinct",
                additivity="non_additive",
            )
        )
        self.publish()
        saved = self.dashboard(TREND)
        self.assertTrue(self.plan(saved).document["timeAnalysis"]["runningTotal"])
        distinct = dict(TREND, measure=dict(pin(), id="unique"))
        with self.assertRaisesRegex(ApiProblem, "additive"):
            self.update(saved, distinct)
        distinct["timeAnalysis"] = dict(MONTH, runningTotal=False)
        self.assertFalse(
            self.plan(self.update(saved, distinct)).document["timeAnalysis"][
                "runningTotal"
            ]
        )

    def test_pins_proof_and_unsupported_semantics_fail_closed(self):
        other_day = field("delivery", "day")
        self.rules["nodes"].append(
            dict(id="delivery", table="orders", label="Delivery")
        )
        self.rules["edges"].append(edge("delivery", "order_id"))
        self.rules["exposedFields"].append(other_day)
        self.measure["dimensions"].append(other_day)
        self.rules["measures"].extend(
            [
                dict(self.measure, id="region", dimensions=[REGION]),
                dict(self.measure, id="fixed", additivity="non_additive"),
                dict(
                    self.measure, id="mean", aggregate="avg", additivity="non_additive"
                ),
                dict(
                    self.measure,
                    id="text",
                    aggregate="min",
                    displayFormat="auto",
                    additivity="non_additive",
                    input=dict(table="sale", column="note", family="text"),
                ),
            ]
        )
        self.rules["exposedFields"].append(field("sale", "note"))
        self.rules["calculations"] = [calculation("share", "sold")]
        self.publish()
        saved = self.dashboard(TREND)
        for revision in (True, "1", 1.0):
            with self.assertRaises(ValidationError):
                self.update(saved, dict(TREND, measure=pin(revision)))
        with self.assertRaises(ValidationError):
            self.update(saved, dict(TREND, dimensions=[REGION]))
        with self.assertRaises(ApiProblem) as stale:
            self.update(saved, dict(TREND, measure=pin(2)))
        self.assertEqual(stale.exception.code, "measure_revision_conflict")
        with self.assertRaises(ApiProblem) as outside:
            self.update(saved, dict(TREND, measure=dict(pin(), id="region")))
        self.assertEqual(outside.exception.code, "invalid_measure_dimension")
        for key, reason in (
            ("share", "Calculations"),
            ("text", "numeric result"),
            ("mean", "additive"),
            ("fixed", "additive"),
        ):
            tile = dict(TREND, kind="aggregate", measure=dict(pin(), id=key))
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ApiProblem, reason) as refused,
            ):
                self.update(saved, tile)
            self.assertEqual(refused.exception.code, "invalid_time_analysis")
            legacy = saved.model_copy(
                update={"tiles": [DashboardTile.model_validate(tile)]}
            )
            with self.assertRaisesRegex(ApiProblem, reason):
                self.plan(legacy)
        with self.assertRaisesRegex(ApiProblem, "time field designated"):
            self.update(
                saved, dict(TREND, dimensions=[other_day], timeAnalysis=other_day)
            )
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)

    def test_computed_columns_fit_within_the_tile_output_limit(self):
        fields = [DAY, *(field("order", str(i)) for i in range(62))]
        for comparison, running, limit in (
            ("none", False, 63),
            ("none", True, 62),
            ("prior_year", False, 60),
            ("previous_period", True, 59),
        ):
            analysis = dict(MONTH, comparison=comparison, runningTotal=running)
            tile = dict(TREND, timeAnalysis=analysis, dimensions=fields[:limit])
            DashboardTile.model_validate(tile)
            with self.assertRaisesRegex(ValidationError, "64 output fields"):
                DashboardTile.model_validate(
                    dict(tile, dimensions=[*fields[:limit], REGION])
                )

    def test_impact_checks_proposed_additivity_before_repin(self):
        self.start()
        self.dashboard(TREND)
        self.draft["measures"][0]["additivity"] = "non_additive"
        tile = self.review(self.draft).dashboards[0].tiles[0]
        self.assertIn(("invalid_time_analysis", "/timeAnalysis"), findings(tile))
        self.assertNotIn(("measure_revision", "/measure/modelRevision"), findings(tile))

    def test_compile_weekly_prior_year_and_inline_plans(self):
        self.measure.pop("timeField")
        week = dict(
            MONTH, granularity="week", weekStart="sunday", comparison="prior_year"
        )
        tile = dict(TREND, timeAnalysis=week)
        for engine in ("postgresql", "sqlite"):
            with self.subTest(engine=engine):
                self.publish(engine)
                saved = self.dashboard(tile)
                plan = self.plan(saved)
                self.assertEqual(plan.statement.engine, engine)
                self.assertEqual(plan.document["timeAnalysis"], week)
                drill = self.plan(saved, selection=point("2024-02-04"))
                self.assertIn("2024-02-04", drill.statement.parameters)
                with self.assertRaisesRegex(ApiProblem, "bucket date"):
                    self.plan(saved, selection=point("2024-02-05"))
                inline = dict(
                    tile, measure=None, measures=[dict(INPUT, aggregate="sum")]
                )
                legacy = self.plan(self.update(saved, inline))
                self.assertEqual(
                    legacy.document["computedOutputs"], plan.document["computedOutputs"]
                )
