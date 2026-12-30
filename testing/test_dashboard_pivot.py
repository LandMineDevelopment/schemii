"""Saved-only pivot authoring, revision review and report planning."""

from copy import deepcopy
from types import SimpleNamespace

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.schemer import ai_tools, dashboard_routes
from schemii.schemer.dashboard_models import DashboardTile
from schemii.schemer.impact_models import ImpactRequest
from schemii.schemer.tile_queries import DashboardPlanning, tile_plan
from schemii.schemoo.service import document
from testing.test_calculated_measures import calculation
from testing.test_dashboard_measures import DashboardFixture, INPUT, KPI, REGION, TAG
from testing.test_model_measures import field, readable

NOTE = field("sale", "note")
LINE = field("sale", "id")
PIVOT = dict(KPI, kind="pivot", dimensions=[REGION, NOTE], limit=1)
OFF = dict(rowTotals=False, columnTotals=False, grandTotal=False)


class PivotFixture(DashboardFixture):
    def setUp(self):
        super().setUp()
        self.rules["exposedFields"].extend([NOTE, LINE])
        self.measure.update(factKey=["id"], dimensions=[REGION, NOTE])


class DashboardPivotTest(PivotFixture):
    def test_saved_axis_split_controls_subtotals_labels_and_plan_reuse(self):
        self.measure["dimensions"].append(LINE)
        self.publish()
        tile = dict(PIVOT, dimensions=[REGION, NOTE, LINE])
        saved = self.dashboard(
            dict(tile, pivot=dict(rowLevels=2)),
            dict(tile, id="other", pivot=dict(columnLevels=2, columnSubtotals=False)),
        )
        reopened = self.services.dashboards.get("author", saved.id)
        first, second = document(reopened)["tiles"]
        defaults = dict.fromkeys(OFF, True)
        self.assertEqual(
            first["pivot"],
            dict(
                defaults,
                rowLevels=2,
                columnLevels=1,
                rowSubtotals=True,
                columnSubtotals=False,
            ),
        )
        self.assertEqual(
            second["pivot"],
            dict(
                defaults,
                rowLevels=1,
                columnLevels=2,
                rowSubtotals=False,
                columnSubtotals=False,
            ),
        )
        planning = DashboardPlanning(self.services, "author", reopened)
        a = self.plan(reopened, planning=planning).document["pivot"]
        _, other = tile_plan(
            self.services, "author", reopened, "other", planning=planning
        )
        b = other.document["pivot"]
        self.assertEqual(
            (a["rowChildLabel"], a["columnLabel"]), ("Sale.note", "Sale.id")
        )
        self.assertEqual(
            (b["columnLabel"], b["columnChildLabel"]), ("Sale.note", "Sale.id")
        )
        self.assertNotIn("columnChildLabel", a)
        self.assertNotIn("rowChildLabel", b)
        self.assertTrue(a["rowSubtotals"])
        self.assertFalse(b["columnSubtotals"])
        simple = self.update(saved, PIVOT, second)
        self.assertEqual(document(simple)["tiles"][0]["pivot"], defaults)

    def test_levels_and_subtotals_are_strict_and_match_distinct_fields(self):
        for axis in ("row", "column"):
            for value in (0, 3, True, "1", 1.0, None):
                options = {axis + "Levels": value}
                with self.subTest(options=options), self.assertRaises(ValidationError):
                    DashboardTile.model_validate(dict(PIVOT, pivot=options))
            for value in (True, 0, "false", None):
                options = {axis + "Subtotals": value}
                with self.subTest(options=options), self.assertRaises(ValidationError):
                    DashboardTile.model_validate(dict(PIVOT, pivot=options))
        for dimensions in (
            [REGION, NOTE],
            [REGION, NOTE, REGION],
            [REGION, NOTE, LINE, INPUT],
        ):
            with (
                self.subTest(dimensions=dimensions),
                self.assertRaises(ValidationError),
            ):
                DashboardTile.model_validate(
                    dict(PIVOT, pivot=dict(rowLevels=2), dimensions=dimensions)
                )

    def test_save_reopen_option_changes_and_request_cache(self):
        self.publish()
        saved = self.dashboard(PIVOT, dict(PIVOT, id="other", pivot=OFF))
        reopened = self.services.dashboards.get("author", saved.id)
        first, second = document(reopened)["tiles"]
        self.assertEqual(first["pivot"], dict.fromkeys(OFF, True))
        self.assertEqual(second["pivot"], OFF)
        self.assertEqual(first["measure"], PIVOT["measure"])
        planning = DashboardPlanning(self.services, "author", reopened)
        full = self.plan(reopened, planning=planning)
        _, plain = tile_plan(
            self.services, "author", reopened, "other", planning=planning
        )
        self.assertTrue(full.document["pivot"]["rowTotals"])
        self.assertFalse(plain.document["pivot"]["rowTotals"])
        self.assertNotEqual(plain.statement.sql, full.statement.sql)
        self.assertNotIn("pivot", document(DashboardTile.model_validate(KPI)))
        edited = self.update(
            saved,
            dict(PIVOT, dimensions=[NOTE, REGION], pivot=dict(rowTotals=False)),
            second,
        )
        plan = self.plan(edited).document["pivot"]
        self.assertEqual(
            (plan["rowLabel"], plan["columnLabel"]), ("Sale.note", "Order.region")
        )
        self.assertFalse(plan["rowTotals"])
        self.assertTrue(plan["grandTotal"])

    def test_distinct_raw_axes_and_saved_reference_are_required(self):
        self.publish()
        inline = [dict(INPUT, aggregate="sum")]
        for changes in (
            dict(dimensions=[REGION]),
            dict(dimensions=[NOTE, REGION, INPUT]),
            dict(dimensions=[REGION, REGION]),
            dict(dimensions=[REGION, dict(NOTE, aggregate="count")]),
            dict(measure=None, measures=inline),
            dict(measures=inline),
            dict(timeAnalysis=REGION),
            dict(comparison=dict(kind="target", value="3", favorable="higher")),
            dict(pivot=dict(grandTotal=1)),
            dict(pivot=dict(total=True)),
            dict(kind="aggregate", pivot=OFF),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.dashboard(dict(PIVOT, **changes))
        assistant = dict(PIVOT, measures=inline)
        del assistant["measure"]
        with self.assertRaises(ValidationError):
            ai_tools.validate_action(
                dict(
                    operation="update_dashboard",
                    args=dict(self.base, expectedRevision=1, tiles=[assistant]),
                )
            )
        self.assertNotIn("PivotOptions", str(ai_tools.tool_definitions()))

    def test_refuses_unsupported_measure_calculation_unapproved_axis_and_fanout(self):
        for aggregate in ("sum", "count", "min", "max"):
            self.rules["measures"].append(
                dict(
                    self.measure,
                    id=aggregate,
                    aggregate=aggregate,
                    additivity="non_additive",
                )
            )
        self.rules["calculations"] = [
            calculation("share", "sold"),
            calculation("ratio", "sold", "count"),
        ]
        self.publish()
        for key in ("sum", "count", "min", "max", "share", "ratio"):
            with self.subTest(key=key), self.assertRaises(ApiProblem) as error:
                self.dashboard(dict(PIVOT, measure=dict(id=key, modelRevision=1)))
            self.assertEqual(error.exception.code, "invalid_pivot_measure")
        for changes, code in (
            (
                dict(measure=dict(id="sold", modelRevision=2)),
                "measure_revision_conflict",
            ),
            (dict(dimensions=[REGION, INPUT]), "invalid_measure_dimension"),
            (dict(detailFields=[TAG]), "invalid_tile_drill"),
            (
                dict(reportFilters=[dict(conditions=[dict(TAG, operator="not_null")])]),
                "invalid_model_query",
            ),
        ):
            with self.subTest(changes=changes), self.assertRaises(ApiProblem) as error:
                self.dashboard(dict(PIVOT, **changes))
            self.assertEqual(error.exception.code, code)
        self.assertFalse(self.services.dashboards.list("author"))
        saved = self.dashboard(PIVOT)
        with self.assertRaises(ApiProblem):
            ai_tools._plan_tile(SimpleNamespace(dashboard=saved), "units", {})
        self.session.inspect_readable.return_value = readable(denied="quantity")
        with self.assertRaises(ApiProblem) as drift:
            self.plan(saved)
        self.assertEqual(drift.exception.code, "model_source_drift")

    def test_proposed_removal_of_additivity_requires_repair_before_repin(self):
        self.publish()
        self.access.binding = self.access.check_operation.return_value
        self.services.admin_config.resources.maximum_model_document_bytes = 1_048_576
        saved = self.dashboard(PIVOT)
        draft = deepcopy(self.rules)
        draft["measures"][0]["additivity"] = "non_additive"
        impact = dashboard_routes.model_impact(
            self.model.id,
            ImpactRequest(expected_revision=1, definition=draft),
            self.request,
            self.principal,
        )
        issues = impact.dashboards[0].tiles[0].issues
        self.assertIn(
            ("invalid_pivot_measure", "repair", "/measure"),
            [(issue.code, issue.kind, issue.path) for issue in issues],
        )
        repair = next(i for i in issues if i.code == "invalid_pivot_measure")
        self.assertIn("average, distinct count", repair.message)
        self.assertFalse(any(issue.kind == "repin" for issue in issues))
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)

    def test_saved_average_and_text_distinct_keep_independent_plans(self):
        self.measure.update(aggregate="avg", additivity="non_additive")
        self.rules["measures"].append(
            dict(
                self.measure,
                id="notes",
                label="Distinct notes",
                input=dict(NOTE, family="text"),
                aggregate="count_distinct",
                displayFormat="auto",
            )
        )
        counts = dict(PIVOT, id="other", measure=dict(id="notes", modelRevision=1))
        for engine in ("postgresql", "sqlite"):
            with self.subTest(engine=engine):
                self.publish(engine)
                saved = self.dashboard(PIVOT, counts)
                reopened = self.services.dashboards.get("author", saved.id)
                planning = DashboardPlanning(self.services, "author", reopened)
                average = self.plan(reopened, planning=planning)
                _, distinct = tile_plan(
                    self.services, "author", reopened, "other", planning=planning
                )
                self.assertEqual(average.document["measure"]["aggregate"], "avg")
                self.assertEqual(
                    distinct.document["pivot"]["measureLabel"], "Distinct notes"
                )
                self.assertEqual(
                    distinct.statement.sql.upper().count("COUNT(DISTINCT "), 4
                )
                self.assertEqual(
                    average.statement.parameters, distinct.statement.parameters
                )

    def test_each_dialect_honors_the_same_bind_budget(self):
        def filtered(count):
            condition = dict(LINE, operator="in", value=list(range(count)))
            return dict(PIVOT, reportFilters=[dict(conditions=[condition])])

        for engine in ("postgresql", "sqlite", "duckdb"):
            with self.subTest(engine=engine):
                self.publish(engine)
                # The forced saved filter uses one parameter.
                statement = self.plan(self.dashboard(filtered(63))).statement
                self.assertEqual(statement.engine, engine)
                self.assertEqual(len(statement.parameters), 64)
                self.assertLessEqual(len(statement.sql.encode()), 8192)
                self.assertNotIn("UNION", statement.sql)
                self.assertNotIn("GROUPING SETS", statement.sql)
                with self.assertRaisesRegex(ApiProblem, "64 parameters"):
                    self.dashboard(filtered(64))

    def test_refuse_an_overlong_statement_during_save(self):
        self.publish()
        group = dict(conditions=[dict(LINE, operator="not_null")] * 32)
        with self.assertRaisesRegex(ApiProblem, "8192 SQL bytes"):
            self.dashboard(dict(PIVOT, reportFilters=[group] * 10))
        self.assertFalse(self.services.dashboards.list("author"))
