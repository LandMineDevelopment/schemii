"""Exercise real inspection snapshots in memory, without starting an app server."""

from contextlib import ExitStack
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


class SystemMapTest(unittest.TestCase):
    client: TestClient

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
                    create_app(developer_inspection=True), base_url="https://localhost"
                )
            )

    def test_registered_operations_reach_both_inspection_documents(self):
        response = self.client.get("/_developer/map")
        self.assertEqual(response.status_code, 200)
        documents = response.json()["documents"]
        operations = {
            f"{method}:{path}"
            for path, item in documents["openapi"]["paths"].items()
            for method in item
            if method
            in {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
        }
        self.assertIn(
            "get:/api/v1/schemer/dashboards/{dashboard_id}/context", operations
        )
        for name in ("system", "routes"):
            document = documents[name]
            self.assertEqual({entry["id"] for entry in document["routes"]}, operations)
            self.assertFalse(document["analysis"]["truncated"]["routes"])
            self.assertLessEqual(len(operations), document["analysis"]["routeLimit"])

    def test_map_defers_journeys_and_source_and_pins_reads_to_one_revision(self):
        response = self.client.get(
            "/_developer/map", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(response.status_code, 200)
        index = response.json()
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        unchanged = self.client.get(
            "/_developer/map", headers={"If-None-Match": response.headers["ETag"]}
        )
        self.assertEqual(unchanged.status_code, 304)
        self.assertFalse(unchanged.content)
        docs = index["documents"]
        self.assertFalse(any("journey" in route for route in docs["system"]["routes"]))
        for name in ("system", "routes", "database"):
            self.assertFalse(any("source" in obj for obj in docs[name]["objects"]))

        full = self.client.get("/_developer/inspection")
        self.assertLess(len(response.content), len(full.content) / 3)
        snapshot = full.json()
        revision = index["snapshotId"]
        self.assertEqual(revision, snapshot["snapshotId"])
        system = snapshot["documents"]["system"]
        route = next(
            r for r in system["routes"] if r["id"] == "get:/api/v1/auth/status"
        )
        endpoint = next(
            o for o in system["objects"] if o["id"] == route["endpointObjectId"]
        )
        for kind, item, expected in (
            ("journey", route["id"], route["journey"]),
            ("source", endpoint["id"], endpoint["source"]),
        ):
            url = f"/_developer/map/{kind}"
            params = {"item": item, "revision": revision}
            detail = self.client.get(
                url, params=params, headers={"Accept-Encoding": "identity"}
            )
            self.assertEqual(detail.json(), expected)
            self.assertEqual(detail.headers["Cache-Control"], "no-store")
            stale = self.client.get(url, params={**params, "revision": "old"})
            self.assertEqual(stale.status_code, 409)
            self.assertFalse(stale.content)
            missing = self.client.get(url, params={**params, "item": "missing"})
            self.assertEqual(missing.status_code, 404)
        self.assertFalse(
            any(path.startswith("/_developer/") for path in docs["openapi"]["paths"])
        )


if __name__ == "__main__":
    unittest.main()
