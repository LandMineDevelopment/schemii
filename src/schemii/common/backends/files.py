"""Public managed-file descriptors, value limits and safe diagnostics.

Listings never expose paths, filesystem identifiers or checksums. Registration
evidence is private to the provider and the connection metadata store.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
import re
from sys import getsizeof
from typing import TYPE_CHECKING, Literal, Protocol

from .results import QueryResult

if TYPE_CHECKING:
    from pydantic import BaseModel

    from .budgets import ReadBudget


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    snapshot_id: str
    generation: int
    label: str
    refreshed_at: str
    mode: Literal["read_only"] = "read_only"


@dataclass(frozen=True, slots=True)
class WritableInfo:
    writable_id: str
    label: str


@dataclass(frozen=True, slots=True)
class FileRegistration:
    metadata: BaseModel
    sha256: str | None = field(default=None, repr=False)


class ManagedFiles(Protocol):
    def list_available(
        self, budget: ReadBudget
    ) -> tuple[SnapshotInfo | WritableInfo, ...]: ...

    def register(
        self,
        actor_id: str,
        resource: str,
        budget: ReadBudget,
        *,
        generation: int | None = None,
    ) -> FileRegistration: ...

    def validate(
        self, target: BaseModel, actor_id: str, budget: ReadBudget
    ) -> None: ...

    def refresh(self) -> None: ...


class RebuildBlocker(Enum):
    """Public policy hints only. Never include catalog identifiers or row data."""

    OBJECTS = "objects"
    PLAIN = "plain_table"
    KEY = "primary_key"
    INDEX = "index"
    REFERENCE = "foreign_key"
    COLUMNS = "columns"
    SCHEMA = "schema"
    PROJECTION = "row_projection"
    REQUIRED = "required_values"
    STORAGE = "stored_values"


class WorkingError(RuntimeError):
    """The HTTP layer supplies user-facing copy for these stable codes."""

    def __init__(self, code: str, *, rebuild: RebuildBlocker | None = None) -> None:
        self.code = code
        self.rebuild = rebuild
        super().__init__(code)


class SnapshotError(RuntimeError):
    _MESSAGES = {
        "sqlite_unavailable": "Install a SQLite runtime with the required read controls.",
        "snapshot_busy": "The snapshot is busy. Try again when the lock is released.",
        "snapshot_unavailable": "Check the snapshot mount, ownership and read permissions.",
        "snapshot_invalid": "Check the manifest and provision a clean offline SQLite backup.",
        "snapshot_limit": "Reduce the snapshot size, count or validation workload.",
        "snapshot_stale": "The snapshot changed. Verify and bind a new generation.",
    }

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(self._MESSAGES[code])


class SnapshotReadError(RuntimeError):
    """Only fixed diagnostics cross the worker boundary."""

    _MESSAGES = {
        "sqlite_unavailable": "SQLite read controls are unavailable.",
        "snapshot_unavailable": "The snapshot is unavailable.",
        "snapshot_invalid": "The snapshot could not be read.",
        "snapshot_stale": "The snapshot binding changed. Reload the connection.",
        "snapshot_denied": "This read is not allowed.",
        "snapshot_busy": "The snapshot is busy. Try again later.",
        "snapshot_limit": "The snapshot read exceeded a limit.",
        "snapshot_cancelled": "The snapshot read was cancelled.",
        "snapshot_timeout": "The snapshot read timed out.",
    }

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(self._MESSAGES[code])


Scalar = str | bytes | float | int | None
Row = tuple[Scalar, ...]
MAX_COLUMNS = 64
MAX_ROWS = 1000
MAX_BYTES = 1024 * 1024
MAX_VALUE = 64 * 1024
MAX_STEPS = 1_000_000
QUERY_SECONDS = 2.0


def size(value: object) -> int:
    if type(value) is str:
        if len(value) > MAX_VALUE:
            raise SnapshotReadError("snapshot_limit")
        return len(value.encode("utf-8"))
    if type(value) is bytes:
        return len(value)
    if value is None or type(value) in (int, float):
        return 8
    # Never invoke adaptation hooks supplied by a caller.
    raise SnapshotReadError("snapshot_denied")


def result_bytes(result: QueryResult) -> int:
    """Charge native storage, including tuple slots, empty strings and BLOBs.

    The reader already enforces query limits. Count shared scalars once per
    occurrence conservatively. Never adapt a value or retain a mutable row.
    """
    from .console import ConsoleResultColumn

    if type(result) is not QueryResult:
        raise SnapshotReadError("snapshot_denied")
    columns, rows = result.columns, result.rows
    if (
        type(columns) is not tuple
        or not columns
        or any(type(col) is not ConsoleResultColumn for col in columns)
        or type(rows) is not tuple
    ):
        raise SnapshotReadError("snapshot_denied")
    total = getsizeof(columns) + getsizeof(rows)
    for col in columns:
        total += getsizeof(col) + getsizeof(vars(col)) + getsizeof(col.name) + getsizeof(col.data_type)
    for row in rows:
        if type(row) is not tuple or len(row) != len(columns):
            raise SnapshotReadError("snapshot_denied")
        total += getsizeof(row)
        for value in row:
            if value is not None and type(value) not in (str, bytes, int, float):
                raise SnapshotReadError("snapshot_denied")
            total += getsizeof(value)
    return total


# Negative signs already receive formula protection. Match unsigned decimal
# and exponent forms without parsing, rounding or normalizing the original text.
_NUMERIC_TEXT = re.compile(
    r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|Infinity|NaN"
)


def real_text(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return repr(value)


def csv_header(value: str) -> str:
    # Protect formulas even behind leading whitespace, BOMs and controls.
    start = value.lstrip()
    protect = value.startswith(("'", "\t", "\r", "\n")) or (
        start and (not start[0].isprintable() or start[0] in "=+-@＝＋－＠")
    )
    escaped = value.replace("\\", "\\\\").replace("\0", "\\0")
    return "'" + escaped if protect else escaped


def csv_field(value: Scalar) -> str:
    """Preserve the distinction between numeric cells and numeric-looking text."""
    if value is None:
        return "\\N"
    if type(value) is bytes:
        return "\\x" + value.hex()
    if type(value) is str:
        if _NUMERIC_TEXT.fullmatch(value):
            return "'" + value
        return csv_header(value)
    if type(value) is float:
        return real_text(value)
    if type(value) is int:
        return str(value)
    raise SnapshotReadError("snapshot_denied")
