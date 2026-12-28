"""Offline guard for dashboard writes. Run with PYTHONPATH=src python testing/test_dashboard_filters.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import Request

from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.models import Principal
from schemii.schemer import dashboard_routes
from schemii.schemer.dashboard_models import DashboardUpdate
from schemii.schemoo.models import (
    ModelDefinition,
    ModelScope,
    ParameterInput,
    ScopeAlternative,
    ScopeSelection,
)


class DashboardFiltersTest(unittest.TestCase):
    def setUp(self):
        self.choice = ScopeAlternative.model_validate(
            {
                "id": "range",
                "inputs": [
                    {
                        "id": "start",
                        "type": "integer",
                        "label": "Start at",
                        "defaultValue": "1",
                    }
                ],
                "conditions": [
                    {
                        "table": "orders",
                        "column": "id",
                        "operator": "gte",
                        "parameterId": "start",
                    }
                ],
            }
        )
        self.scope = ModelScope(
            id="first",
            kind="required",
            label="First order",
            alternatives=[self.choice, ScopeAlternative(id="all")],
        )
        self.services = Mock()
        self.services.admin_config.console.maximum_statements_per_run = 20
        app = SimpleNamespace(state=SimpleNamespace(services=self.services))
        self.request = Request({"type": "http", "app": app})
        self.principal = Principal(user_id="owner", authentication_source="session")
        self.body = DashboardUpdate.model_validate(
            {
                "name": "Orders",
                "modelId": "model_" + "0" * 32,
                "modelRevision": 1,
                "expectedRevision": 3,
                "selections": {"first": {"values": {"start": "555"}}},
            }
        )

    def save(self):
        model = SimpleNamespace(definition=ModelDefinition(scopes=[self.scope]))
        with (
            patch.object(
                dashboard_routes, "owned_report_services", return_value=self.services
            ),
            patch.object(dashboard_routes, "load_model", return_value=model),
        ):
            dashboard_routes.update_dashboard(
                "orders", self.body, self.request, self.principal
            )

    def test_reject_before_write_then_correct_against_original_revision(self):
        selection = self.body.selections["first"]
        selection.values["start"] = "bad"
        with self.assertRaisesRegex(
            ApiProblem, "First order: Start at requires a whole number"
        ) as caught:
            self.save()
        error = caught.exception
        self.assertEqual(
            (error.status_code, error.code), (422, "invalid_dashboard_filter")
        )
        self.assertEqual(error.details, {"scopeId": "first", "parameterId": "start"})
        self.services.dashboards.update.assert_not_called()
        selection.values["start"] = "9007199254740993"
        self.save()
        self.services.dashboards.update.assert_called_once_with(
            "owner", "orders", self.body
        )
        self.assertEqual(self.body.expected_revision, 3)
        self.assertEqual(selection.values["start"], "9007199254740993")

    def test_only_active_inputs_in_the_chosen_alternative_are_checked(self):
        self.scope.requirement = "optional"
        self.body.optional_filters = ["first"]
        selection = self.body.selections["first"]
        selection.values["start"] = "bad"
        self.save()
        selection.active = True
        selection.alternativeId = "all"
        self.save()
        selection.alternativeId = "range"
        with self.assertRaises(ApiProblem):
            self.save()
        selection.values.clear()
        self.save()  # Uses the default.
        self.choice.inputs[0].defaultValue = ""
        self.save()  # A definition can be authored before the runtime prompt is filled in.

    def test_use_the_same_type_and_list_rules_as_execution(self):
        for kind, value in (
            ("date", "2026-02-29"),
            ("number", "NaN"),
            ("boolean", "yes"),
            ("integer", ["1"]),
        ):
            with self.subTest(kind=kind):
                self.choice.inputs[0] = ParameterInput.model_validate(
                    {"id": "start", "type": kind}
                )
                self.body.selections["first"] = ScopeSelection.model_validate(
                    {"values": {"start": value}}
                )
                with self.assertRaises(ApiProblem):
                    self.save()
        self.choice.conditions[0].operator = "in"
        self.body.selections["first"].values["start"] = ["1", "bad"]
        with self.assertRaises(ApiProblem):
            self.save()
        self.services.dashboards.update.assert_not_called()
        self.body.selections["first"].values["start"] = ["1", "2"]
        self.save()


if __name__ == "__main__":
    unittest.main()
