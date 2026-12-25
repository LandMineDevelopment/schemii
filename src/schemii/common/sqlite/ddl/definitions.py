"""Value contract between SQLite design authoring and isolated validation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..catalog import SQLiteCatalog

SQLiteKind = Literal["table", "view", "index", "trigger"]


class SQLiteDefinition(BaseModel):
    """One proposed CREATE, including its expected identity and owning relation.

    Ordinals are zero-based positions in the original document's objects.
    Gaps are significant: SQLite creates auxiliary objects implicitly.
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )
    ordinal: int = Field(ge=0)
    kind: SQLiteKind
    name: str = Field(repr=False)
    table_name: str = Field(repr=False)
    sql: str = Field(repr=False)


# The validator must enforce single, supported CREATE statements, identity,
# dependencies and resource limits in isolation. Return fresh native evidence
# for the entire ordered batch or raise DefinitionError. No target access.
SQLiteValidator = Callable[[tuple[SQLiteDefinition, ...]], SQLiteCatalog]
