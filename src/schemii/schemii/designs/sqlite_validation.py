"""Compile supported desired definitions in empty memory and reinspect main."""

from __future__ import annotations

from collections.abc import Iterator
import re
from time import monotonic

from schemii.common.sqlite import policy, reader
from schemii.common.sqlite.browse import _quote
from schemii.common.sqlite.catalog import SQLiteCatalog, SQLiteObject, _fold
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError

from .sqlite_definitions import SQLiteDefinition, SQLiteDesignError
from .sqlite_scratch import _Scratch, _scratch


_MAX_VIEW_EXPANSIONS = 64
# Only recognize boundaries needed before native preparation. Never reconstruct
# source or parse trigger programs here. SQLite must accept the original SQL.
_TOKEN = re.compile(
    r"""[ \t\n\r\f]+|--[^\n]*|/\*.*?(?:\*/|\Z)|"""
    r""""(?:""|[^"])*"|'(?:''|[^'])*'|`(?:``|[^`])*`|\[[^\]]*\]|"""
    r"""[a-zA-Z_0-9$\x80-\U0010ffff]+|.""",
    re.DOTALL,
)
_VALUE_PREFIXES = frozenset(
    "DEFAULT SELECT DISTINCT ALL WHERE HAVING WHEN THEN ELSE CASE IS NOT AND OR "
    "BETWEEN LIKE GLOB = < > | & + - * / % ~".split()
)


def _identifier(token: str) -> str:
    if token.startswith("["):
        return token[1:-1]
    if token[0] in "\"'`":
        return token[1:-1].replace(token[0] * 2, token[0])
    return token


def _name_candidates(tokens: list[str]) -> Iterator[tuple[int, str]]:
    """Exclude single-quoted values only in expression positions.

    SQLite also accepts single quotes for names. In particular the comma
    or opening parenthesis in a FROM list can introduce a module, while the
    same punctuation in a DEFAULT expression can introduce a string.
    """
    value_lists = [False]
    previous = ""
    for i, token in enumerate(tokens):
        expects_value = previous in _VALUE_PREFIXES or (
            previous in ("(", ",") and value_lists[-1]
        )
        if not (
            token.startswith("'")
            and expects_value
            and (i + 1 == len(tokens) or tokens[i + 1] not in (".", "("))
        ):
            yield i, token
        word = _fold(token)
        if word in ("SELECT", "VALUES", "WHERE", "HAVING"):
            value_lists[-1] = True
        elif word in ("FROM", "JOIN", ";"):
            value_lists[-1] = False
        elif word == "(":
            # IN 'name' can read a table. IN ('value') is an expression list.
            value_lists.append(
                value_lists[-1] or expects_value or previous in ("AS", "CHECK", "IN")
            )
        elif word == ")" and len(value_lists) > 1:
            value_lists.pop()
        previous = word


def _body(item: SQLiteDefinition, modules: frozenset[str]) -> list[str]:
    tokens = []
    for match in _TOKEN.finditer(item.sql):
        token = match[0]
        # SQLite accepts an open comment at EOF and can store it in the
        # schema. In a multi-object export it would consume subsequent DDL.
        if token.startswith("/*") and (len(token) < 4 or not token.endswith("*/")):
            raise SQLiteDesignError("invalid_definition", item.ordinal)
        if token.startswith(("--", "/*")) or token.isspace():
            continue
        if token in ('"', "'", "`", "[") or "\ufeff" in token:
            raise SQLiteDesignError("invalid_definition", item.ordinal)
        tokens.append(token)

    start = 2
    if item.kind == "index" and len(tokens) > 1 and _fold(tokens[1]) == "UNIQUE":
        start += 1
    if (
        len(tokens) < start + 2
        or _fold(tokens[0]) != "CREATE"
        or _fold(tokens[start - 1]) != item.kind.upper()
        or [_fold(t) for t in tokens[start : start + 3]] == ["IF", "NOT", "EXISTS"]
    ):
        raise SQLiteDesignError("unsupported_definition", item.ordinal)
    if tokens[start + 1] == ".":
        if _fold(_identifier(tokens[start])) != "MAIN" or len(tokens) < start + 4:
            raise SQLiteDesignError("unsupported_definition", item.ordinal)
        start += 2
    if _identifier(tokens[start]) != item.name:
        raise SQLiteDesignError("definition_identity", item.ordinal)
    body = tokens[start + 1 :]
    if item.kind == "table" and body[0] != "(":
        raise SQLiteDesignError("unsupported_definition", item.ordinal)

    # Eponymous virtual tables can be connected while preparing a view,
    # before an authorizer sees a READ. Include single-quoted names because
    # SQLite also accepts them as identifiers in object-name positions.
    for i, token in _name_candidates(body):
        name = _identifier(token).lower()
        if name in modules or name.startswith(("pragma_", "sqlite_")):
            raise SQLiteDesignError("unsupported_definition", item.ordinal)
        if _fold(token) == "COLLATE" and (
            i + 1 == len(body)
            or _fold(_identifier(body[i + 1])) not in ("BINARY", "RTRIM", "NOCASE")
        ):
            raise SQLiteDesignError("unsupported_definition", item.ordinal)
        if item.kind in ("view", "trigger") and _fold(token) == "WITH":
            # SQLite can elide an unused CTE without resolving its sources.
            raise SQLiteDesignError("unsupported_definition", item.ordinal)
    return body


