"""Model selection through the authoring boundary and public analytics dialects."""

from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.backends.registry import dialect
from schemii.common.backends.schema import SchemaColumn
from schemii.common.connections.operations import TargetBinding
from schemii.schemoo.catalog import ModelCatalog, source_issues, source_token
from schemii.schemoo.models import ExploreState, ModelDefinition, ModelPatch, ModelUpdate
from schemii.schemoo.routes import CreateRequest, create_model_from_source
from schemii.schemoo.service import (
    document, domain_query, patch_model_definition, plan_query,
    replace_model_definition, with_source_contract,
)
from schemii.schemoo.store import InMemoryModelRepository


def table(name, *fields):
    return dict(name=name, columns=[dict(name=f, dataType="integer", nullable=False, equalityGroup=1)
                                    for f in fields], primaryKey=[fields[0]])


def node(name, source):
    return dict(id=name, table=source, label=name.title())


def columns(model):
    return {t.name: [c.name for c in t.columns] for t in model.definition.sourceContract.tables}


def scope(identity, **input_options):
    option = dict(id="pick", inputs=[dict(id="value", **input_options)],
                  conditions=[dict(table="role", column="parent_id", parameterId="value")])
    return dict(id=identity, kind="conditional", alternatives=[option])


class SelectionTest(TestCase):
    def setUp(self):
        self.connection = "pg_" + "a" * 32
        identity = TargetIdentity(TargetResource("postgresql", ("db",)), "user", self.connection, 2, "reader")
        self.binding = TargetBinding("user", "schemoo", identity)
        self.live = dict(namespace="main", database="db", connectionRevision=2, fingerprint="first",
                         tables=[table("orders", "id", "tenant", "parent_id", "amount", "units", "unused"),
                                 table("people", "id", "tenant", "name", "other")], relationships=[])
        access = Mock(product="schemoo", requires_account=False)
        access.check_operation.return_value = self.binding
        access.get.return_value = SimpleNamespace(database="db", owner_id="user", revision=2)
        self.services = SimpleNamespace(models=InMemoryModelRepository(), connections=access, model_catalogs=Mock())
        self.rules = dict(root="role", nodes=[node("role", "orders")],
                          exposedFields=[dict(table="role", column="amount")])
        self.fk = dict(id="parent", sourceTable="orders", targetTable="people",
                       sourceNamespace="main", targetNamespace="main",
                       pairs=[dict(sourceColumn="parent_id", targetColumn="id")])

    def catalog(self, engine="sqlite"):
        fields = {t["name"]: {c["name"]: SchemaColumn(name=c["name"], ordinal=i, data_type=c["dataType"],
                                                        family="integer", nullable=c["nullable"])
                              for i, c in enumerate(t["columns"], 1)} for t in self.live["tables"]}
        return ModelCatalog(self.live, fields, dialect(engine))

    def create(self, **changes):
        self.services.model_catalogs.get.return_value = self.catalog()
        body = dict(name="Model", connectionId=self.connection, namespace="main", definition=self.rules,
                    sourceToken=source_token(self.binding, "main", self.live), catalogFingerprint=self.live["fingerprint"])
        return create_model_from_source(self.services, "user", CreateRequest.model_validate({**body, **changes}))

    def save(self, model, definition):
        self.services.model_catalogs.get.return_value = self.catalog()
        update = ModelUpdate(name="Updated", definition=definition, expected_revision=model.revision)
        return replace_model_definition(self.services, "user", model.id, update)

    def test_wide_catalog_create_reopen_replace_patch_and_drift(self):
        self.live["tables"].extend(table(f"other{i}", "id") for i in range(99))
        self.live["tables"][0] = table("orders", "id", "amount", *(f"value{i}" for i in range(1001)))
        self.rules["sourceContract"] = dict(tables=[dict(name="unknown")])
        created = self.create()
        reopened = self.services.models.get("user", created.id)
        self.assertEqual(columns(reopened), {"orders": ["id", "amount"]})
        self.assertEqual(reopened.definition.sourceContract.scope, "model")
        self.live["fingerprint"] = "changed"
        self.live["tables"][2]["columns"].clear()
        self.live["tables"][0]["columns"][2]["nullable"] = True
        explore = ExploreState(root="role", fields=self.rules["exposedFields"])
        for engine in ("postgresql", "sqlite"):
            plan = plan_query(self.catalog(engine), reopened.definition, explore, "first").document
            self.assertFalse(plan["sourceIssues"] or any("schema changed" in w for w in plan["warnings"]))
        saved = self.save(reopened, self.rules)
        self.assertEqual(saved.definition.sourceContract, reopened.definition.sourceContract)
        patch = ModelPatch(expected_revision=2, expose=[dict(table="role", column="value1000")])
        patched = patch_model_definition(self.services, "user", saved.id, patch)
        self.assertEqual(columns(patched), {"orders": ["id", "amount", "value1000"]})
        self.live["tables"][0]["columns"][-1]["nullable"] = True
        forged = document(patched.definition)
        forged["sourceContract"] = {}
        unreviewed = self.save(patched, forged)
        with self.assertRaises(ApiProblem) as failure:
            plan_query(self.catalog(), unreviewed.definition, explore)
        self.assertEqual(failure.exception.code, "model_source_drift")
        reviewed = document(unreviewed.definition)
        reviewed["sourceContract"]["tables"][0]["columns"][-1]["nullable"] = True
        self.assertFalse(source_issues(self.live, document(self.save(unreviewed, reviewed).definition)))

    def test_drafts_and_missing_or_overflowing_dependencies(self):
        self.assertEqual(columns(self.create(definition={})), {})
        self.rules["scopes"] = [scope("filter", domain={})]
        model = self.create()
        self.assertEqual(columns(model), {"orders": ["id", "parent_id", "amount"]})
        for domain in ({}, {"table": ""}, {"nodeId": "role", "labelColumn": "units"}):
            self.rules["scopes"] = [scope("filter", domain=domain)]
            model = self.save(model, self.rules)
            self.assertEqual(model.definition.scopes[0].alternatives[0].inputs[0].domain.column, "")
        self.rules["scopes"] = [scope("filter", domain=dict(table="people", column="id", labelColumn="name"))]
        model = self.save(model, self.rules)
        self.assertEqual(columns(model)["people"], ["id", "name"])
        self.live["tables"][1]["columns"].pop(2)
        self.assertIn("removed_column", {i["kind"] for i in source_issues(self.live, document(model.definition))})
        for domain in ({"table": "hidden"}, {"nodeId": "unknown"}, {"table": "people", "labelColumn": "name"}):
            with self.subTest(domain=domain), self.assertRaises(ApiProblem):
                self.save(model, dict(self.rules, scopes=[scope("filter", domain=domain)]))
        self.assertEqual(self.services.models.get("user", model.id), model)
        with self.assertRaises(ApiProblem) as stale:
            self.create(catalogFingerprint="outdated")
        self.assertEqual(stale.exception.status_code, 409)
        self.live["tables"][0] = table("orders", "id", *(f"f{i}" for i in range(1000)))
        with self.assertRaises(ApiProblem):
            self.create(definition=dict(self.rules, scopes=[]))  # amount is no longer readable
        fields = [dict(table="role", column=f"f{i}") for i in range(1000)]
        with self.assertRaises(ApiProblem) as limit:
            self.create(definition=dict(self.rules, scopes=[], exposedFields=fields))
        self.assertEqual(limit.exception.code, "model_source_limit")  # hidden PK makes 1,001

    def test_aliases_ordered_keys_and_hidden_calculation_inputs(self):
        self.fk["pairs"].append(dict(sourceColumn="tenant", targetColumn="tenant"))
        self.live["relationships"] = [self.fk, dict(self.fk, id="unused")]
        self.live["tables"][1]["uniqueKeys"] = [["tenant", "id"]]
        self.rules["nodes"].extend([node("buyer", "people"), node("seller", "people")])
        self.rules["edges"] = [dict(id=n, source="role", target=n, relationshipId="parent", enabled=False)
                               for n in ("buyer", "seller")]
        self.rules["exposedFields"] = [dict(table="calc", column="total")]
        output = dict(id="total", label="Total", operation="multiply", column="amount", operand="units",
                      conditions=[dict(table="role", column="id", compareColumn="tenant")])
        self.rules["nodes"].append(dict(node("calc", "orders"),
                                        derivation=dict(kind="row", source="role", outputs=[output])))
        self.rules["scopes"] = [scope("filter", domain=dict(nodeId="buyer", table="stale", column="id",
                                                            labelColumn="name"))]
        saved = self.create()
        self.assertEqual(columns(saved), {"orders": ["id", "tenant", "parent_id", "amount", "units"],
                                          "people": ["id", "tenant", "name"]})
        contract = saved.definition.sourceContract
        self.assertEqual([r.id for r in contract.relationships], ["parent"])
        self.assertEqual(document(contract)["relationships"][0]["pairs"], self.fk["pairs"])
        self.fk["pairs"].reverse()
        self.live["tables"][1]["uniqueKeys"].clear()
        self.live["tables"][0]["columns"][4]["nullable"] = True
        kinds = {issue["kind"] for issue in source_issues(self.live, document(saved.definition))}
        self.assertEqual(kinds, {"changed_relationship", "changed_unique_key", "changed_column"})
        self.rules["edges"][0]["target"] = "role"
        with self.assertRaises(ApiProblem):
            with_source_contract(self.catalog(), ModelDefinition.model_validate(self.rules))

    def test_each_parameter_keeps_its_own_lookup_when_keys_appear_or_disappear(self):
        self.rules["scopes"] = [scope("local")]
        original = self.create()
        self.live["relationships"].append(self.fk)
        self.rules["scopes"].append(scope("parent"))
        model = self.save(original, self.rules)
        self.assertEqual(columns(model)["people"], ["id", "name"])
        self.live["relationships"].insert(0, dict(self.fk, id="ambiguous"))
        self.rules["scopes"].append(scope("ambiguous"))
        model = self.save(model, self.rules)
        request = SimpleNamespace(alternative_id="pick", parameter_id="value", search="")
        for key, table_name in (("local", "orders"), ("parent", "people"), ("ambiguous", "orders")):
            request.scope_id = key
            sql = domain_query(self.catalog(), model, request).document["sql"]
            self.assertIn(f'"{table_name}"', sql)
        self.assertFalse(source_issues(self.live, document(model.definition)))
        self.live["relationships"].remove(self.fk)
        request.scope_id = "parent"
        with self.assertRaises(ApiProblem) as error:
            domain_query(self.catalog(), model, request)
        self.assertEqual(error.exception.code, "model_source_drift")
        self.assertEqual(source_issues(self.live, document(model.definition))[0]["kind"], "changed_lookup")
        repaired = deepcopy(self.rules)
        repaired["scopes"][1] = scope("parent", domain=dict(table="people", column="id"))
        self.assertEqual(columns(self.save(model, repaired))["people"], ["id"])

    def test_partial_evidence_cannot_acknowledge_defaults_on_source_changes(self):
        orders = self.live["tables"][0]
        orders["uniqueKeys"] = [["amount"]]
        model = self.create()
        orders.update(primaryKey=[], uniqueKeys=[])
        next(c for c in orders["columns"] if c["name"] == "amount")["nullable"] = True
        proposal = dict(name="orders", columns=[dict(name="amount", dataType="integer")])
        update = dict(self.rules, sourceContract=dict(tables=[proposal]))
        with self.assertRaisesRegex(ApiProblem, "primary key"):
            self.save(model, update)
        proposal["primaryKey"] = []
        partial = self.save(model, update)
        issues = source_issues(self.live, document(partial.definition))
        self.assertEqual({i["kind"] for i in issues}, {"changed_unique_key", "changed_column"})
        proposal["uniqueKeys"] = []
        proposal["columns"][0]["nullable"] = True
        self.assertFalse(source_issues(self.live, document(self.save(partial, update).definition)))

    def test_unreviewed_key_changes_cannot_replace_hidden_dependencies(self):
        self.live["relationships"] = [self.fk]
        self.rules["nodes"].append(node("buyer", "people"))
        self.rules["edges"] = [dict(id="to", source="role", target="buyer", relationshipId="parent")]
        model = self.create()
        saved = document(model.definition)
        orders = self.live["tables"][0]
        for source, field, value in [(orders, "primaryKey", ["tenant"]),
                                     (self.fk["pairs"][0], "sourceColumn", "tenant")]:
            with self.subTest(field=field):
                before = source[field]
                source[field] = value
                with self.assertRaises(ApiProblem):
                    self.save(model, saved)
                source[field] = before
        self.assertEqual(self.services.models.get("user", model.id), model)
        for name in ("id", "parent_id"):
            next(c for c in orders["columns"] if c["name"] == name)["dataType"] = "text"
        issues = source_issues(self.live, saved)
        self.assertEqual({i["column"] for i in issues}, {"id", "parent_id"})
        orders["primaryKey"] = saved["sourceContract"]["tables"][0]["primaryKey"] = ["tenant"]
        self.fk["pairs"][0]["sourceColumn"] = "tenant"
        saved["sourceContract"]["relationships"][0]["pairs"][0]["sourceColumn"] = "tenant"
        reviewed = self.save(model, saved)
        self.assertEqual(columns(reviewed)["orders"], ["tenant", "amount"])
        self.assertFalse(source_issues(self.live, document(reviewed.definition)))

    def test_saved_lookups_validate_only_their_own_value_and_label(self):
        self.live["relationships"] = [self.fk]
        self.rules["scopes"] = [scope("parent"), scope("local", type="source"),
                                scope("explicit", domain=dict(table="people", column="id", labelColumn="name"))]
        saved = self.create()
        request = SimpleNamespace(alternative_id="pick", parameter_id="value", search="")
        for index, change in ((0, "dataType"), (2, "nullable")):
            column = self.live["tables"][1]["columns"][index]
            before = column[change]
            column[change] = "text" if change == "dataType" else True
            for key in ("parent", "explicit"):
                request.scope_id = key
                with self.subTest(key=key, change=change):
                    with self.assertRaises(ApiProblem) as error:
                        domain_query(self.catalog(), saved, request)
                    self.assertEqual(error.exception.code, "model_source_drift")
            request.scope_id = "local"
            self.assertIn('"orders"', domain_query(self.catalog(), saved, request).document["sql"])
            column[change] = before
