"""Disconnected outputs must never send the author back to the opposite source."""

import unittest
from unittest.mock import Mock

from schemii.common.backends.adapter import AnalyticsDialect
from schemii.common.backends.schema import SchemaColumn
from schemii.schemoo.catalog import ModelCatalog
from schemii.schemoo.prototype import ModelValidationError, PreparedPreview


class ModelStartTest(unittest.TestCase):
    def setUp(self):
        sources = ("authors", "books", "orders")
        column = SchemaColumn(
            name="id", ordinal=1, data_type="integer", family="integer", nullable=False
        )
        catalog = ModelCatalog(
            document={
                "namespace": "shop",
                "fingerprint": "test",
                "tables": [{"name": name} for name in sources],
                "relationships": [
                    dict(
                        id="book",
                        sourceTable="orders",
                        targetTable="books",
                        sourceColumn="id",
                        targetColumn="id",
                    )
                ],
            },
            columns={name: {"id": column} for name in sources},
            dialect=Mock(spec=AnalyticsDialect),
        )
        self.preview = PreparedPreview(catalog, {"relationships": ["book"]})

    def request(self, root, *outputs):
        return {
            "root": root,
            "fields": [{"table": table, "column": "id"} for table in outputs],
        }

    def test_detail_grain_describes_the_rows_actually_joined(self):
        single = self.preview.compile(self.request("books", "books"))
        self.assertEqual(single.metadata["grain"], "Detail rows from books")
        many = self.preview.compile(self.request("books", "books", "orders"))
        self.assertIn("repeat", many.metadata["grain"])
        unique = self.preview.compile(self.request("orders", "books", "orders"))
        self.assertEqual(unique.metadata["grain"], "Joined detail rows")

    def test_starting_object_is_also_an_output(self):
        for root in ("authors", "books"):
            with (
                self.subTest(root=root),
                self.assertRaisesRegex(
                    ModelValidationError, "Connect the sources"
                ) as failure,
            ):
                self.preview.compile(self.request(root, "authors", "books"))
            self.assertNotIn("suggestedRoot", failure.exception.details)

    def test_suggestion_reaches_every_output_and_respects_filters(self):
        request = self.request("authors", "books", "orders")
        with self.assertRaises(ModelValidationError) as failure:
            self.preview.compile(request)
        suggested = failure.exception.details["suggestedRoot"]["id"]
        self.assertEqual(
            self.preview.compile(dict(request, root=suggested)).metadata[
                "usedRelationships"
            ],
            ["book"],
        )
        with self.assertRaises(ModelValidationError) as failure:
            self.preview.compile(
                dict(
                    request,
                    filters=[dict(table="authors", column="id", operator="not_null")],
                )
            )
        self.assertNotIn("suggestedRoot", failure.exception.details)
