"""Verify the protected OpenAPI document with in-memory metadata."""

from contextlib import ExitStack
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

SCHEMER = "/api/v1/schemer"
DASHBOARD = SCHEMER + "/dashboards/{dashboard_id}"
TILE = DASHBOARD + "/tiles/{tile_id}"
CONSOLE = "/api/v1/schemii/workspaces/{workspace_id}/console"
COPY = CONSOLE + "/sessions/{session_id}/copy"
FILE = {"schema": {"type": "string", "format": "binary"}}


class ApiReferenceTest(unittest.TestCase):
    client: TestClient
    document: dict
    paths: dict

    @classmethod
    def setUpClass(cls):
        env = {
            "SCHEMII_DEPLOYMENT_MODE": "local-development",
            "SCHEMII_TARGET_EGRESS_MODE": "internal-only",
            "SCHEMII_ALLOWED_TARGET_HOSTS": "localhost",
            "SCHEMII_STORAGE_MODE": "memory",
        }
        with patch.dict(os.environ, env, clear=True):
            from schemii.main import create_app

            stack = ExitStack()
            cls.addClassCleanup(stack.close)
            cls.client = stack.enter_context(
                TestClient(
                    create_app(developer_inspection=False), base_url="https://localhost"
                )
            )
        response = cls.client.get("/openapi.json")
        response.raise_for_status()
        cls.document = response.json()
        cls.paths = cls.document["paths"]

    def test_stream_and_csv_success_replace_json_only_for_downloads(self):
        for path in (
            SCHEMER + "/query/stream",
            DASHBOARD + "/executions",
            DASHBOARD + "/executions/stream",
            TILE + "/executions",
            TILE + "/executions/stream",
        ):
            with self.subTest(path=path):
                responses = self.paths[path]["post"]["responses"]
                self.assertEqual(
                    responses["200"]["content"],
                    {"application/x-ndjson": {"schema": {"type": "string"}}},
                )
                self.assertIn("application/json", responses["422"]["content"])
        for method, path in (
            ("post", SCHEMER + "/query/export"),
            ("post", TILE + "/export"),
            (
                "get",
                "/api/v1/common/query-executions/{execution_id}/results/{result_id}/export.csv",
            ),
            (
                "get",
                CONSOLE + "/executions/{execution_id}/results/{result_id}/export.csv",
            ),
            (
                "get",
                "/api/v1/schemii/snapshot-workspaces/{workspace_id}/reads/{read_id}/export.csv",
            ),
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    self.paths[path][method]["responses"]["200"]["content"],
                    {"text/csv": FILE},
                )

    def test_copy_receipts_remain_json_and_files_are_binary(self):
        binary = {"application/octet-stream": FILE}
        direct = self.paths[COPY + "/download"]["post"]
        download = self.paths[COPY + "/downloads/{ticket_id}"]["get"]
        upload = self.paths[COPY + "/uploads/{ticket_id}"]["put"]
        self.assertIn("application/json", direct["requestBody"]["content"])
        for operation in (direct, download):
            self.assertEqual(operation["responses"]["200"]["content"], binary)
        self.assertEqual(upload["requestBody"], {"required": True, "content": binary})
        self.assertIn("application/json", upload["responses"]["200"]["content"])
        for action in ("/downloads", "/uploads"):
            ticket = self.paths[COPY + action]["post"]["responses"]["201"]
            self.assertIn("application/json", ticket["content"])

    def test_tile_export_documents_both_accepted_request_formats(self):
        from schemii.common.api.errors import ApiProblem

        body = self.paths[TILE + "/export"]["post"]["requestBody"]
        self.assertTrue(body["required"])
        ref = {"$ref": "#/components/schemas/TileRequest"}
        self.assertEqual(body["content"]["application/json"]["schema"], ref)
        self.assertIn(
            "expectedRevision",
            self.document["components"]["schemas"]["TileRequest"]["required"],
        )
        form = body["content"]["application/x-www-form-urlencoded"]["schema"]
        self.assertEqual(form["required"], ["payload"])
        self.assertEqual(form["properties"]["payload"]["contentSchema"], ref)

        # Stop after parsing, before any dashboard access.
        path = TILE.format(dashboard_id="example", tile_id="notes") + "/export"
        with patch(
            "schemii.schemer.routes._dashboard",
            side_effect=ApiProblem(409, "parsed", "Parsed."),
        ) as lookup:
            self.assertEqual(self.client.post(path).status_code, 422)
            lookup.assert_not_called()
            self.assertEqual(
                self.client.post(path, json={"expectedRevision": 1}).status_code, 409
            )
            self.assertEqual(lookup.call_args.args[3].expected_revision, 1)
            self.assertEqual(
                self.client.post(
                    path, data={"payload": '{"expectedRevision":2}'}
                ).status_code,
                409,
            )
            self.assertEqual(lookup.call_args.args[3].expected_revision, 2)

    def test_local_document_links_and_existing_access_policy(self):
        from schemii.common.auth.middleware import permits_api

        for path in ("/docs", "/redoc"):
            self.assertNotIn(path, self.paths)
            self.assertFalse(permits_api(path, "GET", {"schemii:access"}))
            self.assertEqual(self.client.head(path).status_code, 200)
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn('href="/openapi.json"', response.text)
            self.assertIn('src="/assets/common/api-reference.js"', response.text)
        self.assertEqual(
            self.client.get("/assets/common/api-reference.js").status_code, 200
        )
        self.assertEqual(self.client.get("/docs/oauth2-redirect").status_code, 200)


if __name__ == "__main__":
    unittest.main()
