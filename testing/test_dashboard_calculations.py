"""Composite tiles over one filtered fact set, through preview, CSV and drill."""

import asyncio
import csv
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import duckdb

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.schemer import routes, streaming
from schemii.schemer.access import ReportAccess
from schemii.schemer.models import ReportQuery
from schemii.schemer.service import report_plan
from schemii.schemer.tile_queries import (
    DashboardPlanning,
    plan_tile_output,
    tile_report_query,
)
from testing.test_calculated_measures import calculation
from testing.test_dashboard_measures import (
    DashboardFixture,
    INLINE,
    INPUT,
    KPI,
    POINT,
    REGION,
    TAG,
)
from testing.test_model_measures import alternatives, field, readable


DENOMINATOR = field("sale", "tenant")
LINE = field("sale", "id")
FILTER = dict(conditions=[dict(LINE, operator="lt", value=8)])
SLICER = dict(completed=dict(active=False, values={"minimum": "10"}))
RATE = dict(KPI, measure=dict(id="rate", modelRevision=1), reportFilters=[FILTER])
GROUPED = dict(
    RATE,
    kind="bar",
    measure=dict(id="relative", modelRevision=1),
    dimensions=[REGION],
    detailFields=[INPUT, DENOMINATOR],
    limit=1,
)
EAST = dict(POINT, dimensions=[dict(REGION, value="East")])


