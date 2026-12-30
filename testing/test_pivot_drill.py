"""Contributors keep the complete saved membership at each allowed pivot grain."""

import asyncio
import csv
from io import StringIO
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import duckdb
from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.common.backends.console import ConsoleResultColumn
from schemii.schemer import ai_tools, routes, streaming
from schemii.schemer.access import ReportAccess
from schemii.schemer.pivot import PIVOT_COLUMNS
from schemii.schemer.viewer import project_viewer_dashboard
from schemii.schemoo.models import ScopeSelection
from schemii.schemoo.service import document
from testing.test_dashboard_measures import INPUT, REGION, TAG
from testing.test_dashboard_pivot import LINE, NOTE, OFF, PIVOT, PivotFixture
from testing.test_model_measures import alternatives, readable

DRILLABLE = dict(
    PIVOT,
    detailFields=[LINE, INPUT],
    reportFilters=[dict(conditions=[dict(LINE, operator="lt", value=9)])],
)


def point(scope, *dimensions):
    return dict(pivotScope=scope, measureIndex=0, dimensions=list(dimensions))


EAST = dict(REGION, value="East")
NO_REGION = dict(REGION, value=None)
NO_NOTE = dict(NOTE, value=None)
CELL = point("cell", EAST, NO_NOTE)
GRAND = point("grand")


