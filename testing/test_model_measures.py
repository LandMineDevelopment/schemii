"""Named measure authoring through the existing saved model boundaries."""

from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from pydantic import ValidationError

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetIdentity, TargetOperation, TargetResource
from schemii.common.backends import schema
from schemii.common.backends.registry import dialect
from schemii.common.connections.operations import TargetBinding, TargetPermissions
from schemii.common.metadata.models import Principal
from schemii.schemoo import ai_tools, models, routes, service, store
from schemii.schemoo.catalog import ModelCatalogs, source_issues, source_token
from schemii.schemoo.service import document


def relation(name, integers, **fields):
    fields = {**dict.fromkeys(integers.split(), "integer"), **fields}
    return schema.SchemaObject(
        namespace="main",
        kind="table",
        name=name,
        columns=tuple(
            schema.SchemaColumn(
                name=c, data_type=t, family=t, nullable=c == "nullable", ordinal=i
            )
            for i, (c, t) in enumerate(fields.items(), 1)
        ),
        primary_key=schema.SchemaKey(columns=("id",), validated=True),
        unique_constraints=(
            schema.SchemaKey(columns=("tenant", "line"), validated=True),
            schema.SchemaKey(columns=("nullable",), validated=True),
        )
        if name == "lines"
        else (),
    )


def readable(engine="postgresql", denied=None):
    live = schema.SchemaModel(
        engine=engine,
        namespace="main",
        database="db",
        fingerprint="current",
        objects=(
            relation(
                "lines",
                "id tenant line quantity order_id nullable",
                note="text",
                flag="boolean",
                payload="json",
                during="date_range",
            ),
            relation("orders", "id", region="text", day="date", status="text"),
            relation("tags", "id line_id"),
        ),
    )
    columns = frozenset((t.name, c.name) for t in live.tables for c in t.columns)
    if denied:
        columns = columns - {("lines", denied)}
    return schema.ReadableSchema(live, columns)


def field(table, column):
    return dict(table=table, column=column)


def alternatives(*conditions, inputs=()):
    return dict(
        alternatives=[dict(id="only", conditions=list(conditions), inputs=list(inputs))]
    )


def action(operation, **args):
    return ai_tools.validate_action(dict(operation=operation, args=args))


def edge(target, source_column, target_column="id"):
    return dict(
        id=f"to-{target}",
        source="sale",
        target=target,
        kind="logical",
        sourceColumn=source_column,
        targetColumn=target_column,
        cardinality="many_to_one",
    )