def _prepare(
    definitions: tuple[SQLiteDefinition, ...], db: _Scratch
) -> dict[str, list[str]]:
    if type(definitions) is not tuple:
        raise SQLiteDesignError("invalid_definition")
    if len(definitions) > reader._MAX_ROWS:
        raise SQLiteDesignError("snapshot_limit")
    remaining = reader._MAX_BYTES
    previous = -1
    views = set()
    for item in definitions:
        db.check()
        if (
            type(item) is not SQLiteDefinition
            or type(item.ordinal) is not int
            or item.ordinal <= previous
            or item.ordinal >= reader._MAX_ROWS
            or item.kind not in ("table", "index", "view", "trigger")
        ):
            raise SQLiteDesignError("invalid_definition")
        previous = item.ordinal
        # Empty quoted identifiers are valid. _body and the native authorizer
        # both verify the exact declared name and owning relation.
        for text in (item.sql, item.name, item.table_name):
            if type(text) is not str:
                raise SQLiteDesignError("invalid_definition", item.ordinal)
            if len(text) > policy._MAX_SQL:
                raise SQLiteDesignError("snapshot_limit", item.ordinal)
            if "\0" in text:
                raise SQLiteDesignError("invalid_definition", item.ordinal)
            size = len(text.encode())
            remaining -= size
            if size > policy._MAX_SQL or remaining < 0:
                raise SQLiteDesignError("snapshot_limit", item.ordinal)
        if not item.sql:
            raise SQLiteDesignError("invalid_definition", item.ordinal)
        if item.name.lower().startswith(("pragma_", "sqlite_")):
            raise SQLiteDesignError("unsupported_definition", item.ordinal)
        if item.kind == "view":
            views.add(_fold(item.name))

    triggers = {}
    references = {}
    for item in definitions:
        db.check()
        body = _body(item, db.modules)
        if item.kind == "trigger":
            # Only the event and UPDATE OF header need further checking.
            on = next((i for i, t in enumerate(body) if _fold(t) == "ON"), None)
            if not on:
                raise SQLiteDesignError("invalid_definition", item.ordinal)
            triggers[item.name] = [_fold(t) for t in body[:on]]
        if item.kind == "view":
            name = _fold(item.name)
            names = (_fold(_identifier(t)) for _, t in _name_candidates(body))
            references[name] = [t for t in names if t in views and t != name]

    # A chain of views with repeated inputs can expand exponentially during
    # preparation, outside the VM progress callback. Bound potential copies
    # conservatively, including quoted references and forward declarations.
    for name in references:
        db.check()
        pending = [name]
        expanded = 0
        while pending:
            current = pending.pop()
            expanded += 1
            pending.extend(references[current])
            if expanded + len(pending) > _MAX_VIEW_EXPANSIONS:
                raise SQLiteDesignError("snapshot_limit")
    return triggers


def _trigger_event(tokens: list[str], columns: list[str], ordinal: int) -> str:
    if tokens[0] in ("BEFORE", "AFTER"):
        tokens = tokens[1:]
    elif tokens[:2] == ["INSTEAD", "OF"]:
        tokens = tokens[2:]
    event = tokens[0]
    if tokens[:2] == ["UPDATE", "OF"]:
        # Native SQLite silently ignores misspelled UPDATE OF columns, even
        # if another column in the list would cause the trigger to fire.
        known = {_fold(column) for column in columns}
        if any(_identifier(token) not in known for token in tokens[2::2]):
            raise SQLiteDesignError("unresolved_dependency", ordinal)
    return event


