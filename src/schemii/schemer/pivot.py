"""Saved pivot options and the fixed, sparse result shared by preview and export."""

from decimal import Decimal, InvalidOperation
from math import isfinite

from pydantic import Field, StrictBool, StrictInt, model_serializer, model_validator
from pydantic.alias_generators import to_camel

from schemii.common.api.errors import ApiProblem
from schemii.schemoo.models import Contract

MAX_ROWS = 100
MAX_COLUMNS = 32
MAX_CELLS = 1000
PIVOT_MEASURE_GUIDANCE = (
    "Choose a saved average, distinct count, additive sum or additive count."
)


class PivotOptions(Contract):
    row_totals: StrictBool = True
    column_totals: StrictBool = True
    grand_total: StrictBool = True
    row_levels: StrictInt = Field(default=1, ge=1, le=2)
    column_levels: StrictInt = Field(default=1, ge=1, le=2)
    row_subtotals: StrictBool = Field(
        default_factory=lambda data: data.get("row_levels") == 2
    )
    column_subtotals: StrictBool = Field(
        default_factory=lambda data: data.get("column_levels") == 2
    )

    @property
    def nested(self) -> bool:
        return self.row_levels == 2 or self.column_levels == 2

    @model_validator(mode="after")
    def valid_subtotals(self):
        if self.row_subtotals and self.row_levels == 1:
            raise ValueError("Row subtotals require two row dimensions.")
        if self.column_subtotals and self.column_levels == 1:
            raise ValueError("Column subtotals require two column dimensions.")
        return self

    @model_serializer(mode="wrap")
    def serialize_options(self, handler, info):
        data = handler(self)
        if not self.nested:
            # Keep the original wire and stored shape for single-level axes.
            for name in (
                "row_levels",
                "column_levels",
                "row_subtotals",
                "column_subtotals",
            ):
                data.pop(to_camel(name) if info.by_alias else name, None)
        return data


# An absent pair has no record. A real NULL axis still identifies an occupied
# cell. Each total has its own scope, never a fabricated key on either axis.
# A disabled total is empty with flag 0, an enabled SQL NULL is empty with flag 1.
PIVOT_COLUMNS = (
    "row",
    "column",
    "value",
    "rowTotal",
    "columnTotal",
    "grandTotal",
    "rowCount",
    "columnCount",
    "cellPresent",
    "rowIsNull",
    "columnIsNull",
    "valueIsNull",
    "rowTotalIsNull",
    "columnTotalIsNull",
    "grandTotalIsNull",
    "oversized",
    "occupiedCount",
)
_NESTED_VALUES = (
    "rowChild",
    "columnChild",
    "rowSubtotal",
    "columnSubtotal",
    "groupSubtotal",
    "rowSubtotalTotal",
    "columnSubtotalTotal",
)
NESTED_PIVOT_COLUMNS = (
    *PIVOT_COLUMNS,
    *_NESTED_VALUES,
    *(name + "IsNull" for name in _NESTED_VALUES),
)


def _number(value, export: bool) -> bool:
    # Console pages retain exact decimals and large integers as text.
    if type(value) is int:
        return True
    if type(value) is float:
        return isfinite(value)
    if isinstance(value, (str, Decimal)):
        if export and isinstance(value, str):
            # Managed CSV protects exact numeric text from spreadsheet coercion.
            value = value.removeprefix("'")
        try:
            return Decimal(value).is_finite()
        except InvalidOperation:
            return False
    return False


def _invalid() -> ApiProblem:
    return ApiProblem(
        502, "invalid_pivot_result", "The pivot result is incomplete or invalid."
    )


def validate_pivot_row(row, *, export: bool = False) -> None:
    """Reject the count-only oversize signal before emitting any rows or CSV."""
    if not isinstance(row, (tuple, list)) or len(row) not in (
        len(PIVOT_COLUMNS),
        len(NESTED_PIVOT_COLUMNS),
    ):
        raise _invalid()
    rows, columns, present, *nulls, oversized, occupied = row[6 : len(PIVOT_COLUMNS)]
    extra = row[len(PIVOT_COLUMNS) :]
    values, flags = extra[: len(_NESTED_VALUES)], extra[len(_NESTED_VALUES) :]
    if any(
        type(flag) is not int or flag not in (0, 1)
        for flag in (present, *nulls, oversized, *flags)
    ):
        raise _invalid()
    if any(type(n) is not int or n < 1 for n in (rows, columns, occupied)):
        raise _invalid()
    if (
        oversized
        or rows > MAX_ROWS
        or columns > MAX_COLUMNS
        or rows * columns > MAX_CELLS
    ):
        raise ApiProblem(
            422,
            "pivot_too_large",
            f"Filter this pivot to at most {MAX_ROWS} rows, {MAX_COLUMNS} columns and {MAX_CELLS} cells.",
        )
    if not present or not max(rows, columns) <= occupied <= rows * columns:
        raise _invalid()
    for index, flag in enumerate(nulls):
        value = row[index]
        if value is None and index >= 3:
            continue  # Absent or SQL NULL, according to this total's flag.
        if flag != (value is None):
            raise _invalid()
        if index >= 2 and value is not None and not _number(value, export):
            raise _invalid()
    for index, (value, flag) in enumerate(zip(values, flags, strict=True)):
        # A missing child or disabled subtotal is NULL with its flag cleared.
        if value is not None and (flag or (index >= 2 and not _number(value, export))):
            raise _invalid()
