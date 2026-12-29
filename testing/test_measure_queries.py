"""Pinned Explore queries through the saved-model routes, planner and read boundary."""

from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import BackgroundTasks
from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.common.metadata.models import Principal
from schemii.schemoo import ai_tools, models, routes, service
from testing import test_model_measures as fixtures
from testing import test_model_summary as summary


def pin(revision=1):
    return dict(id="sold", modelRevision=revision)


class MeasureQueryFixture(fixtures.ModelFixture):
    def connect(self, engine, parts=("db",)):
        super().connect(engine, parts)
        self.request.app.state.auth.enabled = False
        self.services.console = Mock()
        # HTTP requests start with the root registry. Only a scoped connection
        # exposes the authoring operations used to verify a saved measure.
        root = SimpleNamespace(**vars(self.services))
        root.connections = SimpleNamespace(
            for_product=lambda product: self.access if product == "schemoo" else None
        )
        self.request.app.state.services = root
        self.reserve = self.services.console.reserve_read_target
        self.reserve.return_value = SimpleNamespace(
            id="receipt", model_dump=lambda **_: {}
        )

    def call(self, handler, model, body, *args):
        return handler(
            model.id, *args, body, request=self.request, principal=self.principal
        )

    def plan(self, model, **options):
        body = routes.PlanRequest(
            expected_revision=model.revision, explore=dict(measure=pin(), **options)
        )
        return self.call(routes.plan_model, model, body)

    def execute(self, model, explore, *, explain=False):
        kind = routes.ExplainRequest if explain else routes.ExecutionRequest
        body = kind(
            expected_revision=model.revision,
            explore=explore,
            console_id="con_" + "a" * 32,
        )
        tasks = BackgroundTasks()
        result = (routes.explain_model if explain else routes.execute_model)(
            model.id, body, self.request, tasks, self.principal
        )
        self.assertEqual(len(tasks.tasks), 1)
        options = self.reserve.call_args.kwargs
        self.assertEqual(options["expected"], self.binding)
        self.assertEqual(options["operation"], TargetOperation.MODEL_READ)
        self.assertEqual(options["explain_analyze"], False if explain else None)
        (statement,) = options["statements"]
        self.assertEqual(statement.purpose, "analytics")
        return statement, result["plan"]


