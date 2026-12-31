"""Offline request/reply fixtures for the closed Android owner data operations."""

from unittest import TestCase

from .fields import fields, require
from .frames import ProtocolError, pack_value
from .operations import validate_args, validate_result

_FILE = {"resource": "writable_" + "a" * 32, "evidence": "b" * 64}
_SNAPSHOT = "snapshot_" + "a" * 32
_OPERATION = "1234567812344123a123456789abcdef"
_WRITE = {**_FILE, "operationId": _OPERATION}
_REVIEW = {"digest": "e" * 64, "confirmed": False}
_BATCH: dict = {"table": "t", "columns": ["x"], "rows": [[pack_value(b"x")]]}
_QUERY = {"method": "query", "sql": "SELECT ?", "parameters": [pack_value(1)]}
_NEXT = {"statement": 0, "projection": "ui", "offset": 0, "limit": 1}
_SUMMARY = {"columns": ["x"], "rowCount": 1, "truncated": False}
_HANDLE = {"handle": "c" * 64}


def _fixture(kind: str, obj: dict) -> None:
    """A closed stand-in for a build's trusted product codecs."""
    fields(obj, "fixture")
    require(obj["fixture"] == kind)


class Operations(TestCase):
    def pair(self, op: str, args: dict, result: dict) -> None:
        validate_args(op, args, _fixture)
        validate_result(op, args, result, _fixture)
        with self.assertRaises(ProtocolError):
            validate_args(op, dict(args, authorized=True), _fixture)
        with self.assertRaises(ProtocolError):
            validate_result(op, args, dict(result, nativeHandle=1), _fixture)

    def reject(self, op: str, *requests: dict) -> None:
        for args in requests:
            with self.assertRaises(ProtocolError):
                validate_args(op, args, _fixture)

    def test_read_handles_cannot_request_writes_or_native_names(self):
        args = dict(_FILE, purpose="catalog")
        self.pair("OPEN_READ", args, _HANDLE)
        self.pair("OPEN_READ", dict(args, resource=_SNAPSHOT), _HANDLE)
        self.reject(
            "OPEN_READ",
            dict(args, purpose="update_row"),
            dict(args, purpose="plan", resource=_SNAPSHOT),
            dict(args, resource="file:db?mode=rw"),
            dict(args, evidence="B" * 64),
        )
        method: object
        for method in ("begin", "commit", "backup", "update_row", "raw_session", []):
            self.reject("CALL", {"method": method})
        self.reject("DROP", {})

    def test_typed_inspection_and_rows(self):
        self.pair("CALL", {"method": "test_connection"}, {"version": "3.51.2"})
        self.pair("CALL", {"method": "validate_grant"}, {})
        self.pair("CALL", {"method": "namespaces"}, {"namespaces": ["main"]})
        for args in (
            {"method": "catalog"},
            {"method": "readable"},
            {"method": "browse", "table": "t", "offset": 0, "limit": 1000},
            {"method": "row", "table": "t", "key": pack_value(-(2**63))},
        ):
            self.pair(
                "CALL", args, {"document": {"fixture": f"{args['method']}_result"}}
            )
        self.reject(
            "CALL",
            {"method": "row", "table": "t", "key": pack_value(True)},
            {"method": "browse", "table": "t", "offset": -1, "limit": 1},
        )

    def test_unprivileged_queries_and_explain_share_bounds(self):
        values = list(map(pack_value, [None, 2**63 - 1, -0.0, "é", b""]))
        result = {"columns": ["x"] * len(values), "rows": [values], "truncated": False}
        for method in ("query", "explain"):
            self.pair("CALL", dict(_QUERY, method=method), result)
        self.reject(
            "CALL",
            dict(_QUERY, generated=True),
            dict(_QUERY, catalogFingerprint="0" * 64),
            dict(_QUERY, sql="PRAGMA database_list"),
            dict(_QUERY, sql="DELETE FROM t"),
            dict(_QUERY, sql="SELECT " + "é" * 4093),
            dict(_QUERY, parameters=[pack_value(0)] * 65),
            dict(_QUERY, parameters=[pack_value("x" * 65536), pack_value(None)]),
            dict(_QUERY, parameters=[{"sql": "SELECT 1"}]),
        )
        for invalid in (
            dict(result, columns=["x"]),
            dict(result, columns=["x"] * 65, rows=[]),
            dict(result, columns=["x" * 65536] * 17, rows=[]),
        ):
            with self.assertRaises(ProtocolError):
                validate_result("CALL", _QUERY, invalid, _fixture)

    def test_reports_require_semantic_requests_and_matching_summaries(self):
        retained = dict(_QUERY, method="retained")
        report = {"method": "report", "request": {"fixture": "report_request"}}
        export = {"method": "export", "request": {"fixture": "export_request"}}
        counted = dict(_HANDLE, statements=[_SUMMARY])
        stream = dict(_HANDLE, statements=[dict(_SUMMARY, rowCount=None)])
        self.pair("CALL", retained, counted)
        self.pair("CALL", report, dict(_HANDLE, statements=[_SUMMARY] * 20))
        self.pair("CALL", export, stream)
        self.reject(
            "CALL", dict(report, request={"sql": "SELECT 1"}), dict(export, sql="")
        )
        for args, result in (
            (export, counted),
            (retained, stream),
            (report, dict(_HANDLE, statements=[dict(_SUMMARY, rowCount=501)] * 2)),
            (report, dict(_HANDLE, statements=[_SUMMARY] * 21)),
            (report, dict(counted, handle="native")),
        ):
            with self.assertRaises(ProtocolError):
                validate_result("CALL", args, result, _fixture)

    def test_next_enforces_page_budget_width_and_progress(self):
        page = dict(_NEXT, limit=1000)
        row = [pack_value("é" * 32768)]
        self.pair("NEXT", page, {"rows": [row] * 16, "end": False})
        stream = dict(_NEXT, projection="export", offset=1040)
        self.pair("NEXT", stream, {"rows": [], "end": True})
        self.reject(
            "NEXT",
            dict(_NEXT, projection="raw"),
            dict(_NEXT, statement=20),
            dict(_NEXT, offset=True),
            dict(_NEXT, limit=1001),
        )
        rows: list
        for rows in (
            [],
            [row] * 17,
            [[1]],
            [row, row * 2],
            [[pack_value(1)] * 65],
            [[]],
        ):
            with self.assertRaises(ProtocolError):
                validate_result("NEXT", page, {"rows": rows, "end": False}, _fixture)
        with self.assertRaises(ProtocolError):
            validate_result("NEXT", _NEXT, {"rows": [row, row], "end": True}, _fixture)
        with self.assertRaises(ProtocolError):
            validate_result(
                "NEXT", dict(_NEXT, offset=999), {"rows": [row], "end": False}, _fixture
            )

    def test_document_kind_and_file_free_design(self):
        args = {"design": {"fixture": "design"}, "dialectVersion": 1}
        self.pair("VALIDATE_DESIGN", args, {})
        self.reject(
            "VALIDATE_DESIGN",
            dict(args, dialectVersion=True),
            dict(args, resource=_FILE["resource"]),
            dict(args, design={"fixture": "row_save"}),
            dict(args, design={"callback": "validate"}),
        )
        self.pair(
            "PLAN",
            {
                "kind": "migration_apply",
                "design": args["design"],
                "sourceFingerprint": "f" * 64,
            },
            {"plan": {"fixture": "rebuild_plan"}, "evidence": "a" * 64},
        )

    def test_import_and_apply_enforce_the_same_typed_batch(self):
        plan = {"kind": "bulk_import", "batch": _BATCH}
        mutation = dict(plan, **_WRITE, review=_REVIEW)
        self.pair(
            "PLAN", plan, {"plan": {"fixture": "import_plan"}, "evidence": "0" * 64}
        )
        self.pair("MUTATE", mutation, {"operationId": _OPERATION, "outcome": "busy"})
        large = [pack_value("x" * 65528)]
        for batch in (
            dict(_BATCH, columns=["x", "x"], rows=[[pack_value(None)] * 2]),
            dict(_BATCH, rows=[[pack_value(True)]]),
            dict(_BATCH, rows=[[pack_value("x" * 65529)]]),
            dict(_BATCH, rows=[large] * 5),
            dict(_BATCH, rows=_BATCH["rows"] * 101),
            dict(_BATCH, rows=[[]]),
        ):
            self.reject("PLAN", dict(plan, batch=batch))
            self.reject("MUTATE", dict(mutation, batch=batch))

    def test_mutation_requires_the_right_input_and_exact_receipt(self):
        row = dict(_WRITE, kind="update_row", payload={"fixture": "row_save"})
        ddl = dict(_WRITE, kind="migration_apply", review=_REVIEW)
        receipt = {"operationId": _OPERATION, "outcome": "committed"}
        self.pair("MUTATE", row, receipt)
        self.pair("MUTATE", ddl, receipt)
        self.reject(
            "MUTATE",
            dict(row, kind="raw_sql"),
            dict(row, operationId="0" * 32),
            dict(row, resource=_SNAPSHOT),
            dict(row, payload={"sql": "UPDATE t SET x=0"}),
            dict(row, kind="migration_apply"),
            dict(ddl, kind="bulk_import"),
            dict(ddl, review=dict(_REVIEW, confirmed=1)),
        )
        for invalid in (
            dict(receipt, operationId="0" * 32),
            dict(receipt, outcome="ok"),
        ):
            with self.assertRaises(ProtocolError):
                validate_result("MUTATE", row, invalid, _fixture)