class ModelFixture(unittest.TestCase):
    def connect(self, engine, parts=("db",)):
        self.connection = "pg_" + "a" * 32
        resource = TargetResource(engine, parts)
        identity = TargetIdentity(resource, "author", self.connection, 2, "reader")
        self.binding = TargetBinding("author", "schemoo", identity)
        self.access = Mock(product="schemoo", requires_account=False, assistant=False)
        self.access.for_product.return_value = self.access
        self.access.get.return_value = SimpleNamespace(
            owner_id="author", revision=2, database="db"
        )
        self.access.check_operation.return_value = self.binding
        self.rights = TargetPermissions(grant_revision=4)
        self.access.check_permissions.return_value = (self.binding, self.rights)
        self.access.saved_binding.return_value = self.binding
        self.repository = store.InMemoryModelRepository()
        self.services = SimpleNamespace(
            connections=self.access,
            models=self.repository,
            model_catalogs=ModelCatalogs(),
        )
        self.session = Mock()
        source = readable(engine)
        self.session.inspect_readable.return_value = source
        self.session.inspect_catalog.return_value = source.schema
        adapter = Mock(database="db", dialect=dialect(engine))
        adapter.session.return_value = nullcontext(self.session)
        self.access.use_operation.return_value = nullcontext(
            SimpleNamespace(adapter=adapter)
        )
        self.catalog = self.services.model_catalogs.get(
            self.services, "author", self.connection, "main"
        )

        self.request = Mock()
        self.request.app.state.services = self.services

    def setUp(self):
        self.connect("postgresql", ("host", 5432, "db"))
        self.principal = Principal(user_id="author", authentication_source="session")
        self.measure = dict(
            id="sold",
            label="Units sold",
            visibility="visible",
            input=dict(table="sale", column="quantity", family="integer"),
            factKey=["tenant", "line"],
            aggregate="sum",
            additivity="additive",
            dimensions=[field("order", "region")],
            requiredScopeIds=["completed"],
            timeField=field("order", "day"),
            units="pieces",
            displayFormat="number",
        )
        self.condition = dict(table="order", column="status", value="complete")
        self.scope: dict = dict(
            id="completed",
            kind="required",
            requirement="optional",
            **alternatives(self.condition),
        )
        aliases = dict(order="orders", sale="lines", tag="tags", other="lines")
        self.rules: dict = dict(
            root="order",
            nodes=[
                dict(id=alias, table=table, label=alias.title())
                for alias, table in aliases.items()
            ],
            edges=[edge("order", "order_id"), edge("tag", "id", "line_id")],
            exposedFields=[
                field("sale", "quantity"),
                field("order", "region"),
                field("order", "day"),
                field("tag", "id"),
                field("other", "line"),
            ],
            scopes=[self.scope],
            measures=[self.measure],
        )

    def create(self):
        body = routes.CreateRequest.model_validate(
            dict(
                name="Sales",
                connectionId=self.connection,
                namespace="main",
                catalogFingerprint="current",
                sourceToken=source_token(self.binding, "main", self.catalog.document),
                definition=self.rules,
                explore=dict(
                    fields=[dict(table="sale", column="quantity", aggregate="sum")]
                ),
            )
        )
        return routes.create_model_from_source(self.services, "author", body)

    def save(self, model, definition):
        update = models.ModelUpdate(
            name=model.name, definition=definition, expected_revision=model.revision
        )
        return service.replace_model_definition(self.services, "author", model.id, update)


