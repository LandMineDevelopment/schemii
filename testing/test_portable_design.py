"""Offline portable-file checks at the authenticated routes and repository writers."""

import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.api.errors import install_api_error_handlers
from schemii.common.auth.middleware import AuthenticationMiddleware
from schemii.common.auth.sessions import SessionIdentity
from schemii.common.backends.design import (
    SchemiiDesignContent,
    authored_content_document,
    design_fingerprint,
)
from schemii.schemii.designs.importer import initial_layout
from schemii.schemii.designs.portable import MAX_FILE_BYTES
from schemii.schemii.designs.routes import router
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.workspaces.models import WorkspaceCreateRecord, WorkspaceImportSummary
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.store import (
    InMemoryWorkspaceRepository,
    WorkspaceDesignBootstrap,
    WorkspaceStorageUnavailableError,
)

ROOT = "/api/v1/schemii/workspaces"
REVIEW = ROOT + "/design-import/review"
CONFIRM = ROOT + "/design-import/confirm"
COLUMN = "column_" + "1" * 32
TABLE = "table_" + "2" * 32


def authored():
    return SchemiiDesignContent.model_validate(
        dict(
            tables=[
                dict(
                    id=TABLE,
                    name="items",
                    columns=[
                        dict(
                            id=COLUMN,
                            name="label",
                            dataType="text",
                            nullable=False,
                            notNullConstraintName="named",
                            defaultExpression=f"'{COLUMN}'",
                        ),
                        dict(
                            id="column_" + "3" * 32,
                            name=COLUMN,
                            dataType="text",
                            generatedExpression="lower(label)",
                            generatedSourceColumnIds=[COLUMN],
                        ),
                    ],
                    keys=[
                        dict(id="key_" + "4" * 32, kind="primary", name="pk", columnIds=[COLUMN])
                    ],
                    checks=[
                        dict(
                            id="check_" + "5" * 32,
                            name="present",
                            expression="label <> ''",
                            columnIds=[COLUMN],
                        )
                    ],
                    indexes=[
                        dict(
                            id="index_" + "6" * 32,
                            name="lower_label",
                            expression="lower(label)",
                            expressionSourceColumnIds=[COLUMN],
                            predicate="label IS NOT NULL",
                            predicateColumnIds=[COLUMN],
                            includeColumnIds=["column_" + "3" * 32],
                        )
                    ],
                )
            ],
            relationships=[
                dict(
                    id="relationship_" + "7" * 32,
                    name="parent",
                    sourceTableId=TABLE,
                    targetTableId=TABLE,
                    sourceColumnIds=[COLUMN],
                    targetColumnIds=[COLUMN],
                )
            ],
            types=[dict(id="type_" + "8" * 32, definition="CREATE TYPE mood AS ENUM ('bien')")],
            views=[
                dict(
                    id="view_" + "9" * 32,
                    name="café",
                    kind="materialized_view",
                    definition=f"SELECT '{TABLE}' AS x",
                    populateOnCreate=False,
                )
            ],
            functions=[
                dict(
                    id="function_" + "a" * 32,
                    definition=(
                        "CREATE FUNCTION audit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"
                    ),
                )
            ],
            triggers=[
                dict(
                    id="trigger_" + "b" * 32,
                    definition=(
                        "CREATE TRIGGER log BEFORE INSERT ON items FOR EACH ROW EXECUTE FUNCTION audit()"
                    ),
                )
            ],
        )
    )


def encode(document):
    document.pop("checksum")
    raw = json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return json.dumps(dict(document, checksum=hashlib.sha256(raw.encode()).hexdigest()))


async def inline(operation, *args):
    return operation(*args)


