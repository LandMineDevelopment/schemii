"""Offline paired documents from the SQLite snapshot and working read paths."""

from contextlib import nullcontext
from dataclasses import replace
import sqlite3
from unittest import TestCase
from unittest.mock import Mock

from schemii.common.backends import TargetIdentity, TargetResource
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.results import BrowseRequest

from ..adapter import SQLiteAdapter, SQLiteSession, _catalog
from ..codec import normalize
from ..storage import SQLiteTarget
from .frames import ProtocolError, decode_frame, encode_frame, pack_value
from .pages import decode_page, decode_row, encode_page, encode_row


class PageTests(TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.execute(
            'CREATE TABLE t (id INTEGER PRIMARY KEY, "é" TEXT NOT NULL, '
            "n INTEGER, amount REAL, data BLOB)"
        )
        db.executemany(
            "INSERT INTO t VALUES (?,?,?,?,?)",
            [
                (-(2**63), "é" * 1025, None, 1.25, bytes(range(33))),
                (0, "a\x00b", 2**63 - 1, 0.5, b""),
                (1, "x" * 65537, 3, None, None),
            ],
        )
        db.executescript(
            "CREATE TABLE unkeyed (x TEXT); INSERT INTO unkeyed VALUES ('a');"
            "PRAGMA query_only=ON; PRAGMA trusted_schema=OFF; PRAGMA busy_timeout=0; BEGIN"
        )
        # Substitute only the storage transaction. Use the real catalog, policy,
        # query result conversion, clipping, field inference and digest.
        budget = ReadBudget.start()
        identity = TargetIdentity(
            TargetResource("sqlite", ("test",)), None, "p", 1, "r"
        )
        self.adapter = Mock(spec=SQLiteAdapter)
        self.adapter.identity = identity
        self.adapter._target = SQLiteTarget(identity, "read_write")
        self.adapter._transaction.return_value = nullcontext((db, budget))
        self.session = SQLiteSession(self.adapter, budget)
        self.schema = normalize(_catalog(identity, db, budget))

    def test_working_preview_preserves_clipping_reasons_and_empty_pages(self):
        page = self.session.browse(BrowseRequest("t", limit=1))
        self.assertTrue(page.has_more)
        self.assertEqual(page.table.key, "id")
        self.assertEqual(page.truncated, ((None, 2050, None, None, 33),))
        large = self.session.browse(BrowseRequest("t", offset=2))
        self.assertEqual(large.truncated[0][1], 65537)
        self.assertTrue(large.row_reasons[0])
        unkeyed = self.session.browse(BrowseRequest("unkeyed"))
        self.assertTrue(unkeyed.table.reason)
        leaked = encode_page(unkeyed)
        leaked["table"]["reason"] = "unexpected native diagnostic"
        leaked["rowReasons"] = [leaked["table"]["reason"]] * len(unkeyed.result.rows)
        with self.assertRaises(ProtocolError):
            decode_page(leaked)
        empty = self.session.browse(BrowseRequest("t", offset=3))
        for original in (page, large, unkeyed, empty):
            doc = decode_frame(encode_frame(encode_page(original)))
            self.assertEqual(decode_page(doc), original)

    def test_snapshot_has_full_values_without_edit_metadata(self):
        self.adapter._target = SQLiteTarget(self.adapter.identity, "read_only")
        page = self.session.browse(BrowseRequest("t", limit=1, schema=self.schema))
        self.assertEqual(page.truncated, ())
        self.assertEqual(page.row_reasons, ())
        self.assertEqual(page.result.rows[0][-1], bytes(range(33)))
        doc = decode_frame(encode_frame(encode_page(page)))
        self.assertEqual(decode_page(doc), page)
        self.assertEqual(doc["result"]["rows"][0][0], ["integer", str(-(2**63))])
        self.assertNotIn("command", doc["result"])
        default_count = replace(page, result=replace(page.result, row_count=None))
        self.assertEqual(decode_page(encode_page(default_count)), default_count)

    def test_editable_values_metadata_and_digest_survive_framing(self):
        for key in (str(-(2**63)), "0"):
            row = self.session.row("t", key)
            self.assertEqual(
                [f.kind for f in row.fields], [None, "text", "integer", None, None]
            )
            self.assertEqual(row.schema_fingerprint, self.schema.fingerprint)
            doc = decode_frame(encode_frame(encode_row(row)))
            restored = decode_row(doc)
            self.assertEqual(restored, row)
            for value, original in zip(
                restored.result.rows[0], row.result.rows[0], strict=True
            ):
                self.assertIs(type(value), type(original))

    def test_page_rejects_unknown_fields_unpaired_metadata_and_invalid_lengths(self):
        page = self.session.browse(BrowseRequest("t", limit=1))
        doc = encode_page(page)
        table = doc["table"]
        for bad in (
            dict(doc, sql="SELECT 1"),
            dict(doc, table=dict(table, name="sqlite_schema")),
            dict(doc, table=dict(table, name="")),
            dict(doc, table=dict(table, stableKey=1)),
            dict(doc, table=dict(table, key="missing")),
            dict(doc, table=dict(table, key="é")),
            dict(doc, table=dict(table, reason=[])),
            dict(doc, table=dict(table, writable=True)),
            dict(doc, rowReasons=[]),
            dict(doc, rowReasons=[False]),
            dict(doc, truncated=[]),
            dict(doc, truncated=[[None]]),
            dict(doc, truncated=[(None,) * 5]),
        ):
            with self.assertRaises(ProtocolError):
                decode_page(bad)
        del doc["table"]["reason"]
        with self.assertRaises(ProtocolError):
            decode_page(doc)
        for index, length in (
            (0, 9),
            (1, 2048),
            (1, -1),
            (4, True),
            (4, 32),
            (4, 2**30),
        ):
            bad = encode_page(page)
            bad["truncated"][0][index] = length
            with self.assertRaises(ProtocolError):
                decode_page(bad)
        with self.assertRaises(ProtocolError):
            encode_page(replace(page, has_more=False))
        large = self.session.browse(BrowseRequest("t", offset=2))
        with self.assertRaises(ProtocolError):
            encode_page(replace(large, row_reasons=(None,)))

    def test_query_shape_and_aggregate_limits(self):
        self.adapter._target = SQLiteTarget(self.adapter.identity, "read_only")
        page = self.session.browse(BrowseRequest("t", limit=1, schema=self.schema))
        doc = encode_page(page)
        result = doc["result"]
        for bad in (
            dict(result, command="UPDATE"),
            dict(result, rowCount=True),
            dict(result, rowCount=0),
            dict(result, truncated=1),
            dict(result, columns=[None] * 5),
            dict(result, columns=["id", "ID", "n", "amount", "data"]),
            dict(
                result,
                columns=[str(i) for i in range(65)],
                rows=[],
                rowCount=0,
                truncated=False,
            ),
            dict(result, rows=[[]]),
            dict(result, rows=[(1,) * 5]),
            dict(result, rows=[[pack_value(True)] * 5]),
            dict(result, rows=[[["integer", "01"]] * 5]),
            dict(result, rows=[[pack_value(None)] * 5] * 1001, rowCount=1001),
        ):
            with self.assertRaises(ProtocolError):
                decode_page(dict(doc, result=bad))
        # Count labels and the decoded bytes of cells together.
        rows = [[pack_value(b"a" * 65536)]] * 15 + [[pack_value(b"a" * 65535)]]
        payload = dict(result, rows=rows, columns=["x"], rowCount=16)
        valid = decode_page(dict(doc, result=payload))
        self.assertEqual(encode_page(valid)["result"], payload)
        with self.assertRaises(ProtocolError):
            decode_page(dict(doc, result=dict(payload, columns=["é"])))

    def test_editable_row_requires_one_complete_matching_record(self):
        row = self.session.row("t", "0")
        doc = encode_row(row)
        result = doc["result"]
        for bad in (
            dict(doc, sql="SELECT 1"),
            dict(doc, schemaFingerprint="A" * 64),
            dict(doc, rowDigest="0" * 64),
            dict(doc, fields=doc["fields"][:-1]),
            dict(doc, result=dict(result, truncated=True)),
            dict(doc, result=dict(result, rows=[], rowCount=0)),
            dict(doc, result=dict(result, rows=result["rows"] * 2, rowCount=2)),
        ):
            with self.assertRaises(ProtocolError):
                decode_row(bad)
        for index, change in (
            (0, dict(kind="integer")),
            (0, dict(nullable=True)),
            (1, dict(name="n")),
            (1, dict(kind="integer")),
            (1, dict(kind=None)),
            (1, dict(kind="sql")),
            (1, dict(nullable=1)),
            (1, dict(sql="")),
        ):
            bad = encode_row(row)
            bad["fields"][index].update(change)
            with self.assertRaises(ProtocolError):
                decode_row(bad)
        del doc["fields"][0]["nullable"]
        with self.assertRaises(ProtocolError):
            decode_row(doc)
        oversized = encode_row(row)
        oversized["result"]["rows"][0][1] = pack_value("x" * 65536)
        with self.assertRaises(ProtocolError):
            decode_row(oversized)
        for change in (
            dict(command="EXPLAIN"),
            dict(statement_index=False),
            dict(replayable=True),
        ):
            with self.assertRaises(ProtocolError):
                encode_row(replace(row, result=replace(row.result, **change)))
