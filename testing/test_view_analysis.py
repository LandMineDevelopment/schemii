"""Offline regression for schema-qualified imported views (D22)."""

import unittest
from unittest.mock import Mock

from schemii.common.backends.design import (
    DesignColumn,
    DesignTable,
    DesignView,
    SchemiiDesignContent,
)
from schemii.schemii.designs.models import DesignViewAnalysisRequest
from schemii.schemii.designs.routes import analyze_workspace_view


class WorkspaceViewAnalysisTest(unittest.TestCase):
    def test_local_and_external_sources_keep_their_namespace(self):
        services = Mock()
        services.workspaces.get.return_value.namespace = "shop"
        services.designs.get.return_value.content = SchemiiDesignContent(
            tables=[
                DesignTable(
                    id="tbl_" + "1" * 32,
                    name="books",
                    columns=[
                        DesignColumn(
                            id="col_" + "2" * 32, name="id", data_type="integer"
                        )
                    ],
                )
            ],
            views=[
                DesignView(
                    id="view_" + "3" * 32,
                    name="summary",
                    kind="view",
                    definition="SELECT id FROM shop.catalog",
                )
            ],
        )
        request = Mock()
        request.app.state.services = services

        def analyze(source):
            body = DesignViewAnalysisRequest(
                name="catalog", definition=f"SELECT b.id FROM {source} b"
            )
            return analyze_workspace_view(
                "workspace", body, request, Mock(user_id="owner")
            )

        for source in ("books", '"shop"."books"'):
            with self.subTest(source=source):
                result = analyze(source)
                self.assertTrue(result.sources[0].resolved)
                self.assertEqual(result.sources[0].column_count, 1)
                self.assertEqual(result.sources[0].columns[0].data_type, "integer")
                self.assertEqual([view.name for view in result.consumers], ["summary"])
        external = analyze("archive.books")
        self.assertFalse(external.sources[0].resolved)
        self.assertIn("unresolved_relation", external.warnings)
        self.assertNotIn("recursive_reference", analyze("archive.catalog").warnings)
        services.workspaces.get.return_value.namespace = None
        self.assertTrue(analyze("desired.books").sources[0].resolved)
        self.assertFalse(analyze("shop.books").sources[0].resolved)


if __name__ == "__main__":
    unittest.main()