class PivotDrillTest(PivotFixture):
    def setUp(self):
        super().setUp()
        self.measure["factKey"] = ["tenant", "line"]
        self.scope.update(**alternatives(dict(TAG, operator="gte", value=10)))

    def facts(self):
        self.publish("duckdb")
        db = duckdb.connect(":memory:")
        self.addCleanup(db.close)
        # Equal-valued facts 1 and 2 each contribute exactly once. Tag 11
        # also matches fact 1. Facts 8 and 9 each fail a different filter.
        db.execute("""
            CREATE TABLE orders(id INTEGER PRIMARY KEY, region TEXT);
            CREATE TABLE lines(id INTEGER PRIMARY KEY, tenant INTEGER, line INTEGER,
                order_id INTEGER, note TEXT, quantity INTEGER, UNIQUE(tenant, line));
            CREATE TABLE tags(id INTEGER PRIMARY KEY, line_id INTEGER);
            INSERT INTO orders VALUES (1, 'East'), (2, NULL), (3, 'West');
            INSERT INTO lines VALUES
                (1,1,1,1,NULL,5), (2,2,1,1,NULL,5), (3,1,2,1,'',6),
                (4,1,3,2,'Blue',2), (5,1,4,2,NULL,4), (6,1,5,2,NULL,NULL),
                (7,1,6,3,'Blue',NULL), (8,1,7,1,NULL,100), (9,1,8,1,NULL,200);
            INSERT INTO tags VALUES
                (10,1),(11,1),(12,2),(13,3),(14,4),(15,5),(16,6),(17,7),(1,8),(18,9);
        """)
        return db

    def test_exact_membership_with_filters_equal_facts_and_null_axes(self):
        db = self.facts()
        saved = self.dashboard(DRILLABLE)
        output = self.plan(saved)
        for selection, ids in (
            (CELL, [1, 2]),
            (point("cell", EAST, dict(NOTE, value="")), [3]),
            (point("cell", NO_REGION, NO_NOTE), [5]),
            (point("cell", dict(REGION, value="West"), dict(NOTE, value="Blue")), []),
            (point("row", EAST), [1, 2, 3]),
            (point("row", NO_REGION), [4, 5]),
            (point("column", NO_NOTE), [1, 2, 5]),
            (point("column", dict(NOTE, value="Blue")), [4]),
            (GRAND, [1, 2, 3, 4, 5]),
        ):
            with self.subTest(selection=selection):
                drill = self.plan(saved, selection=selection)
                self.assertEqual(drill.document["pivotScope"], selection["pivotScope"])
                self.assertNotIn("pivot", drill.document)
                self.assertEqual(drill.document["activeScopes"], ["completed"])
                self.assertEqual(
                    drill.document["filterCoverage"], output.document["filterCoverage"]
                )
                rows = db.execute(
                    drill.statement.sql, drill.statement.parameters
                ).fetchall()
                self.assertEqual([row[0] for row in rows], ids)

    def test_exact_scope_shape_order_and_enabled_totals_only(self):
        self.publish("sqlite")
        saved = self.dashboard(dict(DRILLABLE, pivot=OFF))
        self.assertTrue(self.plan(saved, selection=CELL).document["drill"])
        for invalid in (
            dict(dimensions=[EAST, NO_NOTE], measureIndex=0),
            dict(CELL, componentIndex=0),
            dict(CELL, measureIndex=1),
            dict(CELL, measureIndex=False),
            dict(CELL, pivotScope=[]),
            dict(CELL, pivotScope="other"),
            point("cell", EAST),
            point("cell", NO_NOTE, EAST),
            point("cell", EAST, EAST),
            point("cell", EAST, dict(NOTE, value=[])),
            point("cell", EAST, dict(NO_NOTE, operator="is_null")),
            point("row", EAST),
            point("column", NO_NOTE),
            GRAND,
        ):
            with self.subTest(selection=invalid), self.assertRaises(ApiProblem) as bad:
                self.plan(saved, selection=invalid)
            self.assertEqual(bad.exception.code, "invalid_tile_drill")
        saved = self.dashboard(DRILLABLE)
        for invalid in (
            point("row", NO_NOTE),
            point("row", EAST, NO_NOTE),
            point("column", EAST),
            point("grand", EAST),
        ):
            with self.assertRaises(ApiProblem):
                self.plan(saved, selection=invalid)
        with self.assertRaises(ApiProblem):
            self.plan(self.dashboard(PIVOT), selection=GRAND)

    def test_count_contributors_exclude_null_inputs_and_keep_real_null_axes(self):
        self.measure["aggregate"] = "count"
        self.publish("sqlite")
        saved = self.dashboard(DRILLABLE)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE orders(id INTEGER PRIMARY KEY, region TEXT);
            CREATE TABLE lines(id INTEGER PRIMARY KEY, tenant INTEGER, line INTEGER,
                order_id INTEGER, note TEXT, quantity INTEGER, UNIQUE(tenant, line));
            CREATE TABLE tags(id INTEGER PRIMARY KEY, line_id INTEGER);
            INSERT INTO orders VALUES (1, NULL);
            INSERT INTO lines VALUES (1,1,1,1,NULL,NULL),(2,1,2,1,NULL,0),(3,1,3,1,'',0);
            INSERT INTO tags VALUES (10,1),(11,2),(12,3);
        """)
        self.assertEqual(self.plan(saved).document["measure"]["aggregate"], "count")
        drill = self.plan(saved, selection=point("cell", NO_REGION, NO_NOTE)).statement
        self.assertEqual(db.execute(drill.sql, drill.parameters).fetchall(), [(2, 0)])
        total = self.plan(saved, selection=GRAND).statement
        self.assertEqual(
            db.execute(total.sql, total.parameters).fetchall(), [(2, 0), (3, 0)]
        )

    def test_scoped_drill_binds_count_toward_the_same_portable_budget(self):
        self.publish()
        condition = dict(LINE, operator="in", value=list(range(62)))
        saved = self.dashboard(
            dict(DRILLABLE, reportFilters=[dict(conditions=[condition])])
        )
        self.assertEqual(len(self.plan(saved, selection=CELL).statement.parameters), 64)
        with self.assertRaises(ApiProblem) as overflow:
            self.plan(saved, selection=point("cell", EAST, dict(NOTE, value="Blue")))
        self.assertEqual(overflow.exception.code, "invalid_pivot")

    def test_viewer_metadata_drift_and_hidden_assistant_scope(self):
        self.publish()
        saved = self.dashboard(DRILLABLE)
        visible, scopes = project_viewer_dashboard(self.model, saved, self.catalog)
        tile = document(visible)["tiles"][0]
        self.assertFalse(scopes)
        self.assertEqual(tile["pivot"], dict.fromkeys(OFF, True))
        self.assertNotIn("measure", tile)
        self.assertFalse(tile["detailFields"])
        self.assertFalse(tile["reportFilters"])
        plan = streaming.viewer_plan(self.plan(saved).document, can_drill=True)
        self.assertTrue(plan["drillAvailable"])
        self.assertEqual(plan["filterCoverage"], dict(policyApplied=True, prompts=[]))
        self.assertEqual(plan["pivot"]["measureLabel"], "Units sold")
        self.assertEqual(plan["grain"], "One occupied cell per row and column pair")
        self.assertFalse(streaming.viewer_plan(self.plan(saved).document)["drillAvailable"])
        self.assertEqual(plan["outputLabels"], list(PIVOT_COLUMNS))
        self.assertNotIn("measure", plan)
        for secret in ("quantity", "tenant", "completed", "sourceContract", "sql"):
            self.assertNotIn(secret, json.dumps(plan))
        bundle = SimpleNamespace(dashboard=saved, permissions={"edit": True})
        with self.assertRaises(ApiProblem) as blocked:
            ai_tools._plan_tile(bundle, "units", {"completed": ScopeSelection()})
        self.assertEqual(blocked.exception.code, "report_action_forbidden")
        with self.assertRaises(ValidationError):
            ai_tools.validate_action(
                dict(operation="drill_tile", args=dict(tileId="units", selection=GRAND))
            )
        self.session.inspect_readable.return_value = readable(denied="tenant")
        with patch.object(
            routes,
            "prepare_dashboard",
            return_value=(saved, self.services, dict(edit=False, drill=True)),
        ):
            for selection in (None, GRAND):
                body = routes.TileRequest(expectedRevision=1, selection=selection)
                with self.assertRaises(ApiProblem) as drift:
                    routes.plan_tile(
                        saved.id, "units", body, self.request, self.principal
                    )
                self.assertEqual(drift.exception.code, "model_source_drift")
                self.assertNotIn("tenant", drift.exception.message)
                self.assertFalse(drift.exception.details)

    def test_plan_run_export_share_scoped_query_and_require_both_grants(self):
        for operation, additivity, total in (
            ("sum", "additive", 22),
            ("avg", "non_additive", 22 / 5),
            ("count_distinct", "non_additive", 4),
        ):
            with self.subTest(operation=operation):
                self.measure.update(aggregate=operation, additivity=additivity)
                self.check_stream_and_export(total)

    def check_stream_and_export(self, total):
        db = self.facts()
        saved = self.dashboard(DRILLABLE)
        access = self.services.report_access = Mock(
            spec=ReportAccess,
            actor="author",
            binding=self.binding,
            grant={"can_drill": True},
        )
        self.services.admin_config = None
        console = self.services.console = Mock()
        rights = dict(edit=False, drill=True, export=True)
        args, caller = (saved.id, "units"), (self.request, self.principal)

        def reserve(actor, *, statements, operation, **kwargs):
            self.assertEqual(operation, access.operation)
            (statement,) = statements
            result = db.execute(statement.sql, statement.parameters)
            columns = [
                ConsoleResultColumn(name=c[0], dataType=str(c[1]))
                for c in result.description
            ]
            rows = result.fetchall()
            console.get_owned.return_value = SimpleNamespace(
                status="succeeded",
                results=[SimpleNamespace(id="result", row_count=len(rows))],
            )
            console.page.return_value = SimpleNamespace(
                columns=columns, rows=rows, truncated=False, next_cursor=None
            )
            return SimpleNamespace(id="receipt")

        console.reserve_read_target.side_effect = reserve

        async def collect(request):
            response = await request
            return b"".join([chunk async for chunk in response.body_iterator]).decode()

        with (
            patch.object(
                routes, "prepare_dashboard", return_value=(saved, self.services, rights)
            ) as prepare,
            patch.dict(streaming.LIMITS, rows=1),
        ):
            for selection in (None, point("column", NO_NOTE)):
                access.operation = TargetOperation.REPORT_READ
                body = routes.TileRequest(expectedRevision=1, selection=selection)
                plan = routes.plan_tile(*args, body, *caller)
                self.assertEqual(
                    prepare.call_args.kwargs, dict(export=False, drill=bool(selection))
                )
                data = asyncio.run(collect(routes.stream_tile(*args, body, *caller)))
                frames = list(map(json.loads, data.splitlines()))
                self.assertEqual(frames[0]["tiles"][0]["plan"], plan)
                self.assertEqual(frames[3]["reason"], "row_limit")
                self.assertEqual(
                    prepare.call_args.kwargs, dict(export=False, drill=bool(selection))
                )
                access.operation = TargetOperation.REPORT_EXPORT
                self.request.headers = {}
                self.request.json = AsyncMock(return_value=document(body))
                data = asyncio.run(collect(routes.export_tile(*args, *caller)))
                self.assertEqual(
                    prepare.call_args.kwargs, dict(export=True, drill=bool(selection))
                )
                header, *rows = csv.reader(StringIO(data))
                self.assertEqual(header, plan["outputLabels"])
                if selection:
                    self.assertEqual(plan["pivotScope"], "column")
                    self.assertEqual(rows, [["1", "5"], ["2", "5"], ["5", "4"]])
                    if self.measure["aggregate"] == "count_distinct":
                        self.assertIn("repeated rows", plan["warnings"][0])
                else:
                    self.assertEqual(len(rows), 5)
                    self.assertEqual({row[5] for row in rows}, {str(total)})
                    self.assertEqual(frames[2]["rows"][0][5], total)
