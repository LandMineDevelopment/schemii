"""Compose saved measures through the ordinary authoring, plan and execution APIs."""

from copy import deepcopy

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.schemoo import ai_tools, models, routes, service
from testing import test_measure_queries as queries
from testing import test_model_summary as summary
from testing.test_model_measures import action, alternatives, field, readable

ORDER = field("order", "id")
LINE = field("sale", "id")
TOTAL = field("sale", "tenant")


def calculation(key, numerator, denominator=None):
    return dict(
        id=key,
        label=key.title(),
        operation="ratio" if denominator else "percent_of_total",
        visibility="visible",
        numeratorId=numerator,
        denominatorId=denominator or numerator,
        denominatorGrain="group" if denominator else "total",
        filterScope="filtered",
        displayFormat="percent",
    )


def explore(key, *groups, revision=1, **options):
    return dict(measure=dict(id=key, modelRevision=revision), fields=list(groups), **options)


class CalculatedMeasureTest(queries.MeasureQueryFixture):
    def setUp(self):
        super().setUp()
        self.measure.pop("timeField")
        self.measure.update(factKey=["id"], dimensions=[ORDER, LINE])
        self.denominator = dict(
            self.measure, id="visits", label="Visits", input=dict(TOTAL, family="integer")
        )
        self.scope.update(**alternatives(dict(table="tag", column="id", operator="lte", value=4)))
        self.rules["measures"].append(self.denominator)
        self.rules["exposedFields"].extend([ORDER, LINE, TOTAL])
        self.ratio = calculation("rate", "sold", "visits")
        self.share = calculation("share", "sold")
        self.rules["calculations"] = [self.ratio, self.share]

    def rows(self):
        # Each of the first two facts has two matching tags in the shared row fixture.
        self.connect("duckdb")
        rows = summary.ModelSummaryTest()
        self.addCleanup(rows.doCleanups)
        rows.setUp()
        rows.db.execute("""
            UPDATE lines SET quantity = CASE id WHEN 1 THEN 1 WHEN 2 THEN 9 ELSE quantity END,
                tenant = CASE id WHEN 1 THEN 2 WHEN 2 THEN 90 ELSE 1 END
        """)
        return rows.db

    def test_ratio_of_sums_and_scoped_total_before_preview_and_paging(self):
        db = self.rows()
        model = self.create()
        for args, expected in (
            (explore("rate"), [(10 / 92,)]),
            (explore("rate", ORDER), [(1, 1 / 2), (2, 9 / 90)]),
            (explore("share"), [(1.0,)]),
        ):
            statement, plan = self.execute(model, args)
            self.assertCountEqual(
                db.execute(statement.sql, statement.parameters).fetchall(), expected
            )
            self.assertEqual(plan["measure"]["outputIndex"], len(args["fields"]))
        args = explore("share", ORDER, limit=1, selections={"completed": dict(active=False)})
        statement, plan = self.execute(model, args)
        (row,) = db.execute(statement.sql, statement.parameters).fetchall()
        self.assertIn(row, [(1, 0.1), (2, 0.9)])
        self.assertEqual(statement.parameters, (4,))
        self.assertEqual(plan["measure"]["componentIds"], ["sold"])
        self.assertEqual(plan["measure"]["calculation"]["denominatorGrain"], "total")
        self.assertEqual(plan["measure"]["calculation"]["filterScope"], "filtered")
        self.assertTrue(plan["measure"]["effectiveScopes"][0]["requiredByMeasure"])
        self.assertNotIn("factKey", str(plan["measure"]))
        self.assertNotIn("tag", plan["outerNodes"])
        catalog = service.model_catalog(self.services, "author", model, require_readable=True)
        planner = service.QueryPlanner(catalog, model.definition, model_revision=1)
        full = planner.plan(models.ExploreState(**args), bounded=False).render()
        self.assertEqual(full.document["measure"], plan["measure"])
        self.assertCountEqual(
            db.execute(full.statement.sql, full.statement.parameters).fetchall(),
            [(1, 0.1), (2, 0.9)],
        )

    def test_conditional_path_active_selection_and_report_filters_survive_total(self):
        db = self.rows()
        self.scope["alternatives"][0]["conditions"][0]["value"] = 6
        self.rules["scopes"].extend(
            [
                dict(
                    id="eligible",
                    kind="conditional",
                    rowBehavior="require_matching",
                    **alternatives(dict(ORDER, operator="lte", value=2)),
                ),
                dict(
                    id="omit",
                    kind="required",
                    requirement="optional",
                    **alternatives(
                        dict(LINE, operator="ne", parameterId="ignored"),
                        inputs=[dict(id="ignored", type="integer")],
                    ),
                ),
            ]
        )
        model = self.create()
        active = {"omit": dict(active=True, values=dict(ignored="3"))}
        for selections, filters, shares in (
            ({}, [], [(1, 1 / 15), (2, 14 / 15)]),
            (active, [], [(1, 0.1), (2, 0.9)]),
            (active, [dict(conditions=[dict(LINE, value=2)])], [(2, 1.0)]),
            (
                {},
                [dict(mode="exists", conditions=[dict(table="tag", column="id", value=1)])],
                [(1, 1.0)],
            ),
        ):
            statement, plan = self.execute(
                model, explore("share", ORDER, selections=selections, reportFilters=filters)
            )
            self.assertCountEqual(
                db.execute(statement.sql, statement.parameters).fetchall(), shares
            )
            self.assertIn("eligible", [s["id"] for s in plan["measure"]["effectiveScopes"]])
            self.assertEqual(len(statement.parameters), 2 + len(selections) + len(filters))
        # A many-side row filter could multiply BOTH aggregates and still produce
        # a plausible percentage. The same final fanout guard must reject it.
        invalid = dict(conditions=[dict(table="tag", column="id", operator="not_null")])
        with self.assertRaisesRegex(ApiProblem, "Sale → Tag"):
            self.execute(model, explore("rate", ORDER, reportFilters=[invalid]))

    def test_null_zero_and_distinct_values_use_the_complete_input(self):
        db = self.rows()
        self.scope["alternatives"][0]["conditions"][0]["value"] = 6
        db.execute(
            "UPDATE lines SET tenant = CASE id WHEN 1 THEN 2 WHEN 2 THEN 0 WHEN 3 THEN 2 END"
        )
        db.execute("UPDATE lines SET quantity = NULL WHERE id = 3")
        self.rules["measures"].append(
            dict(
                self.denominator, id="people", aggregate="count_distinct", additivity="non_additive"
            )
        )
        self.rules["calculations"].append(calculation("people_share", "people"))
        model = self.create()
        for args, expected in (
            (explore("rate", LINE), [(1, 0.5), (2, None), (3, None), (4, None)]),
            (explore("people_share", ORDER), [(1, 0.5), (2, 1.0), (3, 0.0)]),
            (explore("rate", reportFilters=[dict(conditions=[dict(LINE, value=50)])]), [(None,)]),
        ):
            statement, _ = self.execute(model, args)
            self.assertCountEqual(
                db.execute(statement.sql, statement.parameters).fetchall(), expected
            )

    def test_nested_calculations_reuse_values_and_internal_names(self):
        db = self.rows()
        nested = calculation("measure_rows", "rate")
        nested.update(label='g0 " $1')
        self.rules["calculations"].insert(0, nested)
        self.denominator["dimensions"] = [ORDER]
        model = self.create()
        statement, plan = self.execute(model, explore("measure_rows", ORDER))
        info = plan["measure"]
        self.assertEqual(info["componentIds"], ["sold", "visits"])
        self.assertEqual(info["dimensions"], [ORDER])
        self.assertEqual(info["label"], nested["label"])
        self.assertEqual(info["outputIndex"], 1)
        self.assertEqual(statement.parameters, (4,))
        rows = dict(db.execute(statement.sql, statement.parameters).fetchall())
        self.assertAlmostEqual(rows[1], (1 / 2) / (10 / 92))
        self.assertAlmostEqual(rows[2], (9 / 90) / (10 / 92))
        with self.assertRaisesRegex(ApiProblem, "compatible grouping"):
            self.execute(model, explore("measure_rows", LINE))
        # Two independent shares require both total columns and both group
        # columns, with one share carried across the other calculation.
        self.rules["calculations"].extend(
            [
                calculation("visit_share", "visits"),
                calculation("relative", "share", "visit_share"),
            ]
        )
        statement, _ = self.execute(self.create(), explore("relative", ORDER))
        rows = dict(db.execute(statement.sql, statement.parameters).fetchall())
        self.assertAlmostEqual(rows[1], 0.1 / (2 / 92))
        self.assertAlmostEqual(rows[2], 0.9 / (90 / 92))
        chain = [self.ratio]
        for index in range(7):
            previous = chain[-1]["id"]
            chain.append(calculation(f"r{index}", previous, previous))
        self.rules["calculations"] = chain
        statement, _ = self.execute(self.create(), explore("r6"))
        self.assertEqual(db.execute(statement.sql, statement.parameters).fetchall(), [(1.0,)])
        self.assertLess(len(statement.sql), 4000)
        chain.append(calculation("too_deep", "r6", "sold"))
        with self.assertRaisesRegex(ApiProblem, "at most"):
            self.create()

    def test_dialects_and_date_binding(self):
        self.scope.update(
            **alternatives(
                dict(table="order", column="day", operator="lte", parameterId="date"),
                inputs=[dict(id="date", type="date", defaultValue="today")],
            )
        )
        self.rules["calculations"].append(calculation("relative", "rate"))
        for engine in ("postgresql", "sqlite", "duckdb"):
            with self.subTest(engine=engine):
                self.connect(engine)
                model = self.create()
                statement, plan = self.execute(model, explore("relative", ORDER, limit=1))
                self.assertEqual(
                    statement.parameters, (plan["parameterValues"]["completed"]["date"],)
                )
                self.assertEqual(statement.sql.upper().count("LIMIT"), 1)
                self.assertEqual(statement.sql.upper().count("CROSS JOIN"), 1)

    def test_reject_malformed_dependencies_and_incompatible_operands(self):
        for change in (
            dict(id="sold"),
            dict(id=" "),
            dict(label=" "),
            dict(expression="1 / 2"),
            dict(operation="sql"),
            dict(denominatorGrain="arbitrary"),
            dict(filterScope="unfiltered"),
            dict(numeratorId=dict(id="sold", modelRevision=1)),
        ):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                models.ModelDefinition.model_validate(
                    dict(self.rules, calculations=[dict(self.ratio, **change)])
                )
        for required in self.ratio.keys() - {"displayFormat"}:
            bad = self.ratio.copy()
            del bad[required]
            with self.subTest(required=required), self.assertRaises(ValidationError):
                models.ModelDefinition(calculations=[bad])
        original = deepcopy(self.rules)
        for steps, message in (
            ([dict(self.ratio, numeratorId="gone")], "missing"),
            ([dict(self.share, numeratorId="visits")], "same measure"),
            ([dict(self.share, denominatorGrain="group")], "total grain"),
            ([dict(self.ratio, denominatorGrain="total")], "same group"),
            ([calculation("a", "a")], "cycle"),
            ([calculation("a", "b"), calculation("b", "sold", "a")], "cycle"),
            ([dict(self.ratio, visibility="hidden"), calculation("part", "rate")], "visible"),
        ):
            self.rules = dict(original, calculations=steps)
            with self.subTest(steps=steps), self.assertRaisesRegex(ApiProblem, message):
                self.create()
        for changes, message in (
            (dict(factKey=["tenant", "line"]), "ordered fact key"),
            (dict(input=dict(TOTAL, table="other", family="integer")), "fact alias"),
            (dict(requiredScopeIds=[]), "filter scopes"),
            (dict(visibility="hidden"), "visible"),
            (
                dict(
                    input=dict(table="sale", column="note", family="text"),
                    aggregate="max",
                    displayFormat="auto",
                    additivity="non_additive",
                ),
                "numeric",
            ),
        ):
            self.rules = deepcopy(original)
            self.rules["exposedFields"].extend([field("sale", "note"), field("other", "tenant")])
            self.rules["measures"][1].update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ApiProblem, message):
                self.create()
        self.assertFalse(self.repository.list("author"))

    def test_legacy_replacement_explicit_clear_and_private_authoring(self):
        saved = self.create()
        draft = service.document(saved.definition)
        draft.pop("calculations")
        body = routes.ValidateRequest(
            expected_revision=1, definition=draft, explore=explore("rate")
        )
        self.assertEqual(self.call(routes.validate_model, saved, body)["measure"]["id"], "rate")
        body.definition = models.ModelDefinition(**draft, calculations=[])
        with self.assertRaisesRegex(ApiProblem, "Save model changes"):
            self.call(routes.validate_model, saved, body)
        legacy = deepcopy(self.rules)
        legacy.pop("calculations")
        legacy["measures"][0].update(label="Sales")
        updated = self.save(saved, legacy)
        self.assertEqual(updated.definition.calculations, saved.definition.calculations)
        with self.assertRaisesRegex(ApiProblem, "missing"):
            self.save(updated, dict(legacy, measures=[]))
        with self.assertRaisesRegex(ApiProblem, "Duplicate"):
            self.save(updated, dict(legacy, measures=[dict(self.measure, id="rate")]))
        with self.assertRaises(ApiProblem):
            service.patch_model_definition(
                self.services,
                "author",
                updated.id,
                models.ModelPatch(expected_revision=2, hide=[TOTAL]),
            )
        legacy.pop("measures")
        for source in (
            ai_tools.selected_context(self.services, "author", saved.id),
            ai_tools.execute_action(self.services, "author", saved.id, action("get_model")),
            ai_tools.tool_definitions(),
        ):
            self.assertNotIn("numeratorId", str(source))
            self.assertNotIn("percent_of_total", str(source))
        args = dict(name="Edited", expectedRevision=2)
        with self.assertRaises(ValidationError):
            action("update_model", **args, definition=dict(legacy, calculations=[]))
        receipt = ai_tools.execute_action(
            self.services, "author", updated.id, action("update_model", **args, definition=legacy)
        )
        self.assertNotIn("calculations", str(receipt))
        recovered = self.repository.get("author", saved.id)
        self.assertEqual(recovered.definition.named_measures, updated.definition.named_measures)
        cleared = self.save(recovered, dict(legacy, calculations=[]))
        self.assertNotIn("calculations", service.document(cleared.definition))
        self.assertEqual(cleared.definition.measures, updated.definition.measures)
        self.assertEqual(cleared.revision, 4)

    def test_copy_rebases_current_pins_only_and_preserves_original(self):
        model = self.create()
        current = self.save(model, self.rules)
        selected = explore("share", ORDER, revision=2)
        current = self.call(
            routes.update_explore,
            model,
            models.ExploreUpdate(expected_revision=1, explore=selected),
        )
        preview = self.call(
            routes.create_preview, current, models.PreviewCreate(name="Test", explore=selected)
        )
        args = models.ModelDuplicate(
            name="Copy",
            expected_revision=2,
            expected_layout_revision=1,
            expected_explore_revision=2,
        )
        duplicate = self.call(routes.duplicate_model, current, args)
        (reopened,) = routes.list_previews(duplicate.id, self.request, self.principal).previews
        self.assertEqual(reopened.explore, duplicate.explore)
        self.assertEqual(reopened.explore.measure.modelRevision, 1)
        self.assertEqual(duplicate.definition, current.definition)
        self.assertEqual(self.execute(duplicate, reopened.explore)[1]["measure"]["id"], "share")
        self.assertEqual(self.repository.get("author", model.id).explore.measure.modelRevision, 2)
        for changes in ({}, {"measure": None}):
            working = models.ExploreUpdate(expected_revision=2, explore=changes)
            edit = models.PreviewUpdate(name="Test", expected_revision=1, explore=changes)
            if not changes:
                with self.assertRaisesRegex(ApiProblem, "explicitly"):
                    self.call(routes.update_explore, current, working)
                with self.assertRaisesRegex(ApiProblem, "explicitly"):
                    self.call(routes.update_preview, current, edit, preview.id)
                continue
            self.assertIsNone(self.call(routes.update_explore, current, working).explore.measure)
            self.assertIsNone(
                self.call(routes.update_preview, current, edit, preview.id).explore.measure
            )
        self.share.update(visibility="hidden")
        hidden = self.save(duplicate, self.rules)
        with self.assertRaisesRegex(ApiProblem, "Reselect"):
            self.call(
                routes.duplicate_model,
                hidden,
                args.model_copy(update={"expected_explore_revision": 1}),
            )
        with self.assertRaises(ApiProblem) as stale:
            self.execute(hidden, reopened.explore)
        self.assertEqual(stale.exception.code, "measure_revision_conflict")
        with self.assertRaises(ApiProblem) as unavailable:
            self.execute(hidden, selected)
        self.assertEqual(unavailable.exception.code, "measure_unavailable")

    def test_denominator_needs_both_saved_and_current_readable_evidence(self):
        model = self.create()
        lines = next(t for t in model.definition.sourceContract.tables if t.name == "lines")
        lines.columns = [c for c in lines.columns if c.name != "tenant"]
        incomplete = self.repository.update(
            "author",
            model.id,
            models.ModelUpdate(expected_revision=1, name=model.name, definition=model.definition),
        )
        with self.assertRaises(ApiProblem) as drift:
            self.execute(incomplete, explore("rate", revision=2))
        self.assertEqual(drift.exception.code, "model_source_drift")
        fresh = self.create()
        self.session.inspect_readable.return_value = readable(denied="tenant")
        with self.assertRaises(ApiProblem) as revoked:
            self.execute(fresh, explore("rate"))
        self.assertEqual(revoked.exception.code, "model_source_drift")
        self.assertNotIn("tenant", str(revoked.exception.details))
        self.reserve.assert_not_called()
