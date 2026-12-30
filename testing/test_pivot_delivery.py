"""The preview and download must agree on the same bounded pivot result."""

import csv
from io import StringIO
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.common.backends.console import ConsoleResultColumn
from schemii.schemer import streaming
from schemii.schemer.access import ReportAccess
from schemii.schemer.pivot import PIVOT_COLUMNS

OPTIONS = dict(
    rowTotals=True,
    columnTotals=True,
    grandTotal=True,
    maxRows=100,
    maxColumns=32,
    maxCells=1000,
    rowLabel="Region",
    columnLabel="Team",
    measureLabel="Units",
)
COLUMNS = [ConsoleResultColumn(name=key, dataType="text") for key in PIVOT_COLUMNS]
CELLS = [
    [None, None, 2, 5, 2, 12, 2, 2, 1, 1, 1, 0, 0, 0, 0, 0, 3],
    [None, "", 3, 5, 10, 12, 2, 2, 1, 1, 0, 0, 0, 0, 0, 0, 3],
    ["West", "", 7, 7, 10, 12, 2, 2, 1, 0, 0, 0, 0, 0, 0, 0, 3],
]
OVERSIZED = [None] * 6 + [1, 33, 0, 1, 1, 1, 1, 1, 1, 1, 33]


def page(rows, *, more=False, truncated=False):
    return SimpleNamespace(
        rows=rows,
        columns=COLUMNS,
        truncated=truncated,
        next_cursor="next" if more else None,
    )


