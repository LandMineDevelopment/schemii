"""Validate one bounded pivot across the pages of its original execution."""

from hashlib import sha256

from schemii.common.api.errors import ApiProblem

from .delivery import encode
from .pivot import PIVOT_COLUMNS, validate_pivot_row


def _invalid():
    raise ApiProblem(
        502,
        "invalid_pivot_result",
        "The pivot result is inconsistent. Refresh the report.",
    )


class PivotResult:
    def __init__(self, options, *, export):
        self.export = export
        self.enabled = {
            "rowTotal": options["rowTotals"],
            "columnTotal": options["columnTotals"],
            "grandTotal": options["grandTotal"],
        }
        self.shape = None
        self.rows: dict[bytes, bytes] = {}
        self.columns: dict[bytes, bytes] = {}
        self.cells: set[tuple[bytes, bytes]] = set()

    def validate(self, page, result_count):
        if tuple(column.name for column in page.columns) != PIVOT_COLUMNS or (
            not page.rows and page.next_cursor is not None
        ):
            _invalid()
        for row in page.rows:
            self._cell(row)
        if page.next_cursor is None and not page.truncated:
            actual = len(self.rows), len(self.columns), len(self.cells)
            if self.shape is not None and self.shape[:3] != actual:
                _invalid()
            if result_count is not None and result_count != len(self.cells):
                _invalid()

    def _cell(self, row):
        if not isinstance(row, (tuple, list)) or len(row) != len(PIVOT_COLUMNS):
            _invalid()
        cell = dict(zip(PIVOT_COLUMNS, row))
        # Managed CSV pages encode SQL NULL as \N. Consult the server flags so
        # a literal \N on another source stays a distinct group. Never modify
        # the values that the provider prepared for the actual download.
        if self.export:
            for name in ("row", "column", "value", *self.enabled):
                if cell[name] == r"\N" and (
                    cell[name + "IsNull"] or not self.enabled.get(name, True)
                ):
                    cell[name] = None
        validate_pivot_row(list(cell.values()), export=self.export)
        for name, enabled in self.enabled.items():
            null = cell[name + "IsNull"]
            if enabled:
                if (cell[name] is None) != bool(null):
                    _invalid()
            elif cell[name] is not None or null:
                _invalid()

        def key(name):
            # Do not retain potentially large dimension or total values between pages.
            return sha256(encode((cell[name], cell[name + "IsNull"]))).digest()

        shape = (
            cell["rowCount"],
            cell["columnCount"],
            cell["occupiedCount"],
            key("grandTotal"),
        )
        if self.shape is None:
            self.shape = shape
        if self.shape != shape:
            _invalid()

        pair = key("row"), key("column")
        if pair in self.cells:
            _invalid()
        self.cells.add(pair)
        for axis, member, total, count in (
            (self.rows, pair[0], key("rowTotal"), cell["rowCount"]),
            (self.columns, pair[1], key("columnTotal"), cell["columnCount"]),
        ):
            if axis.setdefault(member, total) != total or len(axis) > count:
                _invalid()
        if len(self.cells) > cell["occupiedCount"]:
            _invalid()
