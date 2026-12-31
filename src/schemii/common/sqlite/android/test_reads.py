"""Offline checks through both v1 endpoints. No APK, file lease or live permit."""

from dataclasses import replace
from contextlib import closing
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from schemii.common.backends.adapter import ConnectionTest, Namespace
from schemii.common.backends.design import DefinitionDesign
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.results import (
    EditableField,
    EditableRow,
    RowPage,
    Statement,
    TableAccess,
)

from ..codec import normalize, readable
from ..ddl.document import sqlite_document_from_catalog
from ..ddl.export import export_sqlite_json
from ..reader import ReadResult
from ..working_rows import _digest
from .frames import ProtocolError, decode_frame, pack_value
from .pages import encode_page, encode_row
from .protocol import Transcript
from .reads import (
    check_read_document,
    decode_design,
    decode_read,
    design_args,
    encode_read,
    query_args,
    user_statement,
)
from .test_catalogs import SNAPSHOT, WORKING, inspect
from .test_protocol import BOOT, LEASE, PERMIT, PIN, READ, STORE


class ReadWireTests(TestCase):
    def setUp(self):
        def endpoint(owner):
            return Transcript(
                BOOT, owner=owner, documents=check_read_document, clock=lambda: 1000
            )

        self.client, self.owner = endpoint(False), endpoint(True)
        self.done(self.send("HELLO", BOOT.hello()), BOOT.hello())

    def send(self, op, args, handle=None):
        frame = self.client.issue(
            op, args, 3000, handle=handle, authorize=lambda _: PERMIT
        )
        req = self.owner.request(decode_frame(frame))
        assert not isinstance(req, bytes)
        return req

    def done(self, req, body):
        response = decode_frame(self.owner.answer(req, result=body))
        self.assertEqual(self.client.reply(response), req)
        self.assertEqual(response["status"], "ok")
        return response["result"]

    def call(self, args, value, identity=WORKING, *, receiving=None):
        store = dict(store=STORE, pin=PIN)
        if self.client.phase == "ready":
            self.done(
                self.send("ACQUIRE", store),
                dict(
                    **store, handle=LEASE, backup=None, operations=["OPEN_READ", "CALL"]
                ),
            )
        opening = dict(
            resource=identity.resource.parts[0],
            evidence="c" * 64,
            purpose=args["method"],
        )
        self.done(self.send("OPEN_READ", opening, LEASE), dict(handle=READ))
        request = self.send("CALL", args, READ)
        # A crafted response can be structurally sound but for the wrong
        # request. In those cases exercise the receiving side independently.
        response = (
            value
            if type(value) is dict
            else encode_read(request, value, identity=identity)
        )
        body = self.done(request, response)
        self.done(self.send("CLOSE", {}, READ), {})
        return decode_read(request, body, identity=receiving or identity)

    def test_probe_grant_and_namespace_do_not_transport_profile_details(self):
        probe = ConnectionTest(WORKING.resource.parts[0], "3.49.0")
        self.assertEqual(self.call(dict(method="test_connection"), probe), probe)
        self.assertIsNone(self.call(dict(method="validate_grant"), None))
        self.assertEqual(
            self.call(dict(method="namespaces"), (Namespace("main"),)),
            (Namespace("main"),),
        )

    def test_readable_and_full_inspection_remain_separate_and_revision_bound(self):
        catalog = inspect()
        for method, result in (
            ("catalog", normalize(catalog)),
            ("readable", readable(catalog)),
        ):
            self.assertEqual(self.call(dict(method=method), result), result)
            with self.assertRaises(ProtocolError):
                self.call(
                    dict(method=method), result, receiving=replace(WORKING, revision=13)
                )
        with self.assertRaises(ProtocolError):
            self.call(dict(method="readable"), normalize(catalog))

    def test_file_free_design_recomputes_eligibility_and_has_no_target(self):
        source = sqlite_document_from_catalog(inspect())
        original = DefinitionDesign(export_sqlite_json(source), source.eligibility)
        self.assertTrue(original.eligibility)
        with patch("sqlite3.connect", side_effect=AssertionError):
            args = design_args(replace(original, eligibility=()))
            self.assertNotIn("identity", args["design"])
            self.assertNotIn("eligibility", args["design"])
            req = self.send("VALIDATE_DESIGN", args)
            self.assertEqual(decode_design(req.args["design"]), original)
            self.done(req, {})
            self.assertEqual(self.client.handles, {})
        for change in (
            dict(version=True),
            dict(fingerprint="0" * 64),
            dict(eligibility=[]),
        ):
            with self.assertRaises(ProtocolError):
                self.send(
                    "VALIDATE_DESIGN", dict(args, design={**args["design"], **change})
                )
        with self.assertRaises(ProtocolError):
            design_args(replace(original, content=original.content + "\n"))

    def test_browse_binds_table_mode_and_page_size(self):
        args = dict(method="browse", table="t", offset=0, limit=2)
        query = ReadResult(("id",), ((1,), (2,))).as_query_result()
        page = RowPage(TableAccess("t", True), query, False)
        self.assertEqual(self.call(args, page, SNAPSHOT), page)
        packet = dict(document=encode_page(page))
        for change in (dict(table="u"), dict(limit=1), dict(offset=1)):
            with self.assertRaises(ProtocolError):
                self.call({**args, **change}, packet, SNAPSHOT)
        with self.assertRaises(ProtocolError):
            self.call(args, packet, WORKING)
        with self.assertRaises(ProtocolError):
            short = replace(query, rows=((1,),), row_count=1, truncated=True)
            self.call(
                args,
                dict(document=encode_page(RowPage(page.table, short, True))),
                SNAPSHOT,
            )
        self.assertFalse(self.owner.pending)

    def test_snapshot_at_hard_cap_cannot_claim_a_complete_result(self):
        args = dict(method="browse", table="t", offset=0, limit=1000)
        result = ReadResult(("id",), tuple((n,) for n in range(1000))).as_query_result(
            page_size=1000
        )
        page = RowPage(TableAccess("t", True), result, result.truncated)
        self.assertTrue(self.call(args, page, SNAPSHOT).has_more)
        packet = encode_page(page)
        packet["result"]["truncated"] = False
        with self.assertRaises(ProtocolError):
            self.call(args, dict(document=packet), SNAPSHOT)

    def test_editable_row_rejects_a_different_valid_key(self):
        args = dict(method="row", table="t", key=pack_value(2**63 - 1))
        cells = (11, 2**63 - 1)
        row = EditableRow(
            ReadResult(("value", "id"), (cells,)).as_query_result(),
            (EditableField("value", "integer", True), EditableField("id", None, False)),
            "a" * 64,
            _digest(cells),
        )
        self.assertEqual(self.call(args, row), row)
        with self.assertRaises(ProtocolError):
            self.call(dict(args, key=pack_value(11)), dict(document=encode_row(row)))
        with self.assertRaises(ProtocolError):
            self.call(dict(args, key=pack_value(11)), row)

    def test_query_and_explain_preserve_duplicate_labels_and_exact_sqlite_cells(self):
        cells = (2**63 - 1, -(2**63), -0.0, b"\x00\xff", None, "a\x00b")
        raw = ReadResult(("", "x", "x", "z", "n", "s"), (cells,))
        statement = Statement("SELECT ?, ?, ?, ?, ?, ?", cells)
        for explain in (True, False):
            args = query_args(statement, explain=explain)
            self.assertEqual(user_statement(args), statement)
            received = self.call(args, raw.as_query_result(explain=explain))
            self.assertEqual(received, raw.as_query_result(explain=explain))
            self.assertEqual(received.rows[0][2].hex(), "-0x0.0p+0")

    def test_nonfinite_native_result_can_be_refused_without_retiring_session(self):
        args = query_args(Statement("SELECT 1e999"))
        with closing(sqlite3.connect(":memory:")) as db:
            raw = ReadResult(("1e999",), tuple(db.execute(args["sql"])))
        with self.assertRaises(SnapshotReadError) as denied:
            self.call(args, raw.as_query_result())
        self.assertEqual(denied.exception.code, "snapshot_invalid")
        (request,) = self.owner.pending.values()
        failure = self.owner.answer(request, error="INVALID")
        self.client.reply(decode_frame(failure))
        self.done(self.send("CLOSE", {}, READ), {})
        self.assertEqual(self.client.phase, "serving")

    def test_cannot_claim_compiler_provenance_or_skip_native_entry_rules(self):
        compiled = Statement._compiled(
            "SELECT 1",
            (),
            engine="sqlite",
            dialect_version=1,
            catalog_fingerprint="f" * 64,
        )
        with self.assertRaises(ProtocolError):
            query_args(compiled)
        args = query_args(Statement("SELECT 1"))
        for change in (
            dict(generated=True),
            dict(method="retained"),
            dict(parameters=[1]),
        ):
            with self.assertRaises(ProtocolError):
                user_statement({**args, **change})
        with self.assertRaises(SnapshotReadError):
            user_statement(dict(args, sql="SELECT 1; SELECT 2"))
        for kind in ("row_save", "report_request", "export_request", "new_result"):
            with self.assertRaises(ProtocolError):
                check_read_document(kind, {})
