"""Validate one bounded pivot across the pages of its original execution."""

from hashlib import sha256

from schemii.common.api.errors import ApiProblem

from .delivery import encode
from .pivot import NESTED_PIVOT_COLUMNS, PIVOT_COLUMNS, PivotOptions, validate_pivot_row


def _invalid():
    raise ApiProblem(
        502,
        "invalid_pivot_result",
        "The pivot result is inconsistent. Refresh the report.",
    )


class PivotResult:
    def __init__(self, options, *, export):
        self.export = export
        axes = PivotOptions.model_validate(
            {
                name: options[name]
                for field in PivotOptions.model_fields.values()
                if (name := field.alias) in options
            }
        )
        self.projection = NESTED_PIVOT_COLUMNS if axes.nested else PIVOT_COLUMNS
        self.row_keys, self.column_keys = axes.row_keys, axes.column_keys
        self.keys = {"r": "row", "c": "column"}
        self.groups = axes.totals()
        self.enabled = {group.column: group.enabled for group in self.groups}
        if axes.nested:
            self.keys.update(r2="rowChild", c2="columnChild")
            self.enabled.update(
                rowChild=axes.row_levels == 2, columnChild=axes.column_levels == 2
            )
        self.shape = None
        self.rows: set[tuple[bytes, ...]] = set()
        self.columns: set[tuple[bytes, ...]] = set()
        self.cells: set[tuple[bytes, ...]] = set()
        self.totals: dict[tuple[str, tuple[bytes, ...]], bytes] = {}

    def validate(self, page, result_count):
        if tuple(column.name for column in page.columns) != self.projection or (
            not page.rows and page.next_cursor is not None
        ):
            _invalid()
        for row in page.rows:
            self._cell(row)
        if page.next_cursor is None and not page.truncated:
            actual = len(self.rows), len(self.columns), len(self.cells)
            if self.shape is not None and self.shape != actual:
                _invalid()
            if result_count is not None and result_count != len(self.cells):
                _invalid()

    def _cell(self, row):
        if not isinstance(row, (tuple, list)) or len(row) != len(self.projection):
            _invalid()
        cell = dict(zip(self.projection, row, strict=True))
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

        shape = cell["rowCount"], cell["columnCount"], cell["occupiedCount"]
        if self.shape is None:
            self.shape = shape
        if self.shape != shape:
            _invalid()

        members = {axis: key(name) for axis, name in self.keys.items()}
        row_id = tuple(members[k] for k in self.row_keys)
        column_id = tuple(members[k] for k in self.column_keys)
        pair = row_id + column_id
        if pair in self.cells:
            _invalid()
        self.rows.add(row_id)
        self.columns.add(column_id)
        self.cells.add(pair)
        if (
            len(self.rows) > shape[0]
            or len(self.columns) > shape[1]
            or len(self.cells) > shape[2]
        ):
            _invalid()
        for group in self.groups:
            if group.enabled:
                identity = group.scope, tuple(members[k] for k in group.keys)
                total = key(group.column)
                if self.totals.setdefault(identity, total) != total:
                    _invalid()