class PortableDesign(TestCase):
    def setUp(self):
        self.designs = InMemoryDesignRepository()
        self.workspaces = InMemoryWorkspaceRepository(designs=self.designs)
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v1/schemii")
        install_api_error_handlers(self.app)
        self.app.state.services = SimpleNamespace(workspaces=self.workspaces, designs=self.designs)
        self.auth = self.app.state.auth = Mock(enabled=True)
        self.actor = SessionIdentity({"id": "author"}, ["schemii:access"])
        self.auth.authorize_session.return_value = self.actor
        self.app.add_middleware(AuthenticationMiddleware, run_native=inline)
        self.client = TestClient(
            self.app, base_url="https://localhost", headers={"Origin": "https://localhost"}
        )
        self.addCleanup(self.client.close)
        self.source = self.workspaces.create("author", WorkspaceCreateRecord(name="Books"))

    def export(self, workspace, revision=0, format="schemii_portable"):
        response = self.client.post(
            f"{ROOT}/{workspace}/design/exports",
            json={
                "expectedDesignRevision": revision,
                "format": format,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["content"]

    def review(self, text, **options):
        result = self.client.post(REVIEW, json=dict(content=text, **options))
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        return data, dict(
            content=text, name=data["name"], confirm=True, reviewDigest=data["reviewDigest"]
        )

    def test_detached_round_trip_rekeys_only_id_fields_and_retains_warnings(self):
        original = authored()
        summary = WorkspaceImportSummary(
            catalog_fingerprint="c" * 64,
            catalog_captured_at=datetime.now(timezone.utc),
            complete=False,
            imported_objects={},
            issues=[
                dict(category="trigger", objectName="items.log", reason="Unsupported enabled mode")
            ],
        )
        source = self.workspaces.create(
            "author",
            WorkspaceCreateRecord(
                name="My schema", connection_id="pg_" + "f" * 32, database="db", namespace="public"
            ),
            bootstrap=WorkspaceDesignBootstrap(original, initial_layout(original), summary),
        )
        text = self.export(source.id, 1)
        self.assertNotIn(source.id, text)
        self.assertNotIn(summary.catalog_fingerprint, text)
        preview, body = self.review(text, name="  Local copy  ")
        self.assertEqual(preview["name"], "Local copy")
        self.assertEqual(preview["counts"]["columns"], 2)
        self.assertEqual(preview["dialect"], {"engine": "postgresql", "version": 1})
        self.assertEqual(preview["fingerprint"], design_fingerprint(original))
        self.assertIn("Unsupported enabled mode", preview["warnings"][-1])
        response = self.client.post(CONFIRM, json=body)
        self.assertEqual(response.status_code, 201, response.text)
        saved = response.json()
        for field in ("connectionId", "database", "namespace", "importSummary"):
            self.assertIsNone(saved[field])
        self.assertNotEqual(saved["id"], source.id)
        self.assertEqual(saved["portableWarnings"], preview["warnings"])
        self.assertEqual(json.loads(self.export(saved["id"], 1))["warnings"], preview["warnings"])
        self.assertEqual(self.designs.get("author", source.id).content, original)
        self.assertEqual(self.workspaces.get("author", source.id), source)
        revision, content = self.designs.initial_content("author", saved["id"])
        self.assertEqual(revision, 1)
        (table,) = content.tables
        first, second = table.columns
        (link,) = content.relationships
        self.assertEqual(second.name, COLUMN)
        self.assertEqual(first.default_expression, f"'{COLUMN}'")
        self.assertEqual(first.not_null_constraint_name, "named")
        self.assertEqual(content.views[0].definition, original.views[0].definition)
        self.assertFalse(content.views[0].populate_on_create)
        self.assertEqual([link.source_table_id, link.target_table_id], [table.id] * 2)
        (index,) = table.indexes
        for refs in (
            link.source_column_ids,
            link.target_column_ids,
            table.keys[0].column_ids,
            table.checks[0].column_ids,
            second.generated_source_column_ids,
            index.expression_source_column_ids,
            index.predicate_column_ids,
        ):
            self.assertEqual(refs, [first.id])
        self.assertEqual(index.include_column_ids, [second.id])
        ids = {
            obj.id
            for obj in (
                table,
                first,
                second,
                table.keys[0],
                table.checks[0],
                index,
                link,
                content.types[0],
                content.views[0],
                content.functions[0],
                content.triggers[0],
            )
        }
        self.assertEqual(len(ids), 11)
        self.assertTrue(all(key not in text for key in ids))
        layout = self.designs.get_layout("author", saved["id"])
        self.assertEqual(
            {p.object_id for p in layout.content.objects}, {table.id, content.views[0].id}
        )

    def test_empty_cancel_changed_file_denied_wrong_owner_and_replay(self):
        text = self.export(self.source.id)
        review, body = self.review(text)
        self.assertEqual(review["name"], "Books")
        self.assertFalse(any(review["counts"].values()))
        for change in (dict(confirm=False), dict(confirm=1), dict(workspaceId=self.source.id)):
            self.assertEqual(self.client.post(CONFIRM, json=body | change).status_code, 422)
        for change in (dict(name="Other"), dict(content=text + " ")):
            self.assertEqual(self.client.post(CONFIRM, json=body | change).status_code, 409)
        self.auth.authorize_session.return_value = SessionIdentity(
            {"id": "other"}, ["schemii:access"]
        )
        self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 409)
        self.assertFalse(self.workspaces.list("other"))
        self.auth.authorize_session.return_value = SessionIdentity({"id": "author"}, [])
        self.assertEqual(self.client.post(REVIEW, json={"content": text}).status_code, 403)
        self.auth.authorize_session.side_effect = [self.actor, None]
        self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 403)
        self.auth.authorize_session.side_effect = None
        self.auth.authorize_session.return_value = self.actor
        self.assertEqual(self.workspaces.list("author"), [self.source])
        self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 201)
        self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 409)
        self.assertEqual(len(self.workspaces.list("author")), 2)

    def test_version_integrity_ambiguity_and_preparse_limits(self):
        text = self.export(self.source.id)
        data = json.loads(text)
        v1 = self.export(self.source.id, format="schemii_json")
        legacy = self.client.post(REVIEW, json={"content": v1})
        self.assertEqual(legacy.status_code, 422)
        self.assertIn("Version 1", legacy.json()["error"]["message"])
        for bad in (
            "",
            "{",
            "[]",
            text.replace("Books", "Other"),
            '{"name":"x",' + text[1:],
            encode(data | {"formatVersion": 3}),
            encode(data | {"formatVersion": True}),
            encode(data | {"dialect": {"engine": "sqlite", "version": 1}}),
            encode(data | {"fingerprint": "0" * 64}),
            encode(data | {"workspaceId": self.source.id}),
            encode(data | {"warnings": ["warning"] * 129}),
            encode(data | {"content": {}}),
            encode(data | {"content": {"grants": []}}),
        ):
            with self.subTest(bad=bad[:80]):
                self.assertEqual(self.client.post(REVIEW, json={"content": bad}).status_code, 422)
        with patch.object(SchemiiDesignContent, "model_validate", side_effect=AssertionError):
            for huge in ("é" * (MAX_FILE_BYTES // 2 + 1), "[" * 12, "[{}" + ",{}" * 5004 + "]"):
                self.assertEqual(self.client.post(REVIEW, json={"content": huge}).status_code, 413)
            result = self.client.post(
                REVIEW,
                content=iter([b" " * MAX_FILE_BYTES] * 3),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(result.status_code, 413)
        self.assertEqual(self.workspaces.list("author"), [self.source])

    def test_used_review_stays_spent_when_copy_is_deleted(self):
        text = self.export(self.source.id)
        _, body = self.review(text)
        saved = self.client.post(CONFIRM, json=body).json()
        self.workspaces.delete("author", saved["id"], saved["revision"])
        replay = self.client.post(CONFIRM, json=body)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(replay.json()["error"]["code"], "design_already_imported")
        self.assertEqual(self.workspaces.list("author"), [self.source])
        _, another = self.review(text)
        response = self.client.post(CONFIRM, json=another)
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()["id"], saved["id"])

    def test_historical_key_name_collision_blocks_only_portable_export(self):
        # Old stores allowed the same backing-index name on different tables.
        content = authored()
        other = content.tables[0].model_copy(deep=True)
        other.name, other.id = "another", "table_" + "9" * 32
        other.columns = other.columns[:1]
        other.columns[0].id = "column_" + "9" * 32
        other.keys[0].id = "key_" + "9" * 32
        other.keys[0].column_ids = [other.columns[0].id]
        other.checks, other.indexes = [], []
        content.tables.append(other)
        workspace = self.source.id
        design = self.designs.get("author", workspace).model_copy(
            update={"content": content, "fingerprint": design_fingerprint(content)}
        )
        with patch.object(self.designs, "get", return_value=design):
            old = json.loads(self.export(workspace, format="schemii_json"))
            self.assertEqual(len(old["content"]["tables"]), 2)
            denied = self.client.post(
                f"{ROOT}/{workspace}/design/exports",
                json={"expectedDesignRevision": 0, "format": "schemii_portable"},
            )
        self.assertEqual(denied.status_code, 422)
        self.assertIn("pk", denied.json()["error"]["message"])

    def test_partial_initialization_rolls_back_all_children(self):
        _, body = self.review(self.export(self.source.id))
        initialize = self.designs.initialize

        def fail(*args):
            initialize(*args)
            raise WorkspaceStorageUnavailableError("failed")

        with (
            patch.object(self.designs, "initialize", side_effect=fail),
            self.assertLogs("schemii.http"),
        ):
            self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 503)
        self.assertEqual(self.workspaces.list("author"), [self.source])
        for records in (
            self.designs._designs,
            self.designs._layouts,
            self.designs._history,
            self.designs._history_state,
            self.designs._position_memory,
        ):
            self.assertFalse(records)
        self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 201)

    def test_valid_checksums_do_not_permit_collisions_dangling_links_or_lossy_normalization(self):
        envelope = json.loads(self.export(self.source.id))
        for change in ("duplicate", "dangling", "coerced", "derived", "alias"):
            with self.subTest(change=change):
                content = authored()
                if change == "duplicate":
                    content.views[0].id = TABLE
                if change == "dangling":
                    content.relationships[0].target_table_id = "table_" + "9" * 32
                fields = authored_content_document(content, by_alias=True)
                if change == "coerced":
                    fields["tables"][0]["columns"][0]["nullable"] = 0
                if change == "derived":
                    fields["functions"][0]["name"] = "would_be_overwritten"
                if change == "alias":
                    fields["views"][0]["populated"] = True
                text = encode(
                    envelope | dict(content=fields, fingerprint=design_fingerprint(content))
                )
                self.assertEqual(self.client.post(REVIEW, json=dict(content=text)).status_code, 422)
        self.assertEqual(self.workspaces.list("author"), [self.source])

    def test_metadata_writer_rolls_back_layout_failure_without_target_or_provenance(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [
            {"id": "author"},
            {"workspace_count": 0},
            {"session": "current"},
            {"id": self.source.id},
        ]

        def insert(sql, params):
            if "workspace_design_layouts" in sql:
                raise RuntimeError("layout failed")

        cursor.execute.side_effect = insert
        text = self.export(self.source.id)
        self.app.state.services.workspaces = PostgresWorkspaceRepository(lambda: connection)
        _, body = self.review(text)
        with self.assertLogs("schemii.http"):
            self.assertEqual(self.client.post(CONFIRM, json=body).status_code, 503)
        self.auth.lock_capability.assert_called_once_with(cursor, "author", "schemii:access")
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()
        statements = " ".join(call.args[0] for call in cursor.execute.call_args_list)
        self.assertIn("INSERT INTO schemii.workspace_designs", statements)
        self.assertIn("INSERT INTO schemii.workspace_design_layouts", statements)
        self.assertNotIn("workspace_targets", statements)
        self.assertNotIn("workspace_design_imports", statements)
