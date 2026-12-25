"""Semantic field families and conservative equality checks for authored joins."""

from schemii.common.backends.adapter import AnalyticsDialect
from schemii.common.backends.schema import SchemaColumn


def type_family(column: SchemaColumn) -> str:
    if column.family in {"integer", "float", "numeric"}:
        return "numeric"
    if column.family == "text":
        return "text"
    # A broad family like 'other' does not establish equality compatibility.
    return column.data_type.lower().split("(")[0].strip()


def validate_join_types(
    dialect: AnalyticsDialect, left: str, right: str, *, comparison: bool = False
) -> None:
    if not dialect.comparable_types(left, right):
        label = "Comparison" if comparison else "Connection"
        raise ValueError(
            f"{label} columns must have comparable types without casts ({left or 'unknown'} and {right or 'unknown'})."
        )
