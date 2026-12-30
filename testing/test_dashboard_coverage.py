"""Offline dashboard filter coverage at the real planning and viewer boundaries."""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.schemer import routes, streaming
from schemii.schemer.access import OwnerReportAccess, ReportAccess
from schemii.schemer.dashboard_models import Dashboard, DashboardTile
from schemii.schemer.filter_coverage import FilterCoverage
from schemii.schemer.streaming import viewer_plan
from schemii.schemer.tile_queries import DashboardPlanning, tile_plan
from schemii.schemer.viewer import viewer_planning, viewer_scopes
from schemii.schemoo.models import ScopeSelection
from testing import test_model_summary as summary
from testing.test_dashboard_measures import (
    DashboardFixture,
    INLINE,
    INPUT,
    KPI,
    POINT,
    REGION,
    TAG,
)
from testing.test_model_measures import alternatives


def prompt(key, applied=True, used=(), unused=(), *, required=False):
    return dict(
        scopeId=key,
        requirement="required" if required else "optional",
        applied=applied,
        appliedInputIds=list(used),
        unusedInputIds=list(unused),
    )


def conditional(key, *fields):
    return dict(
        id=key,
        kind="conditional",
        requirement="optional",
        **alternatives(
            *(dict(field, operator="gte", parameterId=name) for field, name in fields),
            inputs=[
                dict(id=name, type="integer", defaultValue=2) for _, name in fields
            ],
        ),
    )


