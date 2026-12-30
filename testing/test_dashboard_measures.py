"""Saved Schemer measures through author, viewer and report request boundaries."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import duckdb
from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.schemer import ai_tools, dashboard_routes, routes, streaming
from schemii.schemer.access import ReportCatalogs
from schemii.schemer.dashboard_models import DashboardCreate, DashboardUpdate
from schemii.schemer.dashboard_store import InMemoryDashboardRepository
from schemii.schemer.models import ReportQuery
from schemii.schemer.service import report_plan
from schemii.schemer.tile_queries import DashboardPlanning, tile_plan
from schemii.schemoo.models import ModelUpdate
from schemii.schemoo.service import document
from testing import test_model_measures as fixtures
from testing.test_measure_queries import pin

REGION = fixtures.field("order", "region")
INPUT = fixtures.field("sale", "quantity")
TAG = fixtures.field("tag", "id")
KPI = dict(id="units", kind="kpi", title="Volume", measure=pin())
INLINE = dict(
    id="units", kind="kpi", title="Volume", measures=[dict(INPUT, aggregate="sum")]
)
POINT = dict(dimensions=[], measureIndex=0)


class DashboardFixture(fixtures.ModelFixture):
    def publish(self, engine="postgresql"):
        if engine != "postgresql":
            self.connect(engine)
        self.model = self.create()
        self.access.product = "schemer"
        self.access.operation = TargetOperation.REPORT_READ
        self.access.check_operation.return_value = replace(
            self.binding, product="schemer"
        )
        self.access.actor = "author"
        self.access.profile.id = self.connection
        self.access.current_model.return_value = self.model
        self.services.report_access = self.access
        self.services.dashboards = InMemoryDashboardRepository(self.repository)
        self.services.admin_config = self.request.app.state.admin_config
        self.services.admin_config.console.maximum_statements_per_run = 20
        self.session.reset_mock()
        self.base = dict(name="Sales", modelId=self.model.id, modelRevision=1)
        for module in (dashboard_routes, routes):
            scoped = patch.object(
                module, "owned_report_services", return_value=self.services
            )
            scoped.start()
            self.addCleanup(scoped.stop)

    def dashboard(self, *tiles, **kwargs):
        body = DashboardCreate.model_validate(dict(self.base, tiles=tiles, **kwargs))
        return dashboard_routes.create_dashboard(body, self.request, self.principal)

    def update(self, saved, *tiles, **kwargs):
        body = DashboardUpdate.model_validate(
            dict(self.base, tiles=tiles, expectedRevision=saved.revision, **kwargs)
        )
        return dashboard_routes.update_dashboard(
            saved.id, body, self.request, self.principal
        )

    def plan(self, saved, **options):
        return tile_plan(self.services, "author", saved, "units", **options)[1]


class DashboardMeasuresTest(DashboardFixture):
    def test_author_pin_limits_legacy_replacement_and_assistant_boundary(self):
        self.publish()
        saved = self.dashboard(KPI)
        self.assertEqual(document(saved)["tiles"][0]["measure"], pin())
        self.session.inspect_readable.assert_called_once()
        plan = self.plan(saved)
        self.assertTrue(plan.document["scalar"])
        self.assertFalse(plan.document["drillAvailable"])
        self.assertEqual(plan.document["outputLabels"], ["Units sold"])
        self.assertEqual(
            plan.document["measure"]["grain"], dict(table="sale", keyCount=2)
        )
        self.assertNotIn("tenant", plan.document["sql"])
        with self.assertRaisesRegex(ApiProblem, "detail columns"):
            self.plan(saved, selection=POINT)
        with self.assertRaisesRegex(ApiProblem, "64 distinct"):
            self.dashboard(
                dict(
                    KPI,
                    detailFields=[fixtures.field("sale", str(i)) for i in range(64)],
                )
            )
        for changes in (
            dict(measures=INLINE["measures"]),
            dict(kind="detail", detailFields=[INPUT]),
            dict(
                kind="aggregate",
                dimensions=[fixtures.field("sale", str(i)) for i in range(64)],
            ),
            dict(measure=dict(pin(), aggregate="count")),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.dashboard(dict(KPI, **changes))
        with self.assertRaises(ApiProblem) as non_date:
            self.dashboard(
                dict(KPI, kind="bar", dimensions=[REGION], timeAnalysis=REGION)
            )
        self.assertEqual(non_date.exception.code, "invalid_time_analysis")
        for ref in (pin(2), dict(pin(), id="calculation")):
            with self.assertRaises(ApiProblem):
                self.dashboard(dict(KPI, measure=ref))
        with self.assertRaises(ValidationError):
            ai_tools.validate_action(
                dict(
                    operation="update_dashboard",
                    args=dict(self.base, expectedRevision=1, tiles=[KPI]),
                )
            )
        self.assertNotIn("MeasureReference", str(ai_tools.tool_definitions()))
        for replacement in ([INLINE], []):
            with self.assertRaisesRegex(ApiProblem, "explicitly"):
                self.update(saved, *replacement)
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
        cleared = self.update(saved, dict(INLINE, measure=None))
        self.assertNotIn("measure", document(cleared)["tiles"][0])
        self.assertTrue(self.plan(cleared).document["scalar"])

    def test_delete_pinned_tile_requires_exact_intent_in_one_revision(self):
        self.publish()
        other = dict(INLINE, id="other")
        saved = self.dashboard(KPI, other)
        self.assertNotIn("removedMeasureTileIds", str(ai_tools.tool_definitions()))
        for ids in ([], ["other"], ["units", "other"], ["units", "units"]):
            with self.assertRaisesRegex(ApiProblem, "explicitly"):
                self.update(saved, other, removedMeasureTileIds=ids)
        with self.assertRaisesRegex(ApiProblem, "explicitly"):
            self.update(saved, KPI, other, removedMeasureTileIds=["units"])
        result = self.update(saved, other, removedMeasureTileIds=["units"])
        self.assertEqual(result.revision, saved.revision + 1)
        self.assertEqual(result.tiles, [saved.tiles[1]])
        self.assertNotIn("removedMeasureTileIds", document(result))
        with self.assertRaises(ApiProblem):
            self.update(saved, other, removedMeasureTileIds=["units"])

    def test_real_contributors_preserve_membership_null_groups_and_equal_composite_facts(
        self,
    ):
        self.scope.update(
            **fixtures.alternatives(
                dict(TAG, operator="gte", parameterId="start"),
                inputs=[dict(id="start", type="integer")],
            )
        )
        self.rules["measures"].append(
            dict(self.measure, id="count", label="Facts", aggregate="count")
        )
        self.publish("duckdb")
        members = [dict(mode="exists", conditions=[dict(TAG, operator="lt", value=10)])]
        grouped = dict(
            KPI,
            kind="bar",
            dimensions=[REGION],
            detailFields=[INPUT],
            reportFilters=members,
        )
        counted = dict(grouped, id="other", measure=dict(pin(), id="count"))
        saved = self.dashboard(grouped, counted, optionalFilters=["completed"])
        self.assertEqual(saved.selections, {})
        with self.assertRaises(ApiProblem) as prompt:
            self.plan(saved)
        self.assertEqual(prompt.exception.details["parameterId"], "start")
        choice = dict(completed=dict(active=False, values={"start": "4"}))
        planning = DashboardPlanning(self.services, "author", saved)
        self.session.reset_mock()
        total = self.plan(saved, selections=choice, planning=planning)
        count = tile_plan(
            self.services,
            "author",
            saved,
            "other",
            selections=choice,
            planning=planning,
        )[1]
        self.assertEqual(total.document["measure"]["outputIndex"], 1)
        projected = streaming.viewer_plan(total.document)
        self.assertFalse(projected["drillAvailable"])
        self.assertEqual(projected["grain"], "Grouped by the displayed dimensions")
        self.assertNotIn("measure", projected)
        self.assertTrue(streaming.viewer_plan(total.document, can_drill=True)["drillAvailable"])
        self.assertEqual(total.document["parameterValues"], {"completed": {"start": 4}})
        self.assertNotIn("tag", total.document["outerNodes"])
        point = dict(POINT, dimensions=[dict(REGION, value=None)])
        drill = self.plan(saved, selections=choice, selection=point, planning=planning)
        self.session.inspect_readable.assert_called_once()
        self.session.inspect_catalog.assert_not_called()
        self.assertFalse(saved.selections)
        for bad in (
            dict(point, componentIndex=0),
            dict(point, measureIndex=1),
            dict(point, dimensions=[dict(TAG, value=1)]),
        ):
            with self.assertRaises(ApiProblem):
                self.plan(saved, selections=choice, selection=bad)
        with duckdb.connect(":memory:") as db:
            db.execute("""
                CREATE TABLE orders(id INTEGER PRIMARY KEY, region TEXT);
                CREATE TABLE lines(id INTEGER PRIMARY KEY, tenant INTEGER, line INTEGER,
                                   order_id INTEGER, quantity INTEGER, UNIQUE(tenant, line));
                CREATE TABLE tags(id INTEGER PRIMARY KEY, line_id INTEGER);
                INSERT INTO orders VALUES (1,NULL), (2,'East');
                INSERT INTO lines VALUES (1,1,1,1,5), (2,2,1,1,5), (3,1,2,1,100),
                                         (4,1,3,1,NULL), (5,1,4,1,25), (6,1,5,2,8);
                INSERT INTO tags VALUES (4,1),(5,1),(6,2),(7,2),(3,3),(8,4),(10,5),(9,6);
            """)

            def rows(plan):
                return db.execute(
                    plan.statement.sql, plan.statement.parameters
                ).fetchall()

            self.assertCountEqual(rows(total), [(None, 10), ("East", 8)])
            self.assertCountEqual(rows(count), [(None, 2), ("East", 1)])
            self.assertEqual(rows(drill), [(5,), (5,)])

    def test_missing_prompt_does_not_hide_bad_grain_scope_or_invalid_supplied_value(
        self,
    ):
        self.scope.update(
            **fixtures.alternatives(
                dict(TAG, operator="in", parameterId="tags"),
                inputs=[dict(id="tags", type="integer")],
            )
        )
        self.publish()
        optional = dict(optionalFilters=["completed"])
        self.dashboard(KPI, **optional)
        with self.assertRaises(ApiProblem):
            self.dashboard(KPI)  # Forced but no default or exposed prompt.
        with self.assertRaisesRegex(ApiProblem, "whole number"):
            self.dashboard(
                KPI,
                selections={"completed": dict(values={"tags": ["bad"]})},
                **optional,
            )
        with self.assertRaisesRegex(ApiProblem, "repeat"):
            self.dashboard(dict(KPI, detailFields=[TAG]), **optional)
        with self.assertRaisesRegex(ApiProblem, "repeat"):
            self.dashboard(
                dict(KPI, reportFilters=[dict(conditions=[dict(TAG, value=2)])]),
                **optional,
            )
        with self.assertRaises(ApiProblem):
            self.dashboard(dict(KPI, kind="aggregate", dimensions=[TAG]), **optional)
        with self.assertRaises(ApiProblem):
            self.dashboard(
                dict(KPI, selections={"completed": dict(active=True)}), **optional
            )
        with self.assertRaises(ApiProblem):
            self.dashboard(
                KPI,
                selections={"completed": dict(alternativeId="obsolete")},
                **optional,
            )

    def conditional_input(self, field, scope_id="minimum", **options):
        self.rules["scopes"].append(
            dict(
                id=scope_id,
                kind="conditional",
                requirement="required",
                rowBehavior="require_matching",
                **fixtures.alternatives(
                    dict(field, operator="gte", parameterId="min"),
                    inputs=[dict(id="min", type="integer", **options)],
                ),
            )
        )

    def test_conditional_input_must_be_saved_when_no_viewer_control_exists(self):
        self.conditional_input(INPUT)
        self.publish()
        with self.assertRaises(ApiProblem) as missing:
            self.dashboard(KPI)
        self.assertEqual(missing.exception.details["parameterId"], "min")
        saved = self.dashboard(
            dict(KPI, selections={"minimum": dict(values={"min": 4})})
        )
        self.assertEqual(
            self.plan(saved).document["parameterValues"]["minimum"], {"min": 4}
        )

    def test_conditional_input_uses_defaults_and_ignores_absent_sources(self):
        self.conditional_input(INPUT, defaultValue=3)
        self.rules["edges"].append(fixtures.edge("other", "order_id"))
        self.conditional_input(fixtures.field("other", "line"), "unused")
        self.publish()
        plan = self.plan(self.dashboard(KPI))
        self.assertEqual(plan.document["parameterValues"]["minimum"], {"min": 3})
        self.assertNotIn("unused", plan.document["activeScopes"])

    def test_added_detail_alias_does_not_activate_conditional_filter_or_drop_unmatched_facts(
        self,
    ):
        self.scope.update(**fixtures.alternatives(dict(TAG, operator="not_null")))
        self.rules["edges"].append(fixtures.edge("other", "order_id"))
        other = fixtures.field("other", "line")
        self.rules["scopes"].append(
            dict(
                id="other-only",
                kind="conditional",
                rowBehavior="require_matching",
                **fixtures.alternatives(dict(other, value=999)),
            )
        )
        self.publish("duckdb")
        saved = self.dashboard(dict(KPI, detailFields=[other]))
        original = self.plan(saved)
        drill = self.plan(saved, selection=POINT)
        self.assertEqual(original.document["activeScopes"], ["completed"])
        self.assertEqual(drill.document["activeScopes"], ["completed"])
        self.assertNotIn("other", original.document["outerNodes"])
        self.assertIn("other", drill.document["outerNodes"])
        with duckdb.connect(":memory:") as db:
            db.execute("""
                CREATE TABLE lines(id INTEGER PRIMARY KEY, line INTEGER, order_id INTEGER, quantity INTEGER);
                CREATE TABLE tags(id INTEGER PRIMARY KEY, line_id INTEGER);
                INSERT INTO lines VALUES (1,11,2,5), (2,22,NULL,7), (3,33,1,100);
                INSERT INTO tags VALUES (1,1), (2,1), (3,2);
            """)
            self.assertEqual(db.execute(original.statement.sql).fetchall(), [(12,)])
            self.assertCountEqual(
                db.execute(drill.statement.sql).fetchall(), [(22,), (None,)]
            )

    def test_viewer_projection_grant_change_and_diagnostics(self):
        self.publish()
        saved = self.dashboard(
            dict(
                KPI,
                detailFields=[INPUT],
                reportFilters=[
                    dict(mode="exists", conditions=[dict(TAG, value=987654)])
                ],
            )
        )
        self.services.model_catalogs = ReportCatalogs(
            self.services.model_catalogs, self.access
        )
        self.session.reset_mock()
        prepared = saved, self.services, dict(edit=False, drill=True, export=False)
        args = saved.id, self.request, self.principal
        body = routes.TileRequest(expectedRevision=1)
        with (
            patch.object(dashboard_routes, "prepare_dashboard", return_value=prepared),
            patch.object(routes, "prepare_dashboard", return_value=prepared),
            patch.object(routes, "viewer_binding_key", return_value="opaque"),
        ):
            visible = dashboard_routes.get_dashboard(*args)
            context = routes.dashboard_context(*args, include_dashboard=True)
            self.assertEqual(context["catalog"], {})
            self.assertEqual(context["dashboard"], visible)
            plan = routes.plan_tile(
                saved.id, "units", body, self.request, self.principal
            )
            self.assertTrue(plan["drillAvailable"])
            self.assertEqual(plan["outputLabels"], ["Units sold"])
            for result in (document(visible), context["model"], plan):
                for hidden in (
                    "'measure':",
                    "'id': 'sold'",
                    "quantity",
                    "tenant",
                    "completed",
                    "status",
                    "987654",
                    "factKey",
                    "sql",
                ):
                    self.assertNotIn(hidden, str(result))
            self.session.inspect_readable.return_value = fixtures.readable(
                denied="tenant"
            )
            with self.assertRaises(ApiProblem) as denied:
                routes.plan_tile(saved.id, "units", body, self.request, self.principal)
            self.assertEqual(denied.exception.code, "model_source_drift")
            self.assertFalse(denied.exception.details)
            self.assertNotIn("tenant", denied.exception.message)
            self.access.check.side_effect = ApiProblem(
                403, "report_access_revoked", "Revoked"
            )
            with self.assertRaisesRegex(ApiProblem, "Revoked"):
                routes.plan_tile(saved.id, "units", body, self.request, self.principal)
        self.assertEqual(self.session.inspect_readable.call_count, 5)
        self.session.inspect_catalog.assert_not_called()

    def test_model_revision_change_during_catalog_io_aborts_write_and_execution(self):
        self.publish()
        saved = self.dashboard(KPI)

        def advance():
            self.repository.update(
                "author",
                self.model.id,
                ModelUpdate(
                    expectedRevision=1, name="New", definition=self.model.definition
                ),
            )
            return fixtures.readable()

        self.session.inspect_readable.side_effect = advance
        with self.assertRaises(ApiProblem) as conflict:
            self.update(saved, KPI)
        self.assertEqual(conflict.exception.code, "model_revision_conflict")
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
        with self.assertRaises(ApiProblem) as stale:
            routes.plan_report(
                ReportQuery(
                    modelId=self.model.id,
                    expectedRevision=1,
                    explore=dict(measure=pin()),
                ),
                self.request,
                self.principal,
            )
        self.assertEqual(stale.exception.status_code, 409)

    def test_report_and_drill_export_use_unbounded_pinned_plans(self):
        self.publish("sqlite")
        saved = self.dashboard(dict(KPI, detailFields=[INPUT]))
        body = ReportQuery(
            modelId=self.model.id,
            expectedRevision=1,
            explore=dict(measure=pin(), limit=1),
        )
        preview = routes.plan_report(body, self.request, self.principal)
        self.assertIn("LIMIT 1", preview["sql"])
        with patch.object(
            streaming,
            "response",
            side_effect=lambda *args, **kwargs: args[3][0]["plan"],
        ):
            for handler in (routes.stream_report, routes.export_report):
                result = asyncio.run(handler(body, self.request, self.principal))
                self.assertEqual(result.document["measure"], preview["measure"])
                self.assertNotIn("LIMIT", result.statement.sql)
            prepared = saved, self.services, dict(edit=True)
            self.request.headers = {}
            self.request.json = AsyncMock(
                return_value=dict(expectedRevision=1, selection=POINT)
            )
            with patch.object(
                routes, "prepare_dashboard", return_value=prepared
            ) as prepare:
                drill = asyncio.run(
                    routes.export_tile(saved.id, "units", self.request, self.principal)
                )
                self.assertEqual(
                    prepare.call_args.kwargs, dict(export=True, drill=True)
                )
                self.assertEqual(
                    drill.statement, self.plan(saved, selection=POINT).statement
                )
                self.assertNotIn("LIMIT", drill.statement.sql)
        self.session.inspect_readable.return_value = fixtures.readable(
            "sqlite", denied="quantity"
        )
        with self.assertRaises(ApiProblem) as denied:
            report_plan(self.services, "author", body)
        self.assertEqual(denied.exception.code, "model_source_drift")
        self.assertNotIn("quantity", str(denied.exception.details))
