"""Impact is a bounded Author read, independent of dashboard and model writes."""

from copy import deepcopy
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.middleware import permits_api
from schemii.common.backends import TargetOperation
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.metadata.models import get_current_principal
from schemii.schemer import dashboard_routes, model_impact
from schemii.schemer.impact_models import ImpactRequest
from schemii.schemoo.models import ModelCreate, ModelUpdate, PreviewCreate
from schemii.schemoo.service import document
from testing.test_calculated_measures import calculation
from testing.test_dashboard_measures import (
    DashboardFixture,
    INLINE,
    INPUT,
    KPI,
    REGION,
    TAG,
)
from testing.test_measure_queries import pin
from testing.test_model_measures import alternatives, field, readable

DAY = field("order", "day")
LINE = field("sale", "line")
GROUPED = dict(KPI, kind="aggregate", dimensions=[REGION], detailFields=[INPUT])


def findings(item):
    return {(issue.code, issue.path) for issue in item.issues}


class ImpactFixture(DashboardFixture):
    def start(self):
        self.publish()
        self.access.binding = self.access.check_operation.return_value
        self.services.admin_config.resources.maximum_model_document_bytes = 1_048_576
        self.services.console = Mock()
        self.draft = deepcopy(self.rules)

    def preview(self, name="Sample", **explore):
        return self.repository.create_preview(
            "author",
            self.model.id,
            PreviewCreate.model_validate(dict(name=name, explore=explore)),
        )

    def review(self, draft=None, *, revision=1, actor="author"):
        return dashboard_routes.model_impact(
            self.model.id,
            ImpactRequest(expected_revision=revision, definition=draft),
            self.request,
            self.principal.model_copy(update={"user_id": actor}),
        )

    def replace(self, definition):
        return self.repository.update(
            "author",
            self.model.id,
            ModelUpdate.model_validate(
                dict(name=self.model.name, definition=definition, expectedRevision=1)
            ),
        )


