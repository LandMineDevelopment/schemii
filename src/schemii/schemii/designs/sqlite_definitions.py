"""Value contract between SQLite design authoring and isolated validation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from schemii.common.sqlite.catalog import SQLiteCatalog

SQLiteKind = Literal["table", "view", "index", "trigger"]


class SQLiteDesignError(ValueError):
    """Pass only fixed reason codes, never native errors, names or SQL."""

    def __init__(self, code: str, ordinal: int | None = None) -> None:
        self.code = code
        self.ordinal = ordinal
        super().__init__(code)


class _Value(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )


class SQLiteEdit(_Value):
    """Replace one existing definition in main, identified by exact kind and name."""

    kind: SQLiteKind
    name: str = Field(repr=False)
    sql: str = Field(repr=False)


class SQLiteDefinition(_Value):
    """One proposed CREATE, including its expected identity and owning relation.

    Ordinals are zero-based positions in the original document's objects.
    Gaps are significant: SQLite creates auxiliary objects implicitly.
    """

    ordinal: int = Field(ge=0)
    kind: SQLiteKind
    name: str = Field(repr=False)
    table_name: str = Field(repr=False)
    sql: str = Field(repr=False)


# The validator must enforce single, supported CREATE statements, identity,
# dependencies and resource limits in isolation. Return fresh native evidence
# for the entire ordered batch or raise SQLiteDesignError. No target access.
SQLiteValidator = Callable[[tuple[SQLiteDefinition, ...]], SQLiteCatalog]