class MeasureQueryTest(MeasureQueryFixture):
    def test_saved_groupings_count_equal_lines_once_and_preserve_scope_inputs(self):
        # Reuse the offline row fixture. Lines 1 and 2 each have two matching tags;
        # the independently required author rule excludes line 4 (quantity 7).
        rows = summary.ModelSummaryTest()
        self.addCleanup(rows.doCleanups)
        rows.setUp()
        self.connect("duckdb")
        tenant, order, tag = (
            fixtures.field("sale", "tenant"),
            fixtures.field("order", "id"),
            fixtures.field("tag", "id"),
        )
        self.measure.pop("timeField")
        self.measure.update(factKey=["id"], dimensions=[tenant, order])
        self.rules["exposedFields"].extend([tenant, order])
        self.scope["alternatives"] = [
            dict(id="first", conditions=[dict(tag, operator="lte", value=4)]),
            dict(
                id="since",
                inputs=[dict(id="start", type="integer")],
                conditions=[dict(tag, operator="gte", parameterId="start")],
            ),
        ]
        self.rules["scopes"].append(
            dict(
                id="eligible",
                kind="required",
                **fixtures.alternatives(
                    dict(table="sale", column="id", operator="lte", value=3)
                ),
            )
        )
        model = self.create()
        for group, expected in ((tenant, [(1, 10)]), (order, [(1, 5), (2, 5)])):
            explore = dict(
                fields=[group],
                measure=pin(),
                selections={"completed": dict(active=False)},
            )
            saved = self.call(
                routes.create_preview,
                model,
                models.PreviewCreate(name=group["column"], explore=explore),
            )
            loaded = routes.list_previews(
                model.id, self.request, self.principal
            ).previews[-1]
            self.assertEqual(loaded, saved)
            statement, plan = self.execute(model, loaded.explore)
            self.assertCountEqual(
                rows.db.execute(statement.sql, statement.parameters).fetchall(),
                expected,
            )
            self.assertNotIn("tag", plan["outerNodes"])
            self.assertIn("EXISTS", plan["sql"])
            self.assertIn("Units sold", plan["sql"])
            self.assertEqual(
                plan["measure"],
                dict(
                    **pin(),
                    label="Units sold",
                    aggregate="sum",
                    units="pieces",
                    displayFormat="number",
                    outputIndex=1,
                    dimensions=[tenant, order],
                    grain=dict(table="sale", keyCount=1),
                    effectiveScopes=[
                        dict(
                            id="completed",
                            alternativeId="first",
                            requiredByMeasure=True,
                        ),
                        dict(
                            id="eligible", alternativeId="only", requiredByMeasure=False
                        ),
                    ],
                ),
            )
            self.assertFalse(loaded.explore.selections["completed"].active)

        choice = dict(active=False, alternativeId="since", values={"start": "5"})
        statement, plan = self.execute(
            model, dict(measure=pin(), selections={"completed": choice})
        )
        self.assertEqual(
            rows.db.execute(statement.sql, statement.parameters).fetchall(), [(5,)]
        )
        self.assertEqual(plan["parameterValues"]["completed"], {"start": 5})
        self.assertEqual(
            plan["measure"]["effectiveScopes"][0]["alternativeId"], "since"
        )
        self.assertNotIn("start", str(plan["measure"]))
        self.assertEqual(plan["measure"]["outputIndex"], 0)
        for bad in (dict(alternativeId="gone"), dict(alternativeId="since")):
            with self.assertRaises(ApiProblem):
                self.plan(model, selections={"completed": bad})

    def test_only_emitted_scope_predicates_are_effective(self):
        tag = dict(table="tag", column="id", operator="not_null")
        for kind in ("required", "conditional"):
            self.rules["scopes"].append(
                dict(
                    id=kind,
                    kind=kind,
                    rowBehavior="keep_unmatched",
                    **fixtures.alternatives(tag),
                )
            )
        model = self.create()
        for membership in (False, True):
            filters = [dict(mode="exists", conditions=[tag])] if membership else []
            plan = self.plan(model, reportFilters=filters)
            self.assertEqual(
                plan["activeScopes"], ["completed", "required", "conditional"]
            )
            self.assertEqual('"tags"' in plan["sql"], membership)
            self.assertEqual(
                [s["id"] for s in plan["measure"]["effectiveScopes"]],
                plan["activeScopes"] if membership else ["completed"],
            )

    def test_only_compatible_dimensions_and_final_nonmultiplying_paths(self):
        model = self.create()
        region = fixtures.field("order", "region")
        tag = dict(table="tag", column="id", operator="not_null")
        for options in (
            dict(root="order"),
            dict(fields=[fixtures.field("order", "day")]),
            dict(fields=[fixtures.field("other", "line")]),
            dict(fields=[dict(region, aggregate="count")]),
            dict(fields=[dict(table="sale", column="quantity", aggregate="sum")]),
            dict(selections={"deleted": dict(active=True)}),
            dict(
                reportFilters=[
                    dict(conditions=[dict(table="sale", column="tenant", value=1)])
                ]
            ),
        ):
            with self.subTest(options=options), self.assertRaises(ApiProblem):
                self.plan(model, **options)
        for aggregate in ("sum", "min", "count_distinct"):
            self.measure.update(aggregate=aggregate, additivity="non_additive")
            model = self.create()
            with self.assertRaisesRegex(ApiProblem, "Sale → Tag .*to-tag"):
                self.plan(model, reportFilters=[dict(conditions=[tag])])
            self.plan(model, reportFilters=[dict(mode="exists", conditions=[tag])])
        self.rules["scopes"].extend(
            [
                dict(
                    id="keep",
                    kind="required",
                    rowBehavior="keep_unmatched",
                    **fixtures.alternatives(tag),
                ),
                dict(id="match", kind="required", **fixtures.alternatives(tag)),
            ]
        )
        with self.assertRaisesRegex(ApiProblem, "Sale → Tag"):
            self.plan(self.create())

    def test_saved_only_no_substitution_no_implicit_report_or_assistant_binding(self):
        model = self.create()
        explore = models.ExploreState(measure=pin())
        args = dict(expected_revision=1, explore=explore)
        expected = self.plan(model)
        self.assertEqual(expected["measure"]["grain"], dict(table="sale", keyCount=2))
        self.assertNotIn("tenant", str(expected["measure"]))
        self.assertNotIn("status", str(expected["measure"]))
        self.assertIn("complete", expected["sql"])
        self.assertEqual(
            self.call(routes.validate_model, model, routes.ValidateRequest(**args)),
            expected,
        )
        self.assertEqual(
            self.execute(model, explore, explain=True)[1]["measure"],
            expected["measure"],
        )
        self.measure.update(aggregate="count")
        with self.assertRaisesRegex(ApiProblem, "Save model changes"):
            self.call(
                routes.validate_model,
                model,
                routes.ValidateRequest(**args, definition=self.rules),
            )
        with self.assertRaises(ApiProblem):
            service.plan_query(self.catalog, model.definition, explore)
        with self.assertRaises(ApiProblem):
            service.QueryPlanner(self.catalog, model.definition, model_revision=1).plan(
                explore
            )
        for ref in ({"id": "sold"}, dict(pin(), aggregate="avg"), pin(True), pin(0)):
            with self.assertRaises(ValidationError):
                models.ExploreState(measure=ref)
        for name in ("validate_model", "plan_model", "execute_model"):
            with self.assertRaises(ValidationError):
                fixtures.action(
                    name,
                    expectedRevision=1,
                    explore=dict(
                        measure=pin(), fields=[fixtures.field("order", "region")]
                    ),
                )

    def test_current_revision_owner_visibility_and_readable_projection_on_every_use(
        self,
    ):
        model = self.create()
        self.session.inspect_readable.reset_mock()
        self.plan(model)
        self.assertEqual(self.session.inspect_readable.call_count, 1)
        body = routes.PlanRequest(expected_revision=1, explore=dict(measure=pin()))
        stranger = Principal(user_id="stranger", authentication_source="session")
        with self.assertRaises(ApiProblem) as denied:
            routes.plan_model(model.id, body, self.request, stranger)
        self.assertEqual(denied.exception.status_code, 404)
        for column in ("tenant", "quantity"):
            self.session.inspect_readable.return_value = fixtures.readable(
                denied=column
            )
            with self.assertRaises(ApiProblem) as drift:
                self.execute(model, body.explore)
            self.assertEqual(drift.exception.code, "model_source_drift")
            self.assertNotIn(column, str(drift.exception.details))
        self.assertEqual(self.session.inspect_readable.call_count, 3)
        self.access.check_operation.side_effect = ApiProblem(403, "revoked", "Denied")
        with self.assertRaisesRegex(ApiProblem, "Denied"):
            self.execute(model, body.explore)
        self.access.check_operation.side_effect = None
        self.session.inspect_readable.return_value = fixtures.readable()
        self.measure.update(visibility="hidden")
        hidden = self.save(model, self.rules)
        with self.assertRaises(ApiProblem) as stale:
            self.execute(hidden, body.explore)
        self.assertEqual(stale.exception.status_code, 409)
        for key in ("sold", "unknown"):
            with self.assertRaises(ApiProblem) as missing:
                self.execute(hidden, dict(measure=dict(pin(2), id=key)))
            self.assertEqual(missing.exception.code, "measure_unavailable")
        self.reserve.assert_not_called()

    def test_revision_change_during_catalog_inspection_prevents_reservation(self):
        model = self.create()

        def changed():
            self.repository.update(
                "author",
                model.id,
                models.ModelUpdate(
                    expected_revision=1, name="Changed", definition=model.definition
                ),
            )
            return fixtures.readable()

        self.session.inspect_readable.side_effect = changed
        with self.assertRaises(ApiProblem) as conflict:
            self.execute(model, dict(measure=pin()))
        self.assertEqual(conflict.exception.code, "model_revision_conflict")
        self.reserve.assert_not_called()

    def test_live_keys_alone_cannot_approve_incomplete_saved_evidence(self):
        model = self.create()
        # Simulate an incomplete stored baseline. Normal authoring builds this itself.
        baseline = model.definition.sourceContract
        for table in baseline.tables:
            table.uniqueKeys.clear()
        incomplete = self.repository.update(
            "author",
            model.id,
            models.ModelUpdate(
                expected_revision=1, name=model.name, definition=model.definition
            ),
        )
        with self.assertRaises(ApiProblem) as drift:
            self.execute(incomplete, dict(measure=pin(2)))
        self.assertEqual(drift.exception.code, "model_source_drift")
        self.reserve.assert_not_called()

    def test_working_and_saved_pins_do_not_rebind_on_duplicate_or_legacy_write(self):
        model = self.create()
        explore = dict(measure=pin())
        working = self.call(
            routes.update_explore,
            model,
            models.ExploreUpdate(expected_revision=1, explore=explore),
        )
        preview = self.call(
            routes.create_preview,
            model,
            models.PreviewCreate(name="Sales", explore=explore),
        )
        self.assertEqual(working.explore, preview.explore)
        self.assertNotIn("MeasureReference", str(ai_tools.tool_definitions()))
        for operation in ("get_model", "list_previews"):
            context = ai_tools.execute_action(
                self.services, "author", model.id, fixtures.action(operation)
            )
            self.assertNotIn("sold", str(context))
        with self.assertRaises(ApiProblem):
            self.call(
                routes.update_explore,
                model,
                models.ExploreUpdate(expected_revision=2, explore={}),
            )
        with self.assertRaises(ApiProblem):
            self.call(
                routes.update_preview,
                model,
                models.PreviewUpdate(name="Again", expected_revision=1, explore={}),
                preview.id,
            )
        self.measure.update(label="Items")
        current = self.save(working, self.rules)
        copy = models.ModelDuplicate(
            name="Copy",
            expected_revision=2,
            expected_explore_revision=2,
            expected_layout_revision=1,
        )
        with self.assertRaisesRegex(ApiProblem, "Reselect"):
            self.call(routes.duplicate_model, current, copy)
        update = models.ExploreUpdate(expected_revision=2, explore=dict(measure=pin(2)))
        current = self.call(routes.update_explore, current, update)
        copy.expected_explore_revision = current.explore_revision
        with self.assertRaisesRegex(ApiProblem, "Reselect"):
            self.call(routes.duplicate_model, current, copy)
        replace = models.PreviewUpdate(
            name="Items", expected_revision=1, explore=update.explore
        )
        self.call(routes.update_preview, current, replace, preview.id)
        duplicate = self.call(routes.duplicate_model, current, copy)
        (saved,) = routes.list_previews(
            duplicate.id, self.request, self.principal
        ).previews
        self.assertEqual(duplicate.explore, saved.explore)
        self.assertEqual(service.document(saved.explore)["measure"], pin())
        self.assertEqual(service.document(current.explore)["measure"], pin(2))
        self.assertEqual(self.plan(duplicate)["measure"]["label"], "Items")
        removed = self.call(
            routes.update_preview,
            duplicate,
            models.PreviewUpdate(
                name="Inline", expected_revision=1, explore=dict(measure=None)
            ),
            saved.id,
        )
        self.assertNotIn("measure", removed.explore.model_dump())
        clear = models.ExploreUpdate(expected_revision=1, explore=dict(measure=None))
        cleared = self.call(routes.update_explore, duplicate, clear)
        self.assertNotIn("measure", cleared.explore.model_dump())