class DashboardCalculationTest(DashboardFixture):
    def setUp(self):
        super().setUp()
        self.measure.update(factKey=["id"], label="Units")
        self.rules["exposedFields"].extend([DENOMINATOR, LINE])
        self.rules["measures"].append(
            dict(
                self.measure,
                id="visits_private",
                label="Visits\nreceived",
                input=dict(DENOMINATOR, family="integer"),
            )
        )
        self.rules["calculations"] = [
            calculation("rate", "sold", "visits_private"),
            calculation("relative", "rate"),
            calculation("share", "sold"),
            dict(calculation("hidden", "sold"), visibility="hidden"),
        ]
        self.scope.update(
            **alternatives(
                dict(TAG, operator="gte", parameterId="minimum"),
                inputs=[dict(id="minimum", type="integer")],
            )
        )

    def save_tiles(self, *tiles):
        return self.dashboard(*tiles, optionalFilters=["completed"], selections=SLICER)

    def facts(self):
        self.publish("duckdb")
        db = duckdb.connect(":memory:")
        self.addCleanup(db.close)
        # Two qualifying tags for the first fact. Last two groups are excluded
        # independently by the forced scope and the report filter.
        db.execute("""
            CREATE TABLE orders(id INTEGER PRIMARY KEY, region TEXT);
            CREATE TABLE lines(id INTEGER PRIMARY KEY, order_id INTEGER, quantity INTEGER, tenant INTEGER);
            CREATE TABLE tags(id INTEGER PRIMARY KEY, line_id INTEGER);
            INSERT INTO orders VALUES (1,'East'),(2,'West'),(3,'Zero'),(4,'Omit'),(5,'Outside');
            INSERT INTO lines VALUES (1,1,1,2),(2,2,9,90),(3,3,0,0),(4,3,0,0),
                                     (5,3,NULL,0),(6,3,0,NULL),(7,4,100,100),(8,5,200,200);
            INSERT INTO tags VALUES (10,1),(11,1),(12,2),(13,3),(14,4),(15,5),(16,6),(1,7),(17,8);
        """)
        return db

    def test_scalar_proof_precedes_wrappers_and_limit(self):
        db = self.facts()
        saved = self.save_tiles(RATE, dict(GROUPED, id="grouped"))
        planning = DashboardPlanning(self.services, "author", saved)
        plan = self.plan(saved, planning=planning)
        self.assertTrue(plan.document["scalar"])
        self.assertEqual(
            db.execute(plan.statement.sql, plan.statement.parameters).fetchall(),
            [(10 / 92,)],
        )
        grouped = tile_report_query(saved, saved.tiles[1])
        with self.assertRaises(ApiProblem) as error:
            plan_tile_output(
                planning.planner, saved.tiles[0], grouped.explore, bounded=True
            )
        self.assertEqual(error.exception.code, "invalid_kpi")
        body = ReportQuery(
            modelId=saved.model_id, expectedRevision=1, explore=grouped.explore
        )
        _, limited = report_plan(self.services, "author", body)
        _, full = report_plan(self.services, "author", body, bounded=False)
        self.assertIn("LIMIT 1", limited.statement.sql)
        self.assertNotIn("LIMIT", full.statement.sql)
        self.assertEqual(limited.document["measure"], full.document["measure"])
        rows = dict(
            db.execute(full.statement.sql, full.statement.parameters).fetchall()
        )
        self.assertAlmostEqual(rows["East"], (1 / 2) / (10 / 92))
        self.assertAlmostEqual(rows["West"], (9 / 90) / (10 / 92))
        self.assertIsNone(rows["Zero"])

    def test_viewer_kpi_presentation_uses_only_the_selected_output(self):
        self.rules["calculations"][0]["units"] = "orders per visit"
        self.publish()
        reference = dict(kind="baseline", value="0.20", favorable="higher")
        for tile, units, style, selection in (
            (KPI, "pieces", "number", POINT),
            (dict(RATE, comparison=reference), "orders per visit", "percent",
             dict(POINT, componentIndex=0)),
        ):
            saved = self.save_tiles(dict(tile, detailFields=[INPUT]))
            plan = self.plan(saved).document
            expected = dict(units=units, displayFormat=style)
            self.assertEqual({k: plan["measure"][k] for k in expected}, expected)
            for drill in (False, True):
                shared = streaming.viewer_plan(plan, can_drill=drill)
                self.assertEqual(shared["kpiPresentation"], expected)
                for hidden in (
                    "measure", "modelRevision", "componentIds", "effectiveScopes",
                    "visits_private", "quantity", "tenant", "sql", saved.model_id,
                ):
                    self.assertNotIn(hidden, str(shared))
            detail = self.plan(saved, selection=selection)
            self.assertNotIn("kpiPresentation", streaming.viewer_plan(detail.document))
        for tile in (INLINE, GROUPED):
            plan = self.plan(self.save_tiles(tile))
            self.assertNotIn("kpiPresentation", streaming.viewer_plan(plan.document))

    def test_nested_roles_preserve_leaf_nulls_equal_facts_and_filtered_totals(self):
        db = self.facts()
        saved = self.dashboard(GROUPED, optionalFilters=["completed"])
        with self.assertRaises(ApiProblem) as prompt:
            self.plan(saved)
        self.assertEqual(prompt.exception.details["parameterId"], "minimum")
        plan = self.plan(saved, selections=SLICER)
        self.assertEqual(
            plan.document["parameterValues"], {"completed": {"minimum": 10}}
        )
        self.assertFalse(saved.selections)
        self.assertEqual(
            plan.document["drillComponents"],
            [
                dict(componentIndex=i, label=label, role=role, grain=grain)
                for i, (label, role, grain) in enumerate(
                    [
                        ("Units", "Numerator / Numerator", "group"),
                        ("Visits received", "Numerator / Denominator", "group"),
                        ("Units", "Denominator / Numerator", "total"),
                        ("Visits received", "Denominator / Denominator", "total"),
                    ]
                )
            ],
        )
        shared = streaming.viewer_plan(plan.document, can_drill=True)
        self.assertEqual(shared["drillComponents"], plan.document["drillComponents"])
        self.assertNotIn("visits_private", str(shared))

        def rows(index, region="East"):
            point = dict(
                POINT, dimensions=[dict(REGION, value=region)], componentIndex=index
            )
            drill = self.plan(saved, selections=SLICER, selection=point)
            self.assertEqual(drill.document["activeScopes"], ["completed"])
            return db.execute(
                drill.statement.sql, drill.statement.parameters
            ).fetchall()

        self.assertEqual(rows(0), [(1, 2)])
        self.assertEqual(rows(1), [(1, 2)])
        numerator = [(0, 0), (0, 0), (0, None)]
        denominator = [(0, 0), (0, 0), (None, 0)]
        self.assertCountEqual(rows(0, "Zero"), numerator)
        self.assertCountEqual(rows(1, "Zero"), denominator)
        self.assertCountEqual(rows(2), [(1, 2), (9, 90), *numerator])
        self.assertCountEqual(rows(3), [(1, 2), (9, 90), *denominator])

    def test_only_approved_component_and_readable_closure_can_drill(self):
        self.publish()
        for pin in (
            dict(id="hidden", modelRevision=1),
            dict(id="rate", modelRevision=2),
        ):
            with self.assertRaises(ApiProblem):
                self.save_tiles(dict(GROUPED, measure=pin))
        with self.assertRaisesRegex(ApiProblem, "repeat"):
            self.save_tiles(dict(GROUPED, detailFields=[TAG]))
        with self.assertRaisesRegex(ApiProblem, "64 distinct"):
            self.save_tiles(
                dict(GROUPED, detailFields=[field("sale", str(i)) for i in range(62)])
            )
        saved = self.save_tiles(dict(GROUPED, detailFields=[INPUT]))
        for change in (
            {},
            dict(componentIndex=True),
            dict(componentIndex="1"),
            dict(componentIndex=-1),
            dict(componentIndex=4),
            dict(componentIndex=0, measureIndex=1),
            dict(componentIndex=0, grain="total"),
            dict(componentIndex=2, dimensions=[]),
            dict(componentIndex=2, dimensions=[dict(TAG, value=10)]),
            dict(componentIndex=2, dimensions=[dict(REGION, value=[])]),
        ):
            with self.subTest(change=change), self.assertRaises(ApiProblem) as invalid:
                self.plan(saved, selection=dict(EAST, **change))
            self.assertEqual(invalid.exception.code, "invalid_tile_drill")
        # The drill reads only this leaf. The displayed calculation still needs
        # fresh evidence for its other operand before the drill can be approved.
        drill = self.plan(saved, selection=dict(EAST, componentIndex=0))
        self.assertNotIn("tenant", drill.statement.sql)
        self.session.inspect_readable.return_value = readable(denied="tenant")
        with self.assertRaises(ApiProblem) as denied:
            self.plan(saved, selection=dict(EAST, componentIndex=0))
        self.assertEqual(denied.exception.code, "model_source_drift")
        self.session.inspect_catalog.assert_not_called()

    def test_viewer_preview_cap_and_complete_csv_share_one_plan(self):
        db = self.facts()
        saved = self.save_tiles(
            dict(GROUPED, measure=dict(id="share", modelRevision=1))
        )
        access = self.services.report_access = Mock(
            spec=ReportAccess,
            actor="author",
            binding=self.binding,
            operation=TargetOperation.REPORT_READ,
            grant={"can_drill": True},
        )
        console = self.services.console = Mock()
        self.services.admin_config = None
        rights = dict(edit=False, drill=True, export=True)
        args = saved.id, "units"
        caller = self.request, self.principal
        body = routes.TileRequest(expectedRevision=1)

        def reserve(actor, *, statements, operation, **kwargs):
            self.assertEqual(operation, access.operation)
            (statement,) = statements
            result = db.execute(statement.sql, statement.parameters)
            columns = [
                SimpleNamespace(model_dump=lambda **_: {"name": "internal"})
                for _ in result.description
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
            plan = routes.plan_tile(*args, body, *caller)
            frames = [
                json.loads(frame)
                for frame in asyncio.run(
                    collect(routes.stream_tile(*args, body, *caller))
                ).splitlines()
            ]
            self.assertEqual(frames[0]["tiles"][0]["plan"], plan)
            self.assertEqual(frames[2]["rows"], [["East", 0.1]])
            self.assertEqual(frames[3]["reason"], "row_limit")
            self.assertEqual(
                [c["grain"] for c in plan["drillComponents"]], ["group", "total"]
            )
            # Only the explicitly offered control and input may be identified.
            remaining = plan.copy()
            self.assertEqual(
                remaining.pop("filterCoverage"),
                {
                    "policyApplied": True,
                    "prompts": [
                        {
                            "scopeId": "completed",
                            "requirement": "required",
                            "applied": True,
                            "appliedInputIds": ["minimum"],
                            "unusedInputIds": [],
                        }
                    ],
                },
            )
            for hidden in (
                "tenant",
                "quantity",
                "completed",
                "minimum",
                "sql",
                "sourceContract",
                "parameterValues",
                "componentIds",
                "order.region",
            ):
                self.assertNotIn(hidden, str(remaining))
            access.operation = TargetOperation.REPORT_EXPORT
            self.request.headers = {}
            self.request.json = AsyncMock(return_value={"expectedRevision": 1})

            def export():
                data = asyncio.run(collect(routes.export_tile(*args, *caller)))
                return list(csv.reader(data.splitlines()))

            self.assertEqual(
                export(),
                [
                    ["Order.region", "Share"],
                    ["East", "0.1"],
                    ["West", "0.9"],
                    ["Zero", "0.0"],
                ],
            )
            self.assertEqual(prepare.call_args.kwargs, dict(export=True, drill=False))
            self.request.json.return_value["selection"] = dict(EAST, componentIndex=1)
            detail = export()
            self.assertEqual(prepare.call_args.kwargs, dict(export=True, drill=True))
            self.assertCountEqual(
                detail[1:], [["1", "2"], ["9", "90"], ["0", "0"], ["0", "0"], ["0", ""]]
            )
            access.operation = TargetOperation.REPORT_READ
            access.grant["can_drill"] = rights["drill"] = False
            denied = routes.plan_tile(*args, body, *caller)
            self.assertNotIn("drillComponents", denied)
            self.assertFalse(denied["drillAvailable"])