class CoverageTest(DashboardFixture):
    def check(self, plan, *prompts, policy=False):
        expected = dict(policyApplied=policy, prompts=list(prompts))
        self.assertEqual(plan.document["filterCoverage"], expected)
        self.assertEqual(viewer_plan(plan.document)["filterCoverage"], expected)

    def test_conditional_inputs_are_scoped_and_can_apply_on_only_some_tiles(self):
        self.rules["scopes"].extend(
            [
                conditional("bounds", (INPUT, "start"), (TAG, "end")),
                conditional("other", (TAG, "start")),
            ]
        )
        self.publish("sqlite")
        saved = self.dashboard(
            INLINE,
            dict(id="tags", title="Tags", kind="detail", detailFields=[TAG]),
            dict(id="region", title="Regions", kind="detail", detailFields=[REGION]),
            optionalFilters=["bounds", "other"],
        )
        submitted = {
            "bounds": ScopeSelection(active=True, values={"end": 0}),
            "other": ScopeSelection(active=True, values={"start": 987654}),
        }
        self.session.reset_mock()
        planning = viewer_planning(self.services, "author", saved, submitted)

        def plan(key):
            return tile_plan(
                self.services, "author", planning.dashboard, key, planning=planning
            )[1]

        partial = plan("units")
        self.assertEqual(partial.statement.parameters, (2,))
        self.check(
            partial,
            prompt("bounds", used=["start"], unused=["end"]),
            prompt("other", False, unused=["start"]),
        )
        self.check(
            plan("tags"),
            prompt("bounds", used=["start", "end"]),
            prompt("other", used=["start"]),
        )
        self.check(
            plan("region"),
            prompt("bounds", False, unused=["end"]),
            prompt("other", False, unused=["start"]),
        )
        self.session.inspect_catalog.assert_called_once()
        self.assertFalse(saved.selections)

    def test_pruned_policy_and_inputs_do_not_count_until_emitted(self):
        self.rules["scopes"].extend(
            [
                dict(
                    id="guard",
                    kind="required",
                    rowBehavior="keep_unmatched",
                    **alternatives(dict(TAG, operator="not_null")),
                ),
                conditional("match", (TAG, "minimum")),
            ]
        )
        self.publish()
        membership = dict(mode="exists", conditions=[dict(TAG, value=876543)])
        saved = self.dashboard(
            INLINE,
            dict(INLINE, id="matched", reportFilters=[membership]),
            optionalFilters=["match"],
            selections={"match": dict(active=True, values={"minimum": 5})},
        )
        plan = self.plan(saved)
        self.assertEqual(plan.document["activeScopes"], ["guard", "match"])
        self.assertNotIn('"tags"', plan.statement.sql)
        self.check(
            plan,
            prompt("guard", False, required=True),
            prompt("match", False, unused=["minimum"]),
        )
        matched = tile_plan(self.services, "author", saved, "matched")[1]
        self.assertIn('"tags"', matched.statement.sql)
        self.check(
            matched,
            prompt("guard", required=True),
            prompt("match", used=["minimum"]),
            policy=True,
        )

    def test_measure_forcing_is_local_to_the_tile_and_its_drill(self):
        self.scope.update(
            **alternatives(
                dict(TAG, parameterId="start"),
                inputs=[dict(id="start", type="integer", defaultValue=3)],
            )
        )
        self.publish()
        grouped = dict(KPI, detailFields=[INPUT])
        hidden = self.dashboard(grouped)
        for selection in (None, POINT):
            plan = self.plan(hidden, selection=selection)
            self.check(plan, policy=True)
            for private in ("completed", "start", "tag"):
                self.assertNotIn(private, str(viewer_plan(plan.document)))
        visible = self.dashboard(
            grouped, dict(INLINE, id="plain"), optionalFilters=["completed"]
        )
        choice = dict(completed=dict(active=False, values={"start": 123456}))
        expected = prompt("completed", used=["start"], required=True)
        for selection in (None, POINT):
            plan = self.plan(visible, selections=choice, selection=selection)
            self.check(plan, expected, policy=True)
            self.assertNotIn("123456", str(viewer_plan(plan.document)))
        plain = tile_plan(self.services, "author", visible, "plain", selections=choice)[
            1
        ]
        self.check(plain)
        choice["completed"]["active"] = True
        active = tile_plan(
            self.services, "author", visible, "plain", selections=choice
        )[1]
        self.check(active, prompt("completed", used=["start"]))

    def test_unexposed_policy_and_report_predicates_only_contribute_a_flag(self):
        self.rules["scopes"].append(
            dict(
                id="private-rule",
                kind="conditional",
                **alternatives(
                    dict(INPUT, parameterId="private-value"),
                    inputs=[dict(id="private-value", type="integer", defaultValue=777)],
                ),
            )
        )
        self.publish()
        report = dict(mode="rows", conditions=[dict(REGION, value="North")])
        for tile in (
            INLINE,
            dict(
                id="units",
                title="Orders",
                kind="detail",
                detailFields=[REGION],
                reportFilters=[report],
            ),
        ):
            saved = self.dashboard(tile)
            plan = self.plan(saved)
            self.check(plan, policy=True)
            for private in ("private-rule", "private-value", "777", "North"):
                self.assertNotIn(private, str(viewer_plan(plan.document)))

    def test_aggregate_subquery_propagates_inner_only_input_evidence(self):
        scope = conditional("lines", (summary.QUANTITY, "floor"))
        catalog, definition = summary.model(False, False, [scope])
        saved = Dashboard.model_validate(
            dict(
                name="Sales",
                id="saved",
                modelId="model_" + "0" * 32,
                modelRevision=1,
                ownerId="author",
                revision=1,
                createdAt=1,
                updatedAt=1,
                optionalFilters=["lines"],
                selections={"lines": dict(active=True, values={"floor": 6})},
                tiles=[dict(INLINE, kind="aggregate", measures=[summary.TOTAL])],
            )
        )
        planning = DashboardPlanning(self.services, "author", saved)
        planning.model = SimpleNamespace(
            revision=1, definition=definition, catalog_fingerprint="fixture"
        )
        planning.catalog = catalog
        plan = self.plan(saved, planning=planning)
        self.assertNotIn("line", plan.document["outerNodes"])
        self.assertEqual(plan.statement.parameters, (6,))
        self.check(plan, prompt("lines", used=["floor"]))

    def test_reject_stale_or_misplaced_bindings_before_returning_a_plan(self):
        self.publish()
        saved = self.dashboard(INLINE, optionalFilters=["completed"])
        for key, choice in [
            ("deleted", dict(active=True)),
            ("completed", dict(active=True, values={"retired": "secret"})),
            ("completed", dict(active=True, alternativeId="removed")),
        ]:
            with self.subTest(key=key, choice=choice):
                stale = saved.model_copy(
                    update={"selections": {key: ScopeSelection(**choice)}}
                )
                with self.assertRaises(ApiProblem):
                    self.plan(stale)
                with (
                    patch.object(
                        routes,
                        "prepare_dashboard",
                        return_value=(
                            stale,
                            self.services,
                            dict(edit=False, drill=False),
                        ),
                    ),
                    self.assertRaises(ApiProblem) as caught,
                ):
                    routes.plan_tile(
                        stale.id,
                        "units",
                        routes.TileRequest(expectedRevision=1),
                        self.request,
                        self.principal,
                    )
                self.assertEqual(caught.exception.status_code, 422)
                self.assertFalse(caught.exception.details)
                self.assertNotIn(key, caught.exception.message)
        saved.tiles[0].selections["completed"] = ScopeSelection(active=True)
        with self.assertRaisesRegex(ApiProblem, "filter"):
            self.plan(saved)
        with self.assertRaises(ApiProblem) as forbidden:
            viewer_planning(
                self.services,
                "author",
                saved,
                {"completed": ScopeSelection(values={"guess": 2})},
            )
        self.assertEqual(forbidden.exception.status_code, 403)

    def test_incompatible_bindings_fail_instead_of_running_without_the_input(self):
        inert = conditional("inert", (TAG, "never-bound"))
        inert["alternatives"][0]["conditions"][0]["operator"] = "not_null"
        self.rules["scopes"].append(inert)
        self.rules["scopes"].append(
            dict(
                id="mixed",
                kind="conditional",
                requirement="optional",
                **alternatives(
                    dict(INPUT, operator="in", parameterId="key"),
                    dict(TAG, operator="eq", parameterId="key"),
                    inputs=[dict(id="key", type="integer")],
                ),
            )
        )
        self.publish()
        saved = self.dashboard(INLINE, optionalFilters=["mixed", "inert"])
        with self.assertRaisesRegex(ApiProblem, "filter"):
            self.plan(
                saved,
                selections={"inert": dict(active=True, values={"never-bound": 7})},
            )
        with self.assertRaisesRegex(ApiProblem, "both single-value and IN"):
            self.plan(
                saved, selections={"mixed": dict(active=True, values={"key": [4]})}
            )
        # Fixed report conditions must not silently use a literal in place of an input.
        group = dict(conditions=[dict(INPUT, parameterId="key", value=3)])
        invalid = dict(INLINE, reportFilters=[group])
        with self.assertRaisesRegex(ApiProblem, "filter"):
            self.dashboard(invalid)
        with self.assertRaisesRegex(ApiProblem, "filter"):
            self.update(saved, invalid)
        # Existing definitions still need the execution check.
        stale = saved.model_copy(
            update={"tiles": [DashboardTile.model_validate(invalid)]}
        )
        with self.assertRaisesRegex(ApiProblem, "filter"):
            self.plan(stale)

    def test_editor_remembers_other_options_without_claiming_their_inputs(self):
        self.scope["alternatives"].append(
            dict(
                id="quantity",
                inputs=[dict(id="floor", type="integer")],
                conditions=[dict(INPUT, operator="gte", parameterId="floor")],
            )
        )
        self.publish()
        saved = self.dashboard(
            INLINE,
            optionalFilters=["completed"],
            selections={"completed": dict(active=True, values={"floor": 74123})},
        )
        plan = self.plan(saved)
        self.check(plan, prompt("completed"))
        self.assertEqual(plan.statement.parameters, ("complete",))
        self.assertNotIn("floor", str(viewer_plan(plan.document)))
        self.assertNotIn("74123", str(viewer_plan(plan.document)))

    def test_one_authority_controls_viewer_prompts_and_stream_metadata(self):
        self.publish()
        saved = self.dashboard(KPI, optionalFilters=["completed"])
        planning = DashboardPlanning(self.services, "author", saved)
        catalog = planning.model_catalog()
        self.assertEqual([s.id for s in planning.prompts], ["completed"])
        # A new revision or the loss of the rule's source hides the whole control.
        newer = self.model.model_copy(update={"revision": 2})
        self.assertFalse(viewer_scopes(newer, saved, catalog))
        restricted = SimpleNamespace(
            document={
                "tables": [
                    table
                    for table in catalog.document["tables"]
                    if table["name"] != "orders"
                ]
            }
        )
        self.assertFalse(viewer_scopes(self.model, saved, restricted))
        plan = self.plan(saved, planning=planning)

        async def start(role):
            access = Mock(
                spec=role, actor="author", operation=TargetOperation.REPORT_READ
            )
            access.grant = {"can_drill": False}
            services = SimpleNamespace(report_access=access, console=Mock())
            tiles = [{"tileId": "units", "plan": plan}]
            async with aclosing(
                streaming.events(services, "author", self.model, tiles)
            ) as events:
                frame = await anext(events)
            self.assertEqual(frame["type"], "start")
            services.console.reserve_read_target.assert_not_called()
            return frame["tiles"][0]["plan"]

        editor = asyncio.run(start(OwnerReportAccess))
        viewer = asyncio.run(start(ReportAccess))
        expected = dict(
            policyApplied=True, prompts=[prompt("completed", required=True)]
        )
        self.assertEqual(editor["filterCoverage"], expected)
        self.assertEqual(viewer["filterCoverage"], expected)
        for private in ("sql", "activeScopes", "parameterValues", "measure"):
            self.assertNotIn(private, viewer)

    def test_viewer_cannot_see_or_supply_unbound_legacy_inputs(self):
        self.scope.update(
            **alternatives(
                dict(INPUT, parameterId="minimum"),
                inputs=[dict(id="minimum", type="integer"), dict(id="legacy")],
            )
        )
        self.publish()
        saved = self.dashboard(
            INLINE,
            optionalFilters=["completed"],
            selections={
                "completed": dict(active=True, values=dict(minimum=7, legacy="secret"))
            },
        )
        submitted = ScopeSelection(active=True, values={"minimum": 5})
        planning = viewer_planning(
            self.services, "author", saved, {"completed": submitted}
        )
        plan = self.plan(planning.dashboard, planning=planning)
        self.assertEqual(plan.statement.parameters, (5,))
        self.check(plan, prompt("completed", used=["minimum"]))
        for private in ("legacy", "secret"):
            self.assertNotIn(private, str(viewer_plan(plan.document)))
        submitted.values["legacy"] = "guess"
        with self.assertRaises(ApiProblem) as error:
            viewer_planning(self.services, "author", saved, {"completed": submitted})
        self.assertEqual(error.exception.status_code, 403)

    def test_coverage_rejects_values_and_unbounded_lists(self):
        for prompts in (
            [dict(prompt("one"), value="secret")],
            [prompt("one", used=["input"] * 17)],
            [prompt("one")] * 21,
            [prompt("x" * 201)],
        ):
            with self.assertRaises(ValidationError):
                FilterCoverage.model_validate(
                    dict(policyApplied=False, prompts=prompts)
                )