class PivotStreamTest(IsolatedAsyncioTestCase):
    def prepare(self, *pages, export=False, count=None, options=OPTIONS, sibling=False):
        self.sent = []
        self.access = Mock(
            spec=ReportAccess,
            actor="reader",
            operation=TargetOperation.REPORT_EXPORT
            if export
            else TargetOperation.REPORT_READ,
        )
        self.access.grant = {"can_drill": False}
        self.console = Mock()
        self.console.reserve_read_target.return_value = SimpleNamespace(id="read")
        results = [SimpleNamespace(id="result", row_count=count)]
        self.console.get_owned.return_value = SimpleNamespace(
            status="succeeded", results=results
        )
        self.console.page.side_effect = pages
        model = SimpleNamespace(
            connection_id="profile", database="db", namespace="main"
        )
        plan = SimpleNamespace(
            statement=SimpleNamespace(catalog_fingerprint=None),
            document=dict(
                pivot=options,
                measure=dict(id="private", outputIndex=2),
                sql="private",
                drillAvailable=True,
                outputLabels=list(PIVOT_COLUMNS),
                filterCoverage={"policyApplied": True, "prompts": []},
            ),
        )
        services = SimpleNamespace(console=self.console, report_access=self.access)
        tiles = [dict(tileId="saved", plan=plan)]
        if sibling:
            results.append(SimpleNamespace(id="result2", row_count=3))
            tiles.append(dict(tileId="next", plan=plan))
        return streaming.response(services, "reader", model, tiles, export=export)

    async def send(self, message):
        self.sent.append(message)

    async def collect(self, *pages, **kwargs):
        response = self.prepare(*pages, **kwargs)
        await response.stream_response(self.send)
        self.console.close_result.assert_called_once_with(
            "reader", None, "read", "result"
        )
        self.assertEqual(self.sent[0]["status"], 200)
        self.assertIs(self.sent[-1]["more_body"], False)
        text = b"".join(m["body"] for m in self.sent[1:]).decode()
        if kwargs.get("export"):
            return list(csv.reader(StringIO(text)))
        return [json.loads(line) for line in text.splitlines()]

    async def test_bounded_preview_keeps_uncapped_totals_and_full_export(self):
        with patch.dict(streaming.LIMITS, rows=1):
            frames = await self.collect(page(CELLS))
            download = await self.collect(
                page(CELLS[:1], more=True), page(CELLS[1:]), export=True
            )
        plan = frames[0]["tiles"][0]["plan"]
        self.assertNotIn("private", str(plan))
        self.assertFalse(plan["drillAvailable"])
        self.assertEqual(plan["pivot"], OPTIONS)
        self.assertEqual(plan["filterCoverage"], {"policyApplied": True, "prompts": []})
        self.assertEqual(frames[2]["rows"], CELLS[:1])
        self.assertTrue(frames[3]["limitReached"])
        self.assertEqual(frames[3]["reason"], "row_limit")
        self.assertEqual(download[0], list(PIVOT_COLUMNS))
        self.assertEqual(
            download[1:],
            [["" if value is None else str(value) for value in row] for row in CELLS],
        )

    async def test_database_limit_is_explicit_and_cannot_create_a_download(self):
        partial = page(CELLS[:1], truncated=True)
        frames = await self.collect(partial)
        self.assertEqual(frames[2]["rows"], CELLS[:1])
        self.assertTrue(frames[3]["limitReached"])
        self.assertEqual(frames[3]["reason"], "database_limit")
        await self.refused(partial, 422, "report_result_truncated")
        with patch.dict(streaming.LIMITS, totalBytes=1):
            frames = await self.collect(page(CELLS))
        self.assertEqual(frames[2]["rows"], [])
        self.assertTrue(frames[3]["limitReached"])
        self.assertEqual(frames[3]["reason"], "dashboard_byte_limit")

    async def test_empty_and_null_are_not_totals_or_a_missing_row(self):
        frames = await self.collect(page([]), count=0)
        self.assertEqual(frames[2]["rows"], [])
        self.assertFalse(frames[3]["limitReached"])
        self.assertEqual(
            await self.collect(page([]), export=True), [list(PIVOT_COLUMNS)]
        )
        options = dict(OPTIONS, rowTotals=False, columnTotals=False)
        row = [r"\N", "", None, None, None, None, 1, 1, 1, 0, 0, 1, 0, 0, 1, 0, 1]
        frames = await self.collect(page([row]), options=options)
        self.assertEqual(frames[2]["rows"], [row])
        managed = [r"\\N", "", *([r"\N"] * 4), *row[6:]]
        download = await self.collect(page([managed]), options=options, export=True)
        self.assertEqual(download[1], list(map(str, managed)))
        number = "'9007199254740993.05"
        exact = [r"\N", r"\N", *([number] * 4), 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 1]
        download = await self.collect(page([exact]), export=True)
        self.assertEqual(download[1], list(map(str, exact)))

    async def refused(self, invalid, status, code):
        response = self.prepare(invalid, export=True)
        with self.assertRaises(ApiProblem) as caught:
            await response.stream_response(self.send)
        self.assertEqual(
            (caught.exception.status_code, caught.exception.code), (status, code)
        )
        self.assertEqual(self.sent, [])
        self.console.close_result.assert_called_once()

    async def test_sentinel_and_malformed_pages_fail_before_data_or_download_headers(
        self,
    ):
        wrong_order = page(CELLS)
        wrong_order.columns = COLUMNS[::-1]
        for invalid, status, code in (
            (page([OVERSIZED]), 422, "pivot_too_large"),
            (
                page([[None, None, 1, None, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 1]]),
                502,
                "invalid_pivot_result",
            ),
            (wrong_order, 502, "invalid_pivot_result"),
            (page([CELLS[0][:-1]]), 502, "invalid_pivot_result"),
            (page(CELLS[:2]), 502, "invalid_pivot_result"),
            (page([CELLS[0], CELLS[0], CELLS[2]]), 502, "invalid_pivot_result"),
        ):
            with self.subTest(code=code):
                frames = await self.collect(invalid)
                self.assertEqual(
                    [f["type"] for f in frames], ["start", "execution", "error", "end"]
                )
                self.assertEqual(frames[2]["code"], code)
                await self.refused(invalid, status, code)

    async def test_oversized_tile_does_not_discard_following_dashboard_results(self):
        response = self.prepare(page([OVERSIZED]), page(CELLS), sibling=True)
        await response.stream_response(self.send)
        frames = [json.loads(message["body"]) for message in self.sent[1:-1]]
        self.assertEqual(
            [(frame["type"], frame.get("tileId")) for frame in frames[2:]],
            [("error", "saved"), ("rows", "next"), ("complete", "next"), ("end", None)],
        )
        self.assertEqual(frames[2]["code"], "pivot_too_large")
        self.assertEqual(frames[3]["rows"], CELLS)
        self.assertEqual(self.console.close_result.call_count, 2)

    async def test_drift_in_a_later_page_never_completes(self):
        for column, value in (
            ("rowTotal", 6),
            ("grandTotal", 20),
            ("occupiedCount", 4),
        ):
            changed = CELLS[1].copy()
            changed[PIVOT_COLUMNS.index(column)] = value
            pages = page(CELLS[:1], more=True), page([changed, CELLS[2]])
            frames = await self.collect(*pages)
            self.assertEqual(frames[-2]["code"], "invalid_pivot_result")
            self.assertNotIn("complete", [f["type"] for f in frames])
            response = self.prepare(*pages, export=True)
            with self.assertRaises(RuntimeError):
                await response.stream_response(self.send)
            self.assertTrue(self.sent[-1]["more_body"])
            self.console.close_result.assert_called_once()

    async def test_revoked_before_first_body_discards_buffered_download(self):
        response = self.prepare(page(CELLS), export=True)

        async def revoke(message):
            self.sent.append(message)
            self.access.check.side_effect = ApiProblem(
                403, "report_access_revoked", "Revoked"
            )

        with self.assertRaisesRegex(ApiProblem, "Revoked"):
            await response.stream_response(revoke)
        self.assertEqual([m["type"] for m in self.sent], ["http.response.start"])
        self.console.close_result.assert_called_once()
