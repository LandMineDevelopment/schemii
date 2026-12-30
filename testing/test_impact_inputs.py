"""Repairs must point to a writable control and survive final publication."""

from unittest.mock import patch

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.schemer import dashboard_routes
from schemii.schemer.impact_models import MAX_DASHBOARDS, ImpactRequest
from schemii.schemoo.models import ModelCreate
from testing.test_dashboard_measures import INLINE, INPUT, KPI, REGION, TAG
from testing.test_model_impact import ImpactFixture, findings
from testing.test_model_measures import alternatives


class ImpactInputs(ImpactFixture):
    def selected(self, dashboard_id, revision=1):
        return dashboard_routes.model_impact(
            self.model.id,
            ImpactRequest(expectedRevision=revision, dashboardId=dashboard_id),
            self.request,
            self.principal,
        )

    def test_review_beyond_library_limit_reads_only_the_requested_dashboard(self):
        self.start()
        store = self.services.dashboards
        for _ in range(MAX_DASHBOARDS):
            store.create("author", self.base)
        saved = self.dashboard(KPI)
        self.preview(fields=[INPUT])
        self.replace(self.model.definition)
        bulk = self.review(revision=2)
        self.assertEqual(bulk.dashboard_coverage, "partial")
        self.assertNotIn(saved.id, [item.id for item in bulk.dashboards])
        with (
            patch.object(store, "for_model", side_effect=AssertionError),
            patch.object(self.repository, "list_previews", side_effect=AssertionError),
        ):
            result = self.selected(saved.id, 2)
        self.assertEqual((result.model_revision, result.target_revision), (2, 2))
        self.assertEqual(result.dashboard_coverage, "complete")
        self.assertEqual(
            (result.previews, result.preview_coverage), ([], "unavailable")
        )
        (report,) = result.dashboards
        self.assertEqual((report.id, report.model_revision), (saved.id, 1))
        self.assertIn(("model_revision", "/modelRevision"), findings(report))
        self.assertEqual(store.get("author", saved.id), saved)
        with self.assertRaises(ApiProblem) as stale:
            self.selected(saved.id)
        self.assertEqual(stale.exception.code, "model_revision_conflict")

    def test_selected_dashboard_requires_the_same_owner_model_and_saved_definition(
        self,
    ):
        self.start()
        ids = ["dashboard_" + "0" * 32]
        for owner in ("author", "another"):
            other = self.repository.create(
                owner,
                ModelCreate.model_validate(
                    self.model.model_dump(include=set(ModelCreate.model_fields))
                ),
            )
            item = self.services.dashboards.create(
                owner, dict(self.base, modelId=other.id)
            )
            ids.append(item.id)
        for key in ids:
            with self.assertRaises(ApiProblem) as missing:
                self.selected(key)
            self.assertEqual(
                (missing.exception.status_code, missing.exception.code),
                (404, "dashboard_not_found"),
            )
        for request in (
            dict(dashboardId=""),
            dict(dashboardId=ids[0], definition=self.draft),
        ):
            with self.assertRaises(ValidationError):
                ImpactRequest.model_validate(dict(expectedRevision=1, **request))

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
