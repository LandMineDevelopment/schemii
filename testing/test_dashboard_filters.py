"""Offline guard for dashboard writes. Run with PYTHONPATH=src python testing/test_dashboard_filters.py."""

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import duckdb
from fastapi import Request

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.registry import dialect
from schemii.common.backends.schema import SchemaColumn
from schemii.common.metadata.models import Principal
from schemii.schemer import dashboard_routes
from schemii.schemer.dashboard_models import Dashboard, DashboardCreate, DashboardUpdate
from schemii.schemer.streaming import viewer_plan
from schemii.schemer.tile_queries import DashboardPlanning, tile_plan
from schemii.schemoo.catalog import ModelCatalog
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


class TileEligibilityTest(unittest.TestCase):
    def setUp(self):
        self.services = Mock()
        self.services.admin_config.console.maximum_statements_per_run = 20
        self.body = dict(name="Sales", modelId="model_" + "0" * 32, modelRevision=1)
        self.model = SimpleNamespace(catalog_fingerprint="test", definition=ModelDefinition.model_validate({
            "root": "customers", "nodes": [
                dict(id="customers", table="customers", label="Customers"),
                dict(id="summary", table="customers", label="By customer", derivation=dict(
                    kind="aggregate", source="customers", groupBy=["customer_id"],
                    outputs=[dict(id="amount", label="Amount", operation="sum", column="spend")],
                )),
            ],
        }))
        self.fields = [dict(table="customers", column=name)
                       for name in ["spend", "customer_id", *(f"c{i}" for i in range(63))]]
        columns = {f["column"]: SchemaColumn(name=f["column"], ordinal=i, data_type="integer",
                                            family="integer", nullable=False)
                   for i, f in enumerate(self.fields, 1)}
        self.catalog = ModelCatalog(
            dict(namespace="main", fingerprint="test", relationships=[],
                 tables=[dict(name="customers", primaryKey=["customer_id"],
                              columns=[dict(name=name) for name in columns])]),
            {"customers": columns}, dialect("sqlite"),
        )
        self.kpi = dict(id="total", title="Spend", kind="kpi", measures=[dict(self.fields[0], aggregate="sum")])

    def saved(self, *tiles):
        return Dashboard.model_validate(dict(self.body, id="report", ownerId="owner", revision=3,
                                             createdAt=1, updatedAt=2, tiles=list(tiles)))

    def validate(self, dashboard):
        with (patch.object(dashboard_routes, "load_model", return_value=self.model),
              patch.object(dashboard_routes, "model_catalog", return_value=self.catalog)):
            dashboard_routes.validate_dashboard(self.services, "owner", dashboard)

    def planner(self, dashboard):
        planning = DashboardPlanning(self.services, "owner", dashboard)
        planning.model, planning.catalog = self.model, self.catalog

        def plan(tile_id, selection=None):
            return tile_plan(self.services, "owner", dashboard, tile_id,
                             selection=selection, planning=planning)[1]
        return plan

    def test_grouped_summary_stays_a_table_even_when_its_plan_was_cached(self):
        grouped = dict(self.kpi, measures=[dict(table="summary", column="amount", aggregate="none")])
        table = dict(grouped, kind="aggregate", id="table")
        with self.assertRaisesRegex(ValueError, "Spend.*aggregation report"):
            DashboardCreate.model_validate(dict(self.body, tiles=[grouped]))
        with self.assertRaisesRegex(ValueError, "Spend.*aggregation report"):
            DashboardUpdate.model_validate(dict(self.body, tiles=[grouped], expectedRevision=3))
        legacy = self.saved(table, grouped)
        with self.assertRaisesRegex(ApiProblem, "aggregation report"):
            self.validate(legacy)
        repaired = DashboardUpdate.model_validate(dict(self.body, tiles=[table, self.kpi], expectedRevision=3))
        self.validate(repaired)
        statements = {}
        for engine in ("sqlite", "postgresql", "duckdb"):
            with self.subTest(engine=engine):
                self.catalog = replace(self.catalog, dialect=dialect(engine))
                plan = self.planner(legacy)
                rows = plan("table")
                with self.assertRaisesRegex(ApiProblem, "aggregation report"):
                    plan("total")
                total = self.planner(repaired)("total")
                self.assertTrue(viewer_plan(total.document)["scalar"])
                statements[engine] = rows.statement.sql, total.statement.sql
        grouped_sql, total_sql = statements["duckdb"]
        with duckdb.connect(":memory:") as db:
            db.execute("CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, spend INTEGER);"
                       "INSERT INTO customers VALUES (1, 80), (2, 20);")
            self.assertEqual(db.execute(grouped_sql).fetchall(), [(20,), (80,)])
            self.assertEqual(db.execute(total_sql).fetchall(), [(100,)])

    def test_optional_drill_counts_distinct_sources_including_all_outputs(self):
        measures = [dict(field, aggregate="sum") for field in self.fields[:64]]
        plain = dict(self.kpi, kind="aggregate", measures=measures)
        overlap = dict(plain, id="overlap", detailFields=self.fields[:2])
        oversized = dict(plain, id="too-many", detailFields=self.fields[-1:])
        self.validate(DashboardCreate.model_validate(dict(self.body, tiles=[plain, overlap])))
        with self.assertRaisesRegex(ValueError, "64 distinct"):
            DashboardCreate.model_validate(dict(self.body, tiles=[oversized]))
        plan = self.planner(self.saved(plain, overlap, oversized))
        selection = dict(dimensions=[], measureIndex=0)
        for key, available in (("total", False), ("overlap", True), ("too-many", False)):
            self.assertIs(viewer_plan(plan(key).document)["drillAvailable"], available)
        self.assertTrue(plan("overlap", selection).document["drill"])
        with self.assertRaisesRegex(ApiProblem, "detail columns"):
            plan("total", selection)
        with self.assertRaisesRegex(ApiProblem, "64 distinct"):
            plan("too-many", selection)


if __name__ == "__main__":
    unittest.main()
