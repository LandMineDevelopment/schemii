"""Offline saved-revision handoffs through the route and registered dialects."""

import hashlib
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.api.errors import install_api_error_handlers
from schemii.common.backends.design import (
    CreationDialect,
    DesignColumn,
    DesignRelationship,
    DesignTrigger,
    DesignValidationError,
    SchemiiDesignContent,
    design_fingerprint,
)
from schemii.common.backends.registry import design_dialect
from schemii.common.metadata.models import get_current_principal
from schemii.schemii.designs.models import (
    SchemiiDesign,
    SchemiiDesignExportRequest,
    SchemiiDesignLayoutContent,
)
from schemii.schemii.designs.routes import router
from schemii.schemii.designs.service import export_design
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.workspaces.models import SchemiiWorkspace
from testing.test_migration_sources import DIALECT, table_design
from testing.test_postgres_dependencies import design_type, function, view
from testing.test_postgres_generation import pair


WORKSPACE = "ws_" + "f" * 32
FORMAT = "schemii_handoff"


def checksum(document):
    fields = {k: v for k, v in document.items() if k != "checksum"}
    data = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def handoff(content, revision=1, workspace=None):
    saved = SchemiiDesign(
        workspace_id=WORKSPACE,
        revision=revision,
        content=content,
        fingerprint=design_fingerprint(content),
    )
    request = SchemiiDesignExportRequest(
        expected_design_revision=revision, format=FORMAT
    )
    return json.loads(export_design(saved, request, workspace=workspace).content)


def sample():
    content = pair("primary", "index")
    items, orders = content.tables
    orders.indexes[0].name = "ordered"
    orders.indexes[0].predicate = "value::text <> 'privatePredicate'"
    orders.checks[0].expression = "value::text <> 'privateCheck'"
    orders.columns.append(
        DesignColumn(
            id="column_" + "2" * 32, name="parents", data_type="private.items[]"
        )
    )
    content.tables.reverse()
    content.types = [
        design_type(
            1, "CREATE DOMAIN approved AS private.state DEFAULT 'privateDefault'"
        ),
        design_type(2, "CREATE TYPE state AS ENUM ('privateEnum')"),
    ]
    items.columns.append(
        DesignColumn(id="column_" + "3" * 32, name="status", data_type="approved")
    )
    content.relationships = [
        DesignRelationship(
            id="fk_" + "1" * 32,
            name="item",
            source_table_id=orders.id,
            source_column_ids=[orders.columns[0].id],
            target_table_id=items.id,
            target_column_ids=[items.columns[0].id],
            on_delete="CASCADE",
        )
    ]
    content.functions = [
        function(
            "CREATE FUNCTION touch() RETURNS trigger LANGUAGE plpgsql AS "
            "$$BEGIN /*privateBody*/ RETURN NEW; END;$$"
        )
    ]
    content.views = [
        view(1, "a", "SELECT * FROM private.z, elsewhere.privateExternal"),
        view(2, "z", "SELECT * FROM orders /*privateComment*/", "materialized_view"),
    ]
    content.triggers = [
        DesignTrigger.model_validate(
            dict(
                id="trigger_" + "1" * 32,
                definition="CREATE TRIGGER audit BEFORE INSERT ON orders FOR EACH ROW "
                "EXECUTE FUNCTION touch('privateArgument')",
            )
        )
    ]
    return content


