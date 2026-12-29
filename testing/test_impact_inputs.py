"""Repairs must point to a writable control and survive final publication."""

from unittest.mock import patch

from schemii.common.api.errors import ApiProblem
from testing.test_dashboard_measures import INLINE, KPI, REGION, TAG
from testing.test_model_impact import ImpactFixture, findings
from testing.test_model_measures import alternatives


class ImpactInputs(ImpactFixture):
    def test_forced_optional_filter_needs_a_dashboard_prompt(self):
        self.start()
        saved = self.dashboard(KPI)
        self.draft["scopes"][0].update(
            **alternatives(
                dict(TAG, operator="in", parameterId="tags"),
                inputs=[dict(id="tags", type="integer")],
            )
        )
        result = self.review(self.draft)
        report = result.dashboards[0]
        self.assertIn(("offer_filter", "/optionalFilters"), findings(report))
        self.assertFalse(any(i.code == "required_input" for i in report.tiles[0].issues))
        self.assertEqual(result.dashboard_coverage, "partial")
        self.replace(dict(self.draft, sourceContract=self.model.definition.sourceContract))
        self.base.update(modelRevision=2)
        tile = dict(KPI, measure=dict(KPI["measure"], modelRevision=2))
        updated = self.update(saved, tile, optionalFilters=["completed"])
        self.assertEqual(updated.model_revision, 2)
        self.assertEqual(self.review(revision=2).dashboard_coverage, "complete")

    def test_skipped_checks_on_tiles_and_previews_are_not_complete(self):
        self.rules["measures"] = []
        self.start()
        self.dashboard(dict(INLINE, detailFields=[REGION]))
        self.preview(fields=[REGION])
        self.draft["exposedFields"].remove(REGION)
        result = self.review(self.draft)
        self.assertEqual(result.dashboard_coverage, "partial")
        self.assertEqual(result.preview_coverage, "partial")

    def test_inline_update_checks_the_revision_after_validation(self):
        self.start()
        saved = self.dashboard(INLINE)
        store = self.services.dashboards
        write = store.update

        def concurrent_change(*args, **kwargs):
            self.replace(self.draft)
            return write(*args, **kwargs)

        with patch.object(store, "update", side_effect=concurrent_change):
            with self.assertRaises(ApiProblem) as conflict:
                self.update(saved, INLINE)
        self.assertEqual(conflict.exception.code, "model_revision_conflict")
        self.assertEqual(store.get("author", saved.id), saved)