def _dependencies(
    db: _Scratch,
    definitions: tuple[SQLiteDefinition, ...],
    catalog: SQLiteCatalog,
    triggers: dict[str, list[str]],
) -> None:
    relations: dict[str, SQLiteObject] = {}
    native = [
        obj
        for obj in catalog.objects
        if obj.sql is not None and obj.name != "sqlite_sequence"
    ]
    if len(native) != len(definitions):
        raise SQLiteDesignError("definition_identity")
    for item, obj in zip(definitions, native):
        if (item.kind, item.name, item.table_name) != (
            obj.kind,
            obj.name,
            obj.table_name,
        ):
            raise SQLiteDesignError("definition_identity", item.ordinal)
        if obj.kind in ("table", "view"):
            if not obj.columns or "unresolved_foreign_key" in obj.warnings:
                raise SQLiteDesignError("unresolved_dependency", item.ordinal)
            relations[obj.name] = obj

    # SQLite defers view and trigger body resolution. Compile a representative
    # operation for each event, including every writable column for UPDATE OF.
    # EXPLAIN runs no DML, expressions, or trigger programs.
    probes: dict[str, int | None] = {}
    for item in definitions:
        if item.kind == "trigger":
            owner = relations.get(item.table_name)
            if owner is None or not owner.columns:
                raise SQLiteDesignError("unresolved_dependency", item.ordinal)
            columns = [col.name for col in owner.columns if col.hidden == 0]
            event = _trigger_event(triggers[item.name], columns, item.ordinal)
            relation = "main." + _quote(owner.name)
            if event == "UPDATE":
                assignments = ", ".join(_quote(name) + "=NULL" for name in columns)
                sql = f"UPDATE {relation} SET {assignments}"
            elif event == "INSERT":
                sql = f"INSERT INTO {relation} DEFAULT VALUES"
            elif event == "DELETE":
                sql = f"DELETE FROM {relation}"
            else:
                raise SQLiteDesignError("unsupported_definition", item.ordinal)
            # SQLite prepares all triggers for the same event together. A
            # failure in that group cannot be attributed to its first member.
            probes[sql] = None if sql in probes else item.ordinal

    for sql, ordinal in probes.items():
        db.explain(sql, ordinal)

    for item in definitions:
        if item.kind == "view":
            db.explain("SELECT * FROM main." + _quote(item.name), item.ordinal)
        elif item.kind == "table":
            # Also resolve default expressions, generated column cycles and
            # FK parent-key compatibility, including empty child tables.
            sql = "INSERT INTO main." + _quote(item.name) + " DEFAULT VALUES"
            if sql not in probes:
                db.explain(sql, item.ordinal)


def validate_sqlite_definitions(
    definitions: tuple[SQLiteDefinition, ...], *, budget: ReadBudget | None = None
) -> SQLiteCatalog:
    """Return fresh native evidence or a fixed, source-free design error."""
    try:
        deadline = monotonic() + reader._QUERY_SECONDS
        if budget is not None:
            budget.check()
            deadline = min(deadline, budget.deadline)
        bounded = ReadBudget.start(deadline, budget.cancel if budget else None)
        with _scratch(bounded) as db:
            triggers = _prepare(definitions, db)
            for item in definitions:
                db.create(item)
            catalog = db.inspect()
            _dependencies(db, definitions, catalog, triggers)
        bounded.check()
        return catalog
    except SQLiteDesignError as error:
        failure = SQLiteDesignError(error.code, error.ordinal)
    except SnapshotReadError as error:
        failure = SQLiteDesignError(error.code)
    except MemoryError:
        failure = SQLiteDesignError("snapshot_limit")
    except (UnicodeError, OverflowError):
        failure = SQLiteDesignError("invalid_definition")
    except Exception:
        # Optional driver, missing configuration APIs, or failed native probe.
        failure = SQLiteDesignError("sqlite_unavailable")
    # Do not retain an implicit exception context containing driver diagnostics.
    raise failure