class ModelMeasureTest(ModelFixture):
    def test_create_reopen_rename_layout_stale_omission_and_clear(self):
        created = self.create()
        self.access.check_operation.assert_called_with(
            "author",
            self.connection,
            TargetOperation.MODEL_READ,
            expected=self.binding,
            locked=None,
        )
        self.session.inspect_readable.assert_called_once()
        with self.assertRaises(store.ModelNotFoundError):
            self.repository.get("stranger", created.id)
        reopened = models.SchemooModel.model_validate_json(
            created.model_dump_json(by_alias=True)
        )
        self.assertEqual(document(reopened.definition)["measures"], [self.measure])
        self.assertEqual((reopened.owner_id, reopened.revision), ("author", 1))
        self.measure.update(label="Items", visibility="hidden")
        renamed = self.save(reopened, self.rules)
        checked = self.access.check_operation.call_args.kwargs
        self.assertEqual(checked["expected"], self.binding)
        self.assertEqual(checked["expected_permissions"], self.rights)
        self.assertEqual(
            (renamed.revision, renamed.definition.measures[0].id), (2, "sold")
        )
        with self.assertRaises(store.ModelConflictError):
            self.save(reopened, dict(self.rules, measures=[]))
        point = models.ModelPosition(id="sale", x=1, y=2)
        layout = models.ModelLayout(positions=[point])
        move = models.LayoutUpdate(expected_revision=1, layout=layout)
        moved = self.repository.update_layout("author", created.id, move)
        self.assertEqual((moved.revision, moved.layout_revision), (2, 2))
        self.rules.pop("measures")
        kept = self.save(moved, self.rules)
        self.assertEqual(document(kept.definition)["measures"], [self.measure])
        self.assertEqual(kept.explore, created.explore)
        cleared = self.save(kept, dict(self.rules, measures=[]))
        self.assertFalse(cleared.definition.measures)
        self.assertNotIn("measures", document(cleared)["definition"])
        self.assertEqual(cleared.layout, moved.layout)

    def test_old_document_unrelated_draft_and_inline_plan(self):
        self.rules.pop("measures")
        old = self.create()
        self.assertNotIn("measures", document(old)["definition"])
        before = service.plan_query(self.catalog, old.definition, old.explore)
        self.rules["measures"] = [self.measure]
        updated = self.save(old, self.rules)
        after = service.plan_query(self.catalog, updated.definition, updated.explore)
        self.assertEqual(before.document, after.document)
        self.rules["scopes"].append(dict(id="draft", kind="conditional"))
        self.rules["root"] = ""
        self.assertEqual(self.save(updated, self.rules).revision, 3)
        self.scope["alternatives"] = []
        with self.assertRaisesRegex(ApiProblem, "alternatives"):
            self.create()

    def test_projected_catalog_dialects_use_the_same_fact_proof(self):
        for engine in ("sqlite", "duckdb"):
            with self.subTest(engine=engine):
                self.connect(engine)
                saved = self.create().definition
                self.assertEqual(saved.measures[0].factKey, ["tenant", "line"])

    def test_denied_and_incomplete_catalog_cannot_create(self):
        self.access.check_operation.side_effect = ApiProblem(403, "denied", "Denied")
        with self.assertRaisesRegex(ApiProblem, "Denied"):
            self.create()
        self.session.inspect_readable.assert_not_called()
        self.access.check_operation.side_effect = None
        self.rules["sourceContract"] = dict(
            tables=[dict(name="lines", uniqueKeys=[["tenant", "line"]])]
        )
        for name in ("quantity", "tenant"):
            self.session.inspect_readable.return_value = readable(denied=name)
            with self.subTest(name=name), self.assertRaises(ApiProblem):
                self.create()
        self.assertEqual(self.repository.list("author"), [])

    def test_private_writes_recheck_readability_on_the_pinned_profile(self):
        saved = self.create()
        self.session.inspect_readable.return_value = readable(denied="tenant")
        self.rules.pop("measures")
        ordinary = self.create()
        self.assertEqual(
            self.access.use_operation.call_args.args[2], TargetOperation.INSPECT_CATALOG
        )
        patch = models.ModelPatch(expected_revision=1, name="Changed")
        with self.assertRaises(ApiProblem):
            self.save(ordinary, dict(self.rules, measures=[self.measure]))
        with self.assertRaises(ApiProblem):
            service.patch_model_definition(self.services, "author", saved.id, patch)
        with self.assertRaises(ApiProblem):
            self.save(saved, self.rules)
        call = self.access.use_operation.call_args
        self.assertEqual(call.args[2], TargetOperation.INSPECT_READABLE)
        self.assertEqual(call.kwargs["expected"], self.binding)
        self.assertEqual(self.repository.get("author", saved.id), saved)

    def test_contract_rejects_duplicate_or_incomplete_measures(self):
        no_visibility = deepcopy(self.measure)
        del no_visibility["visibility"]
        for measures in (
            [self.measure, dict(self.measure, label="Other")],
            [no_visibility],
            [dict(self.measure, visibility="public")],
            [dict(self.measure, label="   ")],
            [dict(self.measure, id=" ")],
            [dict(self.measure, ownerId="another")],
            [dict(self.measure, factKey=["id", "id"])],
            [dict(self.measure, aggregate="none")],
            [dict(self.measure, dimensions=self.measure["dimensions"] * 2)],
            [dict(self.measure, requiredScopeIds=["completed", "completed"])],
            [dict(self.measure, id=str(i)) for i in range(101)],
        ):
            with self.subTest(size=len(measures)), self.assertRaises(ValidationError):
                models.ModelDefinition.model_validate(
                    dict(self.rules, measures=measures)
                )

    def test_reject_wrong_alias_type_grain_and_dimension_paths(self):
        self.rules["exposedFields"].extend(
            field("sale", c) for c in ("note", "flag", "payload")
        )
        original = deepcopy(self.measure)
        non_additive = dict(additivity="non_additive")
        flag = dict(table="sale", column="flag", family="boolean")
        note = dict(table="sale", column="note", family="text")
        for change in (
            dict(input=dict(original["input"], table="other")),
            dict(input=dict(original["input"], table="lines")),
            dict(input=dict(original["input"], family="float")),
            dict(input=note),
            dict(input=flag, aggregate="min", **non_additive),
            dict(input=note, aggregate="max", **non_additive),
            dict(aggregate="avg"),
            dict(aggregate="count_distinct"),
            dict(factKey=["tenant"]),
            dict(factKey=["line", "tenant"]),
            dict(factKey=["nullable"]),
            dict(timeField=field("order", "status")),
            dict(timeField=field("order", "region")),
            dict(dimensions=[field("sale", "payload")]),
            dict(dimensions=[field("sale", "id")]),
            dict(dimensions=[field("other", "line")]),
            dict(requiredScopeIds=["missing"]),
        ):
            self.rules["measures"] = [dict(original, **change)]
            with self.subTest(change=change), self.assertRaises(ApiProblem):
                self.create()
        self.rules["measures"] = [dict(original, dimensions=[field("tag", "id")])]
        with self.assertRaisesRegex(ApiProblem, "to-tag"):
            self.create()
        self.rules["measures"] = [
            dict(original, factKey=["id"], aggregate="avg", additivity="non_additive")
        ]
        self.create()
        self.rules["edges"].append(dict(edge("order", "order_id"), id="ambiguous"))
        with self.assertRaisesRegex(ApiProblem, "ambiguous"):
            self.create()

    def test_patch_and_legacy_replacement_recheck_all_dependencies(self):
        saved = self.create()
        self.rules.pop("measures")
        for edit in (
            dict(hide=[field("sale", "quantity")]),
            dict(hide=[field("order", "region")]),
            dict(hide=[field("order", "day")]),
            dict(edges=dict(remove=["to-order"])),
            dict(scopes=dict(remove=["completed"])),
        ):
            patch = models.ModelPatch.model_validate(dict(expectedRevision=1, **edit))
            with self.subTest(edit=edit), self.assertRaises(ApiProblem):
                service.patch_model_definition(self.services, "author", saved.id, patch)
        for change in (
            dict(kind="conditional"),
            dict(rowBehavior="keep_unmatched"),
            alternatives(),
            alternatives(dict(self.condition, parameterId="unknown")),
            alternatives(dict(table="other", column="line", value=1)),
            alternatives(field("order", "status")),
        ):
            with self.subTest(change=change), self.assertRaises(ApiProblem):
                self.save(saved, dict(self.rules, scopes=[dict(self.scope, **change)]))
        self.assertEqual(self.repository.get("author", saved.id), saved)
        updated = service.patch_model_definition(
            self.services,
            "author",
            saved.id,
            models.ModelPatch(expected_revision=1, name="Renamed"),
        )
        self.assertEqual(updated.definition.measures, saved.definition.measures)

    def test_measure_scope_operands_and_parameter_shape(self):
        bound = dict(table="order", column="status", parameterId="choice")
        during = dict(table="sale", column="during", operator="range_contains_date")
        choice = [dict(id="choice")]
        contains = dict(bound, operator="contains")
        date_input = dict(during, parameterId="choice")

        def deferred(condition, kind):
            return alternatives(condition, inputs=[dict(id="choice", type=kind)])

        for change in (
            alternatives(dict(self.condition, operator="contains", value=5)),
            alternatives(dict(during, value="2025-02-29")),
            alternatives(bound, dict(bound, operator="in"), inputs=choice),
            deferred(contains, "integer"),
            deferred(date_input, "number"),
            deferred(date_input, "boolean"),
            deferred(date_input, "uuid"),
        ):
            self.scope.update(change)
            with self.subTest(change=change), self.assertRaises(ApiProblem):
                self.create()
        for change in (
            alternatives(bound, dict(during, value="2024-02-29"), inputs=choice),
            deferred(contains, "source"),
            deferred(date_input, "text"),
            deferred(date_input, "date"),
        ):
            self.scope.update(change)
            self.create()

    def test_hidden_key_projection_drift_and_duplicate(self):
        saved = self.create()
        rules = document(saved.definition)
        tables = {t["name"]: t for t in rules["sourceContract"]["tables"]}
        self.assertEqual(tables["lines"]["uniqueKeys"], [["tenant", "line"]])
        self.assertEqual(
            {c["name"] for c in tables["lines"]["columns"]},
            {"id", "tenant", "line", "order_id", "quantity"},
        )
        self.assertNotIn("tenant", {f["column"] for f in rules["exposedFields"]})
        self.assertIn("status", {c["name"] for c in tables["orders"]["columns"]})
        live = deepcopy(self.catalog.document)
        lines, orders, _ = live["tables"]
        next(c for c in lines["columns"] if c["name"] == "note")["nullable"] = True
        self.assertEqual(source_issues(live, rules), [])
        lines["uniqueKeys"] = []
        next(c for c in orders["columns"] if c["name"] == "day")["dataType"] = "text"
        self.assertEqual(
            {issue["kind"] for issue in source_issues(live, rules)},
            {"changed_unique_key", "changed_column"},
        )
        copy = models.ModelDuplicate(
            name="Copy",
            expected_revision=1,
            expected_layout_revision=1,
            expected_explore_revision=1,
        )
        duplicate = routes.duplicate_model(saved.id, copy, self.request, self.principal)
        self.assertNotEqual(duplicate.id, saved.id)
        self.assertEqual(duplicate.definition, saved.definition)
        stale = copy.model_copy(update={"expected_revision": 2})
        with self.assertRaises(ApiProblem) as conflict:
            routes.duplicate_model(saved.id, stale, self.request, self.principal)
        self.assertEqual(conflict.exception.status_code, 409)
        self.session.inspect_readable.return_value = readable(denied="quantity")
        with self.assertRaises(ApiProblem):
            routes.duplicate_model(saved.id, copy, self.request, self.principal)

    def test_assistant_context_actions_and_replay_preserve_private_measures(self):
        saved = self.create()
        get = action("get_model")
        for context in (
            ai_tools.selected_context(self.services, "author", saved.id),
            ai_tools.execute_action(self.services, "author", saved.id, get),
            ai_tools.tool_definitions(),
        ):
            for private in ("measures", "factKey", "Units sold"):
                self.assertNotIn(private, str(context))
        base = dict(name="Renamed", expectedRevision=1)
        for measures in ([], [self.measure]):
            with self.assertRaises(ValidationError):
                rules = dict(self.rules, measures=measures)
                action("update_model", **base, definition=rules)
        self.rules.pop("measures")
        create = action(
            "create_model",
            name="Legacy",
            connectionId=self.connection,
            namespace="main",
            definition=self.rules,
        )
        receipt = ai_tools.execute_action(self.services, "author", None, create)
        self.assertFalse(
            self.repository.get("author", receipt["id"]).definition.measures
        )
        update = action("update_model", **base, definition=self.rules)
        receipt = ai_tools.execute_action(self.services, "author", saved.id, update)
        self.assertEqual(receipt["revision"], 2)
        self.assertNotIn("measures", str(receipt))
        self.assertEqual(
            self.repository.get("author", saved.id).definition.measures,
            saved.definition.measures,
        )
        self.rules["edges"] = []
        base["expectedRevision"] = 2
        update = action("update_model", **base, definition=self.rules)
        with self.assertRaisesRegex(ApiProblem, "Review unavailable sources"):
            ai_tools.execute_action(self.services, "author", saved.id, update)
