"""Numeric KPI references stay in the report, outside the measure query."""

from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.schemer import ai_tools, dashboard_routes
from schemii.schemer.dashboard_models import Dashboard, DashboardTile
from schemii.schemer.viewer import project_viewer_dashboard
from schemii.schemoo.service import document
from testing.test_calculated_measures import calculation
from testing.test_dashboard_measures import DashboardFixture, INLINE, KPI, REGION
from testing.test_model_impact import ImpactFixture
from testing.test_model_measures import field, readable

TARGET = dict(kind="target", value="9007199254740993.0001", favorable="higher")
BASELINE = dict(kind="baseline", value="-.05", favorable="lower")


class ComparisonTest(DashboardFixture):
    def test_only_plain_bounded_decimal_strings_on_kpis(self):
        for change in (
            dict(kind="last_run"),
            dict(favorable="up"),
            dict(unit="percent"),
            *(
                dict(value=v)
                for v in (
                    "",
                    True,
                    0,
                    3.2,
                    "1e3",
                    "NaN",
                    "-Infinity",
                    "1,000",
                    ".",
                    "１２",
                    "1\n",
                    "1" * 129,
                )
            ),
        ):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                DashboardTile(**INLINE, comparison={**TARGET, **change})
        with self.assertRaisesRegex(ValidationError, "Only KPI"):
            DashboardTile(**dict(INLINE, kind="aggregate"), comparison=TARGET)
        self.assertNotIn("comparison", DashboardTile(**INLINE).model_dump())

    def test_inline_saved_and_calculated_references_do_not_change_the_query(self):
        self.rules["calculations"] = [calculation("share", "sold")]
        self.publish("sqlite")
        share = dict(KPI, measure=dict(id="share", modelRevision=1))
        for tile, reference in (
            (INLINE, TARGET),
            (KPI, BASELINE),
            (share, dict(TARGET, value="0")),
        ):
            with self.subTest(tile=tile):
                plain = self.dashboard(tile)
                saved = self.dashboard(dict(tile, comparison=reference))
                reopened = Dashboard.model_validate_json(
                    saved.model_dump_json(by_alias=True)
                )
                self.assertEqual(
                    document(reopened)["tiles"][0]["comparison"], reference
                )
                self.assertEqual(
                    self.plan(plain).statement, self.plan(reopened).statement
                )
                self.assertNotIn("comparison", self.plan(reopened).document)
                self.assertNotIn("comparison", document(plain)["tiles"][0])

    def test_text_extremes_still_work_without_comparison_and_counts_are_numeric(self):
        note = field("sale", "note")
        self.rules["exposedFields"].append(note)
        self.measure.update(
            input=dict(note, family="text"),
            aggregate="max",
            additivity="non_additive",
            displayFormat="auto",
        )
        self.publish()
        text = dict(INLINE, measures=[dict(REGION, aggregate="min")])
        for tile in (text, KPI):
            saved = self.dashboard(tile)
            self.assertTrue(self.plan(saved).document["scalar"])
            with self.assertRaisesRegex(ApiProblem, "numeric measure"):
                self.dashboard(dict(tile, comparison=TARGET))
            with self.assertRaisesRegex(ApiProblem, "numeric measure"):
                self.update(saved, dict(tile, comparison=TARGET))
            self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
        count = dict(text, measures=[dict(REGION, aggregate="count_distinct")])
        self.assertTrue(
            self.plan(self.dashboard(dict(count, comparison=TARGET))).document["scalar"]
        )

    def test_legacy_assistant_and_explicit_edits_are_revision_guarded(self):
        self.publish()
        saved = self.dashboard(dict(INLINE, comparison=TARGET))
        for replacement in ([INLINE], []):
            with self.assertRaisesRegex(ApiProblem, "explicitly"):
                self.update(saved, *replacement)
        current = SimpleNamespace(dashboard=saved, permissions={"edit": True})
        action = dict(
            operation="update_dashboard",
            args=dict(self.base, expectedRevision=1, tiles=[INLINE]),
        )
        with self.assertRaisesRegex(ApiProblem, "Open the dashboard"):
            ai_tools._execute(
                current, "author", saved.id, ai_tools._ACTION.validate_python(action)
            )
        action["args"]["tiles"] = [dict(INLINE, comparison=None)]
        with self.assertRaises(ValidationError):
            ai_tools.validate_action(action)
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
        cleared = self.update(saved, dict(INLINE, comparison=None))
        self.assertNotIn("comparison", document(cleared)["tiles"][0])
        with self.assertRaises(ApiProblem):
            self.update(saved, dict(INLINE, comparison=BASELINE))
        pinned = self.update(cleared, dict(KPI, comparison=BASELINE))
        for ids in ([], ["other"], ["units", "units"]):
            with self.assertRaisesRegex(ApiProblem, "explicitly"):
                self.update(
                    pinned,
                    removedComparisonTileIds=ids,
                    removedMeasureTileIds=["units"],
                )
        empty = self.update(
            pinned, removedComparisonTileIds=["units"], removedMeasureTileIds=["units"]
        )
        self.assertEqual(empty.tiles, [])
        self.assertNotIn("removedComparisonTileIds", document(empty))

    def test_viewer_sees_only_authorized_references_without_the_saved_pin(self):
        self.publish()
        saved = self.dashboard(
            dict(KPI, comparison=TARGET), dict(INLINE, id="other", comparison=BASELINE)
        )
        prepared = saved, self.services, dict(edit=False, drill=False)
        with patch.object(dashboard_routes, "prepare_dashboard", return_value=prepared):

            def read():
                return document(
                    dashboard_routes.get_dashboard(
                        saved.id, self.request, self.principal
                    )
                )["tiles"]

            visible = read()
            self.assertEqual(
                [tile["comparison"] for tile in visible], [TARGET, BASELINE]
            )
            self.assertNotIn("measure", visible[0])
            self.assertEqual(visible[0]["measures"], [])
            self.session.inspect_readable.return_value = readable(denied="quantity")
            self.assertTrue(all("comparison" not in tile for tile in read()))
            self.access.check.side_effect = ApiProblem(
                403, "report_access_revoked", "Revoked"
            )
            with self.assertRaisesRegex(ApiProblem, "Revoked"):
                read()
        advanced = self.model.model_copy(update={"revision": 2})
        stale, _ = project_viewer_dashboard(advanced, saved, self.catalog)
        self.assertFalse(stale.has_comparisons)


class ComparisonImpactTest(ImpactFixture):
    def test_repin_to_a_text_extreme_requires_repair_only_with_a_comparison(self):
        self.start()
        saved = self.dashboard(dict(KPI, comparison=TARGET), dict(KPI, id="plain"))
        note = field("sale", "note")
        self.draft["exposedFields"].append(note)
        self.draft["measures"][0].update(
            input=dict(note, family="text"),
            aggregate="max",
            additivity="non_additive",
            displayFormat="auto",
        )
        compared, plain = self.review(self.draft).dashboards[0].tiles
        self.assertIn("repair", {issue.kind for issue in compared.issues})
        self.assertNotIn("repair", {issue.kind for issue in plain.issues})
        self.assertIn("repin", {issue.kind for issue in plain.issues})
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