class ImpactTest(ImpactFixture):
    def test_read_only_wire_contract_and_rename_at_stable_ids(self):
        self.start()
        saved = self.dashboard(GROUPED, INLINE | {"id": "inline"})
        preview = self.preview(fields=[REGION], measure=pin())
        self.draft["nodes"][0]["label"] = "Purchase"
        self.draft["measures"][0]["label"] = "Items"
        app = FastAPI()
        app.state.services = self.services
        app.include_router(dashboard_routes.router)
        app.dependency_overrides[get_current_principal] = lambda: self.principal
        path = f"/api/v1/schemer/dashboards/models/{self.model.id}/impact"
        self.assertFalse(
            permits_api(path, "POST", ["schemer:access", "schemoo:access"])
        )
        self.assertTrue(permits_api(path, "POST", ["schemer:access", "schemer:author"]))
        self.session.reset_mock()
        with TestClient(app) as client:
            body = dict(expectedRevision=1, definition=self.draft)
            for invalid in (
                dict(body, ownerId="author"),
                dict(body, expectedRevision=True),
            ):
                self.assertEqual(client.post(path, json=invalid).status_code, 422)
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
        self.assertEqual((result["modelRevision"], result["targetRevision"]), (1, 2))
        self.assertEqual(
            (result["dashboardCoverage"], result["previewCoverage"]),
            ("complete", "complete"),
        )
        (dashboard,) = result["dashboards"]
        self.assertEqual((dashboard["id"], dashboard["revision"]), (saved.id, 1))
        named, inline = dashboard["tiles"]
        self.assertEqual(named["id"], "units")
        self.assertEqual(
            {(i["kind"], i["path"]) for i in named["issues"]},
            {
                ("rename", "/dimensions/0"),
                ("rename", "/measure"),
                ("repin", "/measure/modelRevision"),
            },
        )
        self.assertEqual(inline["issues"], [])
        self.assertEqual(result["previews"][0]["id"], preview.id)
        self.assertEqual(
            {i["kind"] for i in result["previews"][0]["issues"]}, {"rename", "repin"}
        )
        self.session.inspect_readable.assert_called_once()
        self.session.inspect_catalog.assert_not_called()
        self.assertEqual(self.services.console.mock_calls, [])
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
        self.assertEqual(self.repository.get("author", self.model.id), self.model)
        self.assertEqual(
            self.repository.list_previews("author", self.model.id), [preview]
        )

    def test_removed_fields_filters_aliases_and_atomic_repair_at_current_revision(self):
        self.rules.update(measures=[])
        self.rules["exposedFields"].append(LINE)
        self.start()
        report = dict(
            INLINE,
            kind="aggregate",
            dimensions=[REGION],
            detailFields=[LINE],
            reportFilters=[dict(conditions=[dict(INPUT, compareColumn="line")])],
        )
        saved = self.dashboard(report)
        self.preview(fields=[REGION, LINE], reportFilters=report["reportFilters"])
        self.draft["exposedFields"] = [INPUT, DAY]
        self.draft["nodes"].extend(
            [dict(id=k, table="orders", label="Order") for k in ("a", "b")]
        )
        result = self.review(self.draft)
        tile = result.dashboards[0].tiles[0]
        self.assertEqual(
            findings(tile),
            {
                ("field_not_exposed", path)
                for path in (
                    "/dimensions/0",
                    "/detailFields/0",
                    "/reportFilters/0/conditions/0/compareColumn",
                )
            },
        )
        self.assertEqual(
            findings(result.previews[0]),
            {
                ("field_not_exposed", path)
                for path in (
                    "/explore/fields/0",
                    "/explore/fields/1",
                    "/explore/reportFilters/0/conditions/0/compareColumn",
                )
            },
        )
        self.replace(self.draft)
        current = self.review(revision=2)
        self.assertEqual(current.target_revision, 2)
        self.assertEqual(findings(current.dashboards[0].tiles[0]), findings(tile))
        self.base.update(modelRevision=2)
        with self.assertRaises(ApiProblem):
            self.update(saved, report)
        self.assertEqual(self.services.dashboards.get("author", saved.id), saved)
        updated = self.update(saved, INLINE)
        self.assertEqual((updated.revision, updated.model_revision), (2, 2))
        with self.assertRaises(ApiProblem) as stale:
            self.update(saved)
        self.assertEqual(stale.exception.status_code, 409)
        self.assertEqual(self.services.dashboards.get("author", saved.id), updated)
        self.assertFalse(self.review(revision=2).dashboards[0].tiles[0].issues)

    def test_no_guessing_an_alias_replacement_or_disclosing_lost_access(self):
        self.start()
        self.dashboard(
            dict(INLINE, detailFields=[TAG]),
            INLINE | {"id": "raw"},
            dict(KPI, id="pinned"),
        )
        self.preview(fields=[TAG])
        self.draft["nodes"][2]["id"] = "replacement"
        self.draft["edges"][1]["target"] = "replacement"
        self.draft["exposedFields"].remove(TAG)
        self.draft["exposedFields"].append(field("replacement", "id"))
        result = self.review(self.draft)
        self.assertIn(
            ("field_removed", "/detailFields/0"),
            findings(result.dashboards[0].tiles[0]),
        )
        self.assertIn(
            ("field_removed", "/explore/fields/0"), findings(result.previews[0])
        )
        self.session.inspect_readable.return_value = readable(denied="quantity")
        result = self.review()
        self.assertEqual(result.dashboard_coverage, "partial")
        self.assertIn(
            ("source_unavailable", "/measures/0"),
            findings(result.dashboards[0].tiles[1]),
        )
        self.assertIn(
            ("source_unavailable", "/measure"), findings(result.dashboards[0].tiles[2])
        )
        for secret in (
            "quantity",
            "tenant",
            "lines",
            "sourceContract",
            "completed",
            "SELECT",
            "order_id",
        ):
            self.assertNotIn(secret, str(document(result)))

    def test_pinned_calculation_dimension_visibility_and_legacy_omission(self):
        self.rules["calculations"] = [calculation("share", "sold")]
        self.start()
        ref = dict(id="share", modelRevision=1)
        self.dashboard(dict(GROUPED, measure=ref))
        self.preview(fields=[REGION], measure=ref)
        legacy = {
            k: v for k, v in self.draft.items() if k not in ("measures", "calculations")
        }
        result = self.review(legacy)
        self.assertEqual(
            findings(result.previews[0]),
            {("measure_revision", "/explore/measure/modelRevision")},
        )
        self.draft["measures"][0]["dimensions"] = []
        result = self.review(self.draft)
        self.assertIn(
            ("invalid_measure_dimension", "/dimensions/0"),
            findings(result.dashboards[0].tiles[0]),
        )
        self.assertIn(
            ("invalid_measure_dimension", "/explore/fields/0"),
            findings(result.previews[0]),
        )
        self.draft["calculations"][0]["visibility"] = "hidden"
        result = self.review(self.draft)
        self.assertEqual(
            findings(result.dashboards[0].tiles[0]),
            {("measure_unavailable", "/measure")},
        )
        self.assertEqual(
            findings(result.previews[0]), {("measure_unavailable", "/explore/measure")}
        )

    def test_filter_roles_alternatives_values_and_pointer_escaping(self):
        key = "range/~"
        self.rules.update(measures=[])
        self.rules["scopes"].extend(
            [
                dict(
                    id=key,
                    kind="required",
                    **alternatives(
                        dict(INPUT, parameterId="start"),
                        inputs=[dict(id="start", type="text")],
                    ),
                ),
                dict(
                    id="conditional",
                    kind="conditional",
                    **alternatives(dict(INPUT, value=1)),
                ),
            ]
        )
        self.start()
        selections = {
            key: dict(values={"start": "private-value"}),
            "completed": dict(active=True),
        }
        self.dashboard(
            dict(INLINE, selections={"conditional": dict(alternativeId="only")}),
            optionalFilters=["completed"],
            selections=selections,
        )
        self.preview(fields=[REGION], selections=selections)
        optional, required, conditional = self.draft["scopes"]
        optional["requirement"] = "required"
        required["alternatives"][0]["inputs"][0]["type"] = "integer"
        conditional["kind"] = "required"
        result = self.review(self.draft)
        report = result.dashboards[0]
        self.assertIn(("invalid_optional_filter", "/optionalFilters/0"), findings(report))
        self.assertIn(("invalid_activation", "/selections/completed/active"), findings(report))
        self.assertIn(
            ("invalid_input", "/selections/range~1~0/values/start"), findings(report)
        )
        self.assertIn(
            ("invalid_override", "/selections/conditional"), findings(report.tiles[0])
        )
        self.assertIn(
            ("invalid_input", "/explore/selections/range~1~0/values/start"),
            findings(result.previews[0]),
        )
        self.assertNotIn("private-value", str(document(result)))
        conditional["kind"] = "conditional"
        conditional["alternatives"][0]["id"] = "changed"
        required["alternatives"][0]["inputs"][0]["id"] = "different"
        required["alternatives"][0]["conditions"][0]["parameterId"] = "different"
        self.draft["scopes"].remove(optional)
        report = self.review(self.draft).dashboards[0]
        self.assertIn(
            ("alternative_removed", "/selections/conditional/alternativeId"),
            findings(report.tiles[0]),
        )
        self.assertIn(("scope_removed", "/selections/completed"), findings(report))
        self.assertIn(
            ("input_removed", "/selections/range~1~0/values/start"), findings(report)
        )

    def test_owner_and_revision_before_inspection_and_after_waiting(self):
        self.start()
        for kwargs, status in ((dict(actor="another"), 404), (dict(revision=2), 409)):
            with self.assertRaises(ApiProblem) as failure:
                self.review(**kwargs)
            self.assertEqual(failure.exception.status_code, status)
        self.session.inspect_readable.assert_not_called()

        def change():
            self.replace(self.model.definition)
            return readable()

        self.session.inspect_readable.side_effect = change
        with self.assertRaises(ApiProblem) as stale:
            self.review(self.draft)
        self.assertEqual(stale.exception.code, "model_revision_conflict")
        self.assertEqual(stale.exception.details, {"currentRevision": 2})

    def test_authorization_is_separate_and_revocation_fails_closed(self):
        self.start()
        self.dashboard(INLINE)
        self.preview(name="Private preview", fields=[REGION])
        access = Mock()
        self.access.for_product.return_value = access
        access.check_permissions.side_effect = ConnectionNotFoundError("no access")
        with patch.object(self.repository, "list_previews") as load:
            result = self.review()
            load.assert_not_called()
        self.assertEqual(
            (result.dashboard_coverage, result.preview_coverage),
            ("complete", "unavailable"),
        )
        self.assertNotIn("Private preview", str(document(result)))
        self.access.for_product.assert_called_with("schemoo")
        access.check_permissions.assert_called_once_with(
            "author",
            self.connection,
            TargetOperation.MODEL_READ,
            also=(TargetOperation.INSPECT_READABLE,),
        )
        access.check_permissions.side_effect = None
        access.check_permissions.return_value = self.binding, self.rights
        access.check_operation.side_effect = ConnectionNotFoundError("gone")
        with self.assertRaises(ApiProblem) as error:
            self.review()
        self.assertEqual(error.exception.status_code, 404)
        self.access.check.side_effect = ApiProblem(
            403, "report_access_revoked", "Lost access"
        )
        access.check_operation.side_effect = None
        with self.assertRaises(ApiProblem) as revoked:
            self.review()
        self.assertEqual(revoked.exception.status_code, 403)

    def test_bulk_bounds_isolation_and_one_projection_for_all_checks(self):
        self.start()
        saved = self.dashboard(*(dict(INLINE, id=str(i)) for i in range(20)))
        self.dashboard(KPI)
        self.preview(fields=[INPUT])
        self.preview("Second", fields=[REGION])
        for owner in ("author", "another"):
            other = self.repository.create(
                owner,
                ModelCreate.model_validate(
                    self.model.model_dump(include=set(ModelCreate.model_fields))
                ),
            )
            self.services.dashboards.create(
                owner, dict(self.base, name="Other report", modelId=other.id)
            )
        self.session.reset_mock()
        with (
            patch.object(model_impact, "MAX_TILES", 20),
            patch.object(model_impact, "MAX_PREVIEWS", 1),
            patch.object(
                self.services.dashboards,
                "for_model",
                wraps=self.services.dashboards.for_model,
            ) as reports,
            patch.object(
                self.repository, "list_previews", wraps=self.repository.list_previews
            ) as previews,
        ):
            result = self.review(self.draft)
        reports.assert_called_once()
        previews.assert_called_once()
        self.session.inspect_readable.assert_called_once()
        self.assertEqual(
            (result.dashboard_coverage, result.preview_coverage), ("partial", "partial")
        )
        self.assertEqual([d.id for d in result.dashboards], [saved.id])
        self.assertEqual(len(result.dashboards[0].tiles), 20)
        self.assertEqual(len(result.previews), 1)
        self.assertNotIn("Other", str(document(result)))
        self.services.admin_config.resources.maximum_model_document_bytes = 50
        with self.assertRaises(ApiProblem) as limit:
            self.review(self.draft)
        self.assertEqual(limit.exception.status_code, 413)

    def test_disconnected_fields_and_new_required_prompt_are_distinct(self):
        self.rules["measures"] = []
        self.start()
        self.dashboard(dict(INLINE, kind="aggregate", dimensions=[REGION]))
        self.preview(fields=[INPUT])
        self.draft["edges"][0]["enabled"] = False
        result = self.review(self.draft)
        self.assertIn(
            ("field_disconnected", "/measures/0"),
            findings(result.dashboards[0].tiles[0]),
        )
        self.assertIn(
            ("field_disconnected", "/explore/fields/0"), findings(result.previews[0])
        )
        self.draft["edges"][0]["enabled"] = True
        self.draft["scopes"].append(
            dict(
                id="new",
                kind="required",
                **alternatives(
                    dict(INPUT, parameterId="count"),
                    inputs=[dict(id="count", type="integer")],
                ),
            )
        )
        result = self.review(self.draft)
        self.assertIn(("scope_changed", "/selections/new"), findings(result.dashboards[0]))
        self.assertFalse(result.dashboards[0].tiles[0].issues)
        self.assertIn(
            ("required_input", "/explore/selections/new/values/count"),
            findings(result.previews[0]),
        )
        self.draft["scopes"][-1].update(kind="conditional", rowBehavior="require_matching")
        tile = self.review(self.draft).dashboards[0].tiles[0]
        self.assertIn(("required_input", "/selections/new/values/count"), findings(tile))

    def test_incomplete_proposal_and_overflow_are_never_reported_as_complete(self):
        self.rules["calculations"] = [calculation("share", "sold")]
        self.start()
        self.dashboard(KPI)
        self.preview(
            fields=[REGION] * 64,
            reportFilters=[dict(conditions=[dict(REGION, value="East")])],
        )
        # Legacy editors omit the calculation collection. A colliding ID cannot be resolved.
        self.draft.pop("calculations")
        self.draft["measures"][0]["id"] = "share"
        self.draft["exposedFields"].remove(REGION)
        result = self.review(self.draft)
        self.assertIn(
            ("measure_unavailable", "/measure"), findings(result.dashboards[0].tiles[0])
        )
        self.assertEqual(result.dashboard_coverage, "partial")
        self.assertEqual(result.preview_coverage, "partial")
        self.assertEqual(result.previews[0].issues[-1].code, "more_issues")

    def test_missing_required_measure_filter_does_not_accuse_unrelated_pins(self):
        self.rules["measures"].append(
            dict(self.measure, id="independent", requiredScopeIds=[])
        )
        self.start()
        other = dict(KPI, id="other", measure=dict(pin(), id="independent"))
        self.dashboard(KPI, other)
        self.preview(measure=pin())
        self.draft["scopes"] = []
        result = self.review(self.draft)
        affected, independent = result.dashboards[0].tiles
        self.assertIn(("measure_unavailable", "/measure"), findings(affected))
        self.assertIn(
            ("measure_unavailable", "/explore/measure"), findings(result.previews[0])
        )
        self.assertFalse(any(issue.kind == "repair" for issue in independent.issues))
        self.assertEqual(result.dashboard_coverage, "partial")