class DesignHandoff(TestCase):
    def test_route_pins_the_saved_revision_and_projects_checked_prerequisites(self):
        app = FastAPI()
        install_api_error_handlers(app)
        app.include_router(router)
        app.dependency_overrides[get_current_principal] = lambda: SimpleNamespace(
            user_id="owner"
        )
        designs = InMemoryDesignRepository()
        saved, _ = designs.initialize(
            "owner", WORKSPACE, sample(), SchemiiDesignLayoutContent()
        )
        workspaces = Mock()
        app.state.services = SimpleNamespace(designs=designs, workspaces=workspaces)
        stamp = "2026-01-01T00:00:00Z"
        workspaces.get.return_value = SchemiiWorkspace.model_validate(
            dict(
                id=WORKSPACE,
                name="privateTitle",
                revision=7,
                created_at=stamp,
                updated_at=stamp,
                connection_id="pg_" + "a" * 32,
                database="privateDatabase",
                namespace="private",
                tables=[],
                import_summary=dict(
                    catalog_fingerprint="b" * 64,
                    catalog_captured_at=stamp,
                    complete=False,
                    imported_objects={},
                    issues=[
                        dict(
                            category="privateGrant",
                            object_name="privateName",
                            reason="privateSample",
                        )
                    ],
                ),
            )
        )
        path = f"/workspaces/{WORKSPACE}/design/exports"
        body = dict(expectedDesignRevision=1, format=FORMAT)
        with TestClient(app) as client:
            stale = client.post(path, json=dict(body, expectedDesignRevision=0))
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()["error"]["code"], "design_conflict")
            file = client.post(path, json=body).json()
            self.assertEqual(client.post(path, json=body).json(), file)
            for format, media in (("postgresql_sql", "sql"), ("schemii_json", "json")):
                original = client.post(path, json=dict(body, format=format)).json()
                self.assertEqual(original["mediaType"], f"application/{media}")
                self.assertIn("privateBody", original["content"])
        workspaces.get.assert_called_with("owner", WORKSPACE)
        self.assertEqual(designs.get("owner", WORKSPACE), saved)
        self.assertEqual(file["workspaceId"], WORKSPACE)
        self.assertEqual(file["fileName"], "schemii-handoff-r1.json")
        self.assertEqual(file["mediaType"], "application/json")
        text = file["content"]
        self.assertEqual(file["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertNotRegex(
            text, r"private|elsewhere|[a-z]+_[a-f0-9]{32}|SELECT|CREATE|/\*"
        )
        self.assertNotIn(saved.fingerprint, text)
        document = json.loads(text)
        self.assertEqual(document["format"], FORMAT)
        self.assertEqual(document["formatVersion"], 1)
        self.assertEqual(document["designRevision"], 1)
        self.assertEqual(document["checksum"], checksum(document))
        self.assertFalse(document["blockers"])
        self.assertIn("incomplete", " ".join(document["warnings"]))
        self.assertIn("external", " ".join(document["warnings"]))
        self.assertIn("separate approval", " ".join(document["operatorSteps"]))
        self.assertIn("permanently", " ".join(document["boundaries"]))
        order = document["creationOrder"]
        self.assertEqual(
            [(step["name"], step["requires"]) for step in order],
            [
                ("state", []),
                ("approved", [1]),
                ("items", [2]),
                ("orders", [3]),
                ("item", [3, 4]),
                ("ordered", [4]),
                ("touch", []),
                ("z", [4]),
                ("a", [8]),
                ("audit", [4, 7]),
            ],
        )
        self.assertEqual(
            [s["name"] for s in order if s["externalPrerequisites"]], ["a"]
        )
        schema = document["dictionary"]
        self.assertEqual(schema["tables"][0]["columns"][1]["typeFamily"], "array")
        self.assertEqual(schema["tables"][1]["keys"][0]["columns"], ["value"])
        (fk,) = schema["relationships"]
        self.assertEqual((fk["sourceTable"], fk["targetTable"]), ("orders", "items"))
        self.assertEqual(fk["sourceColumns"], ["value"])
        self.assertEqual(fk["targetColumns"], ["value"])
        self.assertEqual(fk["onDelete"], "CASCADE")
        self.assertEqual(order[4]["sourceTable"], fk["sourceTable"])
        document["warnings"].clear()
        self.assertNotEqual(document["checksum"], checksum(document))

    def test_portable_source_warnings_are_signalled_without_disclosing_their_contents(
        self,
    ):
        stamp = "2026-01-01T00:00:00Z"
        workspace = SchemiiWorkspace.model_validate(
            dict(
                id=WORKSPACE,
                name="Local copy",
                revision=1,
                tables=[],
                created_at=stamp,
                updated_at=stamp,
                portable_warnings=["private expression"],
            )
        )
        result = handoff(sample(), workspace=workspace)
        self.assertIn("source warnings", " ".join(result["warnings"]))
        self.assertNotIn("private expression", json.dumps(result))
        self.assertEqual(result["checksum"], checksum(result))

    def test_checksum_covers_projected_structure_and_guidance_only(self):
        content = table_design(column={"defaultExpression": "'privateValue'"})
        table = content.tables[0]
        table.name = "café"
        table.columns.append(
            DesignColumn(
                id="column_" + "2" * 32,
                name="/*privateName*/",
                data_type="text",
                generated_expression="label || 'privateExpression'",
            )
        )
        document = handoff(content)
        self.assertNotIn("private", json.dumps(document))
        self.assertEqual(document["checksum"], checksum(document))
        table.columns[0].default_expression = "'privateReplacement'"
        table.columns[0].id = "column_" + "3" * 32
        self.assertEqual(document, handoff(content))
        self.assertNotEqual(document["checksum"], handoff(content, 2)["checksum"])
        table.columns[0].nullable = True
        self.assertNotEqual(document["checksum"], handoff(content)["checksum"])
        document["operatorSteps"].pop()
        self.assertNotEqual(document["checksum"], checksum(document))

    def test_quoted_names_and_ids_stay_redacted_across_references_and_blockers(self):
        content = pair("primary", None)
        parent, child = content.tables
        parent.name = "/*private*/ DROP TABLE users"
        child.name = WORKSPACE
        content.relationships = [
            DesignRelationship(
                id="fk_" + "1" * 32,
                name="parent",
                source_table_id=child.id,
                source_column_ids=[child.columns[0].id],
                target_table_id=parent.id,
                target_column_ids=[parent.columns[0].id],
            )
        ]
        document = handoff(content)
        self.assertNotRegex(json.dumps(document), "private|DROP|ws_")
        self.assertFalse(document["blockers"])
        steps = document["creationOrder"]
        self.assertNotEqual(steps[0]["name"], steps[1]["name"])
        (fk,) = document["dictionary"]["relationships"]
        self.assertEqual(steps[0]["name"], fk["targetTable"])
        self.assertEqual(steps[1]["name"], fk["sourceTable"])
        content.views = [
            view(1, "private--comment", 'SELECT * FROM "private--comment"')
        ]
        blocked = handoff(content)
        self.assertEqual(blocked["blockers"][0]["code"], "recursive_reference")
        self.assertNotRegex(json.dumps(blocked), "private|DROP|ws_")

    def test_blocked_creation_keeps_inventory_and_suppresses_partial_order(self):
        cycle = table_design()
        cycle.views = [view(1, "a", "SELECT * FROM b"), view(2, "b", "SELECT * FROM a")]
        sequence = table_design(
            "integer", column={"defaultExpression": "nextval('privateSeq')"}
        )
        sequence.types = [design_type(1, "CREATE DOMAIN first AS text")]
        parameter = table_design()
        parameter.views = [view(1, "v", "SELECT $1 AS privateParameter")]
        for content, code in (
            (cycle, "dependency_cycle"),
            (sequence, "external_sequence"),
            (parameter, "creation_blocked"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(DesignValidationError) as error:
                    DIALECT.export_design(content, "sql")
                if content is sequence:
                    self.assertEqual(
                        set(error.exception.details), {"object", "operation"}
                    )
                document = handoff(content)
                self.assertEqual(document["blockers"][0]["code"], code)
                self.assertEqual(document["creationOrder"], [])
                self.assertTrue(document["dictionary"]["tables"])
                self.assertNotIn("private", json.dumps(document))
                self.assertEqual(document["checksum"], checksum(document))

    def test_trigger_binding_distinguishes_local_and_external_qualifiers(self):
        design = sample()
        trigger = design.triggers[0]
        for schema, required in (("private", (4, 7)), ("other", (4,))):
            with self.subTest(schema=schema):
                design.triggers = [
                    DesignTrigger.model_validate(
                        dict(
                            id=trigger.id,
                            definition=trigger.definition.replace(
                                "touch(", f"{schema}.touch("
                            ),
                        )
                    )
                ]
                plan = DIALECT.creation_plan(design, namespace="private")
                self.assertEqual(plan.steps[-1].requires, required)
                self.assertEqual(plan.steps[-1].external, schema != "private")
                sql = DIALECT.export_design(design, "sql", namespace="private")
                self.assertIn(f"EXECUTE FUNCTION {schema}.touch(", sql)

    def test_only_qualified_non_catalog_calls_need_external_verification(self):
        design = table_design()
        for call, external in [
            ("elsewhere.make_sku()", True),
            ("books.missing()", True),
            ("pg_catalog.now()", False),
            ("now()", False),
        ]:
            with self.subTest(call=call):
                design.views = [view(1, "v", f"SELECT {call} AS val")]
                step = DIALECT.creation_plan(design, namespace="books").steps[-1]
                self.assertEqual(step.external, external)

    def test_creation_requires_local_routines_before_their_callers(self):
        routine = function(
            "CREATE FUNCTION make_sku() RETURNS integer LANGUAGE SQL AS 'SELECT 1'"
        )
        for call in ("make_sku()", "books.make_sku()"):
            with self.subTest(call=call):
                design = table_design("integer", column={"defaultExpression": call})
                design.functions = [routine]
                with self.assertRaises(DesignValidationError) as error:
                    DIALECT.export_design(design, "sql", namespace="books")
                self.assertEqual(
                    error.exception.details["code"], "unsupported_dependency"
                )
                if call == "make_sku()":
                    document = handoff(design)
                    self.assertEqual(document["creationOrder"], [])
                    self.assertEqual(
                        document["blockers"][0]["code"], "unsupported_dependency"
                    )
                    self.assertTrue(document["dictionary"]["tables"])

        # Views follow routines. Quoted SQL text is data, not a parsed call.
        design = table_design()
        design.functions = [routine]
        design.views = [
            view(1, "v", "SELECT make_sku() AS sku"),
            view(2, "literal", "SELECT 'make_sku()' AS label"),
        ]
        order = {s["name"]: s["requires"] for s in handoff(design)["creationOrder"]}
        self.assertEqual(order["v"], [2])
        self.assertEqual(order["literal"], [])

    def test_empty_is_distinct_from_blocked_and_other_design_dialects_still_load(self):
        document = handoff(SchemiiDesignContent(), revision=0)
        self.assertEqual(document["creationOrder"], [])
        self.assertEqual(document["blockers"], [])
        self.assertIn("no schema objects", " ".join(document["warnings"]))
        self.assertIsInstance(DIALECT, CreationDialect)
        sqlite = design_dialect({"engine": "sqlite", "version": 1})
        self.assertNotIsInstance(sqlite, CreationDialect)
