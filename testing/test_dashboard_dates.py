"""Date shortcuts require both a known DATE predicate and public prompts."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from schemii.schemer import routes
from schemii.schemer.dashboard_dates import date_windows
from schemii.schemer.dashboard_models import Dashboard
from schemii.schemer.viewer import viewer_control
from schemii.schemoo import service
from schemii.schemoo.models import DomainValues, SchemooModel


class CalendarWindowTest(unittest.TestCase):
    def setUp(self):
        self.column = SimpleNamespace(family="date")
        self.catalog = SimpleNamespace(
            columns={"orders": {"placed": self.column}},
            document={"tables": [{"name": "orders", "columns": [{"name": "placed"}]}]},
        )
        common = dict(owner_id="owner", revision=1, name="Report",
                      created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
        self.model = SchemooModel.model_validate(dict(
            common, id="model_" + "1" * 32, connection_id="pg_" + "2" * 32,
            database="sample", namespace="public", definition={
                "nodes": [{"id": "alias", "table": "orders", "label": "Private"}],
                "scopes": [{
                    "id": "window", "kind": "required",
                    "alternatives": [{
                        "id": "dates",
                        "inputs": [{"id": k, "type": "date"} for k in ("to", "from")],
                        "conditions": [
                            {"parameterId": k, "operator": op, "column": "placed", "table": "alias"}
                            for k, op in (("to", "lt"), ("from", "gte"))
                        ],
                    }],
                }],
            },
        ))
        self.dashboard = Dashboard(**common, id="board", model_id=self.model.id, model_revision=1)
        self.scope = self.model.definition.scopes[0]
        self.option = self.scope.alternatives[0]
        self.upper = self.option.conditions[0]
        self.public = [viewer_control(self.model, self.scope)]
        self.expected = [{"scopeId": "window", "alternativeId": "dates",
                          "startId": "from", "endId": "to", "endExclusive": True}]

    def windows(self):
        return date_windows(self.model, self.public, self.catalog)

    def test_context_projects_only_authorized_ids_outside_the_definition(self):
        def context(edit, include):
            services = Mock()
            services.admin_config.console.maximum_statements_per_run = 7
            with (
                patch.object(routes, "prepare_dashboard", return_value=(self.dashboard, services, {"edit": edit})),
                patch.object(service, "load_model_with_profile", return_value=(self.model, Mock(id=self.model.connection_id))),
                patch.object(service, "model_catalog", return_value=self.catalog),
                patch.object(routes, "viewer_binding_key", return_value="opaque"),
            ):
                result = routes.dashboard_context("board", Mock(), Mock(user_id="user"), include)
                services.report_access.check.assert_called_once()
                return result

        for edit in (True, False):
            for include in (True, False):
                result = context(edit, include)
                self.assertEqual(result["model"]["dateWindows"], self.expected)
                self.assertEqual(result.get("maximumTiles"), 7 if edit else None)
                self.assertNotIn("dateWindows", result["model"]["definition"])
                if not edit:
                    self.assertEqual(result["model"]["definition"], {"scopes": self.public})
                    self.assertEqual(result["catalog"], {})
        self.dashboard.model_revision = 2
        self.assertEqual(context(False, True)["model"]["dateWindows"], [])
        self.dashboard.model_revision = 1
        self.scope.requirement = "optional"
        self.assertEqual(context(False, False)["model"]["dateWindows"], [])
        self.dashboard.optional_filters = ["window"]
        self.assertEqual(context(False, True)["model"]["dateWindows"], self.expected)
        self.catalog.document["tables"] = []
        self.assertEqual(context(False, True)["model"]["dateWindows"], [])

    def test_matches_both_prompt_ids_in_one_public_alternative(self):
        self.upper.operator = "lte"
        self.assertFalse(self.windows()[0]["endExclusive"])
        projected = self.public[0]["alternatives"][0]
        projected["id"] = "other"
        self.assertEqual(self.windows(), [])
        projected["id"] = "dates"
        projected["inputs"].pop()
        self.assertEqual(self.windows(), [])

    def test_does_not_assume_compatibility(self):
        domain = DomainValues(table="orders", column="placed")
        for item, key, value in [
            (self.upper, "column", "shipped"), (self.upper, "table", "other"),
            (self.upper, "parameterId", "from"), (self.upper, "allowNull", True),
            (self.upper, "operator", "eq"), (self.upper, "domain", domain),
            (self.upper, "value", "hidden"), (self.option.inputs[0], "domain", domain),
            (self.option.inputs[0], "type", "text"), (self.column, "family", "timestamp"),
            (self.scope, "alternatives", [self.option, self.option]),
            (self.option, "conditions", [*self.option.conditions, self.upper]),
            (self.model.definition.nodes[0], "derivation", object()),
        ]:
            with self.subTest(key=key), patch.object(item, key, value):
                self.assertEqual(self.windows(), [])
        self.catalog.columns.clear()
        self.assertEqual(self.windows(), [])
