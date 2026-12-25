"""Source-derived PostgreSQL gateway metadata for the developer DB map."""

from __future__ import annotations

import ast
from collections.abc import Callable
from functools import lru_cache
import hashlib
import importlib.util
import inspect
import re
import sys
from types import ModuleType
from typing import Any

from schemii.common.backends.adapter import (
    BulkSession, DatabaseAdapter, DatabaseSession, RawAccess, RetainedSession,
)
from schemii.common.backends.ddl import DDLSession
from schemii.common.source_inspection import (
    SourceAnalysis,
    SourceInspectionLimits,
    SourceRegistry,
    attribute_parts,
    callable_signature,
    inspect_direct_calls,
    is_first_party,
    python_object_id,
)

from .adapter import PostgresAdapter, PostgresSession
from .admission import PostgresRuntime
from .ddl import compiler, conversions, rebuilds, tables, type_changes
from .gateway import PsycopgPostgresGateway


_MAX_CALLABLES = 96
_MAX_CALL_DEPTH = 8
_MAX_CALLS_PER_CALLABLE = 64
_MAX_QUERIES = 64
_MAX_QUERY_CHARACTERS = 64_000
_MAX_TOTAL_QUERY_CHARACTERS = 512_000
_MAX_INLINE_STATEMENTS = 32
_MAX_INLINE_EXPRESSION_CHARACTERS = 2_000
_OFFLINE_PLANNERS = (compiler, conversions, rebuilds, tables, type_changes)
_SQL_CALLS = ("execute", "_execute_rows", "_execute_statement", "_bounded_rows", "paginate")
_SQL_MARKER = re.compile(r"/\*\s*([a-z][a-z0-9_]*)\s*\*/", re.IGNORECASE)
_SQL_CATALOG_SOURCE = re.compile(
    r"\b(?:FROM|JOIN)\s+(pg_catalog\.[a-z_][a-z0-9_]*)",
    re.IGNORECASE,
)
_SQL_ALIAS = re.compile(
    r'\bAS\s+(?:"([^"]+)"|([a-z_][a-z0-9_$]*))\s*$',
    re.IGNORECASE | re.DOTALL,
)
_SQL_TRAILING_IDENTIFIER = re.compile(
    r'(?:"([^"]+)"|([a-z_][a-z0-9_$]*))\s*$',
    re.IGNORECASE,
)
_SQL_LEADING_COMMENTS = re.compile(
    r"\A\s*(?:(?:/\*.*?\*/)|(?:--[^\n]*(?:\n|\Z)))\s*",
    re.DOTALL,
)
_SQL_STATEMENTS = frozenset(
    {
        "ALTER",
        "BEGIN",
        "CALL",
        "CREATE",
        "DELETE",
        "DROP",
        "INSERT",
        "MERGE",
        "SELECT",
        "SET",
        "SHOW",
        "TRUNCATE",
        "UPDATE",
        "WITH",
    }
)
_READ_ONLY_STATEMENTS = frozenset({"BEGIN", "SELECT", "SET", "SHOW", "WITH"})


def _contract_parameters(subject: object) -> list[dict[str, Any]]:
    return callable_signature(subject)["parameters"]


def _return_annotation(subject: object) -> str:
    return callable_signature(subject)["returnAnnotation"]


def _contract_methods():
    # The installed provider owns one adapter and one session class, with
    # separately authorized console and migration capabilities.
    for contract in (DatabaseAdapter, DatabaseSession, RetainedSession, RawAccess, BulkSession, DDLSession):
        owner = PostgresAdapter if contract is DatabaseAdapter else PostgresSession
        for name, subject in vars(contract).items():
            if not name.startswith("_") and inspect.isfunction(subject):
                yield name, subject, getattr(owner, name)


def _resolve_callable(
    node: ast.AST,
    *,
    callable_subject: object,
) -> tuple[object | None, str]:
    subject = inspect.unwrap(callable_subject)
    globals_by_name = getattr(subject, "__globals__", {})
    if isinstance(node, ast.Name):
        return globals_by_name.get(node.id), "module"
    if not isinstance(node, ast.Attribute):
        return None, "unresolved"
    parts = attribute_parts(node)
    if parts and len(parts) == 2 and parts[0] in {"self", "cls"}:
        for owner in (PostgresSession, PostgresAdapter, PsycopgPostgresGateway):
            if hasattr(owner, parts[1]):
                return getattr(owner, parts[1]), "runtime-binding"
    if parts and (parts[:-1] == ["self", "_gateway"] or parts[:-1] == ["gateway"]):
        return getattr(PsycopgPostgresGateway, parts[-1], None), "runtime-binding"
    if parts and parts[:-1] == ["self", "_runtime"]:
        return getattr(PostgresRuntime, parts[-1], None), "runtime-binding"
    if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
        if globals_by_name.get(node.value.func.id) is PsycopgPostgresGateway:
            return getattr(PsycopgPostgresGateway, node.attr, None), "runtime-binding"
    if isinstance(node.value, ast.Name):
        return getattr(globals_by_name.get(node.value.id), node.attr, None), "module"
    return None, "unresolved"


def _module_tree(module: ModuleType) -> ast.Module | None:
    try:
        return ast.parse(inspect.getsource(module))
    except (OSError, SyntaxError, TypeError):
        return None


def _imported_symbol_module(
    subject: object, symbol: str, module_tree: Callable[[ModuleType], ast.Module | None],
) -> ModuleType | None:
    module = inspect.getmodule(inspect.unwrap(subject))
    if module is None:
        return None
    tree = module_tree(module)
    if tree is None:
        return module if symbol in vars(module) else None
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == symbol for target in targets):
                return module
        if not isinstance(node, ast.ImportFrom):
            continue
        if not any((alias.asname or alias.name) == symbol for alias in node.names):
            continue
        relative = f"{'.' * node.level}{node.module or ''}"
        try:
            module_name = importlib.util.resolve_name(relative, module.__package__ or "")
            return sys.modules.get(module_name)
        except (ImportError, ValueError):
            return None
    return None


def _assignment_location(
    module: ModuleType | None, name: str, module_tree: Callable[[ModuleType], ast.Module | None],
) -> dict[str, Any]:
    if module is None:
        return {"path": "", "definitionLine": None, "endLine": None}
    tree = module_tree(module)
    for node in tree.body if tree else ():
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            return {
                "path": f"{module.__name__.replace('.', '/')}.py",
                "definitionLine": node.lineno,
                "endLine": getattr(node, "end_lineno", node.lineno),
            }
    return {
        "path": f"{module.__name__.replace('.', '/')}.py",
        "definitionLine": None,
        "endLine": None,
    }


def _sql_statement(sql: str) -> str:
    candidate = sql
    while True:
        stripped = _SQL_LEADING_COMMENTS.sub("", candidate, count=1)
        if stripped == candidate:
            break
        candidate = stripped
    match = re.match(r"\s*([A-Za-z]+)", candidate)
    return match.group(1).upper() if match else "SQL"


def _sql_top_level_words(sql: str) -> list[tuple[str, int, int]]:
    """Return unquoted words outside comments, strings, and parentheses."""

    words: list[tuple[str, int, int]] = []
    depth = 0
    index = 0
    while index < len(sql):
        character = sql[index]
        following = sql[index + 1] if index + 1 < len(sql) else ""
        if character == "'":
            index += 1
            while index < len(sql):
                if sql[index] == "'":
                    if index + 1 < len(sql) and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if character == '"':
            index += 1
            while index < len(sql):
                if sql[index] == '"':
                    if index + 1 < len(sql) and sql[index + 1] == '"':
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if character == "-" and following == "-":
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline < 0 else newline + 1
            continue
        if character == "/" and following == "*":
            end = sql.find("*/", index + 2)
            index = len(sql) if end < 0 else end + 2
            continue
        if character == "(":
            depth += 1
            index += 1
            continue
        if character == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and (character.isalpha() or character == "_"):
            start = index
            index += 1
            while index < len(sql) and (
                sql[index].isalnum() or sql[index] in {"_", "$"}
            ):
                index += 1
            words.append((sql[start:index].upper(), start, index))
            continue
        index += 1
    return words


def _split_sql_projection(projection: str) -> list[str]:
    fields: list[str] = []
    depth = 0
    start = 0
    index = 0
    while index < len(projection):
        character = projection[index]
        following = projection[index + 1] if index + 1 < len(projection) else ""
        if character in {"'", '"'}:
            quote = character
            index += 1
            while index < len(projection):
                if projection[index] == quote:
                    if index + 1 < len(projection) and projection[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if character == "-" and following == "-":
            newline = projection.find("\n", index + 2)
            index = len(projection) if newline < 0 else newline + 1
            continue
        if character == "/" and following == "*":
            end = projection.find("*/", index + 2)
            index = len(projection) if end < 0 else end + 2
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(0, depth - 1)
        elif character == "," and depth == 0:
            fields.append(projection[start:index].strip())
            start = index + 1
        index += 1
    fields.append(projection[start:].strip())
    return [field for field in fields if field]


def _sql_result_columns(sql: str) -> list[str]:
    """Derive the outer SELECT row keys from the static SQL projection."""

    words = _sql_top_level_words(sql)
    selected = next(
        (
            (end, position)
            for position, (word, _start, end) in enumerate(words)
            if word == "SELECT"
        ),
        None,
    )
    if selected is None:
        return []
    select_end, select_position = selected
    from_start = next(
        (start for word, start, _end in words[select_position + 1 :] if word == "FROM"),
        len(sql),
    )
    columns: list[str] = []
    for expression in _split_sql_projection(sql[select_end:from_start]):
        alias = _SQL_ALIAS.search(expression)
        terminal = alias or _SQL_TRAILING_IDENTIFIER.search(expression)
        if terminal is None:
            continue
        name = terminal.group(1) or terminal.group(2)
        if name and name not in columns:
            columns.append(name)
    return columns


def _query_record(
    query_id: str, name: str, sql: str, location: dict[str, Any],
) -> dict[str, Any]:
    marker_match = _SQL_MARKER.search(sql)
    marker = marker_match.group(1) if marker_match else ""
    return {
        "id": query_id,
        "name": name,
        "marker": marker,
        "statement": _sql_statement(sql),
        "placeholderCount": len(re.findall(r"(?<!%)%s", sql)),
        "resultColumns": _sql_result_columns(sql),
        "catalogObjects": list(dict.fromkeys(_SQL_CATALOG_SOURCE.findall(sql))),
        "location": location,
        "sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest(),
        "sql": sql[:_MAX_QUERY_CHARACTERS],
        "truncated": len(sql) > _MAX_QUERY_CHARACTERS,
    }


class _QueryRegistry:
    def __init__(self) -> None:
        # The same gateway and SQL modules supply many references. Keep the
        # parsed source local to this build, never across application snapshots.
        self._tree = lru_cache(maxsize=_MAX_QUERIES)(_module_tree)
        self.records: dict[str, dict[str, Any]] = {}
        self.characters = 0
        self.truncated = False

    def register(self, name: str, sql: str, *, subject: object) -> str | None:
        module = _imported_symbol_module(subject, name, self._tree)
        query_id = f"sql:{module.__name__ if module else 'unknown'}:{name}"
        if query_id in self.records:
            return query_id
        remaining = _MAX_TOTAL_QUERY_CHARACTERS - self.characters
        if len(self.records) >= _MAX_QUERIES or remaining <= 0:
            self.truncated = True
            return None
        location = _assignment_location(module, name, self._tree)
        candidate = _query_record(query_id, name, sql, location)
        if len(candidate["sql"]) > remaining:
            candidate["sql"] = candidate["sql"][:remaining]
            candidate["truncated"] = True
            self.truncated = True
        self.records[query_id] = candidate
        self.characters += len(candidate["sql"])
        return query_id


def _query_references(
    node: ast.Call,
    *,
    subject: object,
    registry: _QueryRegistry,
) -> list[str]:
    globals_by_name = getattr(inspect.unwrap(subject), "__globals__", {})
    references: list[str] = []
    argument_nodes = [*node.args, *(keyword.value for keyword in node.keywords)]

    class QueryNameCollector(ast.NodeVisitor):
        def __init__(self) -> None:
            self.names: list[ast.Name] = []

        def visit_Name(self, candidate: ast.Name) -> None:  # noqa: N802
            self.names.append(candidate)

        def visit_Call(self, candidate: ast.Call) -> None:  # noqa: N802
            # Nested calls are emitted separately by the shared direct-call collector.
            return

    collector = QueryNameCollector()
    for argument in argument_nodes:
        collector.visit(argument)
    names = sorted(
        collector.names,
        key=lambda candidate: (candidate.lineno, candidate.col_offset),
    )
    for candidate in names:
        value = globals_by_name.get(candidate.id)
        if not candidate.id.endswith("_QUERY") or not isinstance(value, str):
            continue
        query_id = registry.register(candidate.id, value, subject=subject)
        if query_id and query_id not in references:
            references.append(query_id)
    return references


def _literal_sql(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            for value in node.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        )
    return ""


def _sql_literal_expressions(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.IfExp):
        return [
            *_sql_literal_expressions(node.body),
            *_sql_literal_expressions(node.orelse),
        ]
    return [node] if _literal_sql(node).strip() else []


def _inline_statements(
    callable_id: str, tree: ast.Module | None, *, source_start_line: int | None,
) -> list[dict[str, Any]]:
    if tree is None:
        return []
    statements: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        # Validation messages such as "Select one ..." are not SQL arguments.
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in _SQL_CALLS:
            continue
        for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
            for variant, expression_node in enumerate(_sql_literal_expressions(argument)):
                literal = _literal_sql(expression_node).strip()
                statement = _sql_statement(literal) if literal else ""
                if statement not in _SQL_STATEMENTS:
                    continue
                expression = ast.unparse(expression_node)
                statements.append(
                    {
                        "id": f"inline:{callable_id}:{node.lineno}:{node.col_offset}:{variant}",
                        "statement": statement,
                        "expression": expression[:_MAX_INLINE_EXPRESSION_CHARACTERS],
                        "readOnly": statement in _READ_ONLY_STATEMENTS,
                        "line": source_start_line + node.lineno - 1
                        if source_start_line is not None
                        else None,
                        "truncated": len(expression) > _MAX_INLINE_EXPRESSION_CHARACTERS,
                    }
                )
                if len(statements) >= _MAX_INLINE_STATEMENTS:
                    return statements
    statements.sort(key=lambda item: item["line"] or 0)
    return statements


def _called_kind(subject: object) -> str | None:
    name = getattr(subject, "__name__", "")
    if name.startswith("_") and not inspect.isclass(subject):
        return "helper"
    return None


def build_developer_database_document(
    application: object, *, analysis: SourceAnalysis | None = None,
) -> dict[str, Any]:
    """Describe the installed PostgreSQL contract and implementation from source."""

    registry = SourceRegistry(
        SourceInspectionLimits(
            object_limit=240,
            source_limit=128_000,
            total_source_limit=2_048_000,
        ),
        analysis=analysis,
    )
    query_registry = _QueryRegistry()
    contract_id = registry.register(DatabaseAdapter, kind="gateway-contract")
    implementation_id = registry.register(PostgresAdapter, kind="gateway-implementation")
    operations: list[dict[str, Any]] = []
    queued: list[tuple[object, int]] = []

    for name, contract_method, implementation in _contract_methods():
        if implementation is None or not is_first_party(implementation):
            continue
        contract_method_id = registry.register(contract_method, kind="gateway-contract")
        implementation_method_id = registry.register(
            implementation,
            kind="gateway-operation",
        )
        if contract_method_id is None or implementation_method_id is None:
            continue
        queued.append((implementation, 0))
        operations.append(
            {
                "id": name,
                "name": name,
                "contractObjectId": contract_method_id,
                "implementationObjectId": implementation_method_id,
                "parameters": _contract_parameters(contract_method),
                "returnAnnotation": _return_annotation(contract_method),
            }
        )

    callables: list[dict[str, Any]] = []
    callable_by_id: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    callable_graph_truncated = False
    while queued:
        callable_subject, depth = queued.pop(0)
        callable_id = python_object_id(callable_subject)
        if callable_id in seen:
            continue
        if len(callables) >= _MAX_CALLABLES or depth > _MAX_CALL_DEPTH:
            callable_graph_truncated = True
            continue
        seen.add(callable_id)
        registered_id = registry.register(
            callable_subject,
            kind=_called_kind(callable_subject),
        )
        if registered_id is None:
            callable_graph_truncated = True
            continue
        metadata = registry.get(registered_id)
        resolved: dict[str, object] = {}

        def resolve(node: ast.AST) -> tuple[object | None, str]:
            called, resolution = _resolve_callable(
                node,
                callable_subject=callable_subject,
            )
            if called is not None and is_first_party(called):
                resolved[python_object_id(called)] = called
            return called, resolution

        calls, calls_truncated = inspect_direct_calls(
            callable_subject,
            source_start_line=metadata["location"]["sourceStartLine"],
            resolver=resolve,
            register=lambda subject: registry.register(
                subject,
                kind=_called_kind(subject),
            ),
            limit=_MAX_CALLS_PER_CALLABLE,
            decorate=lambda node: {
                "queryIds": _query_references(
                    node,
                    subject=callable_subject,
                    registry=query_registry,
                )
            },
            registry=registry,
        )
        for call in calls:
            called = resolved.get(call["objectId"])
            if called is None:
                continue
            if inspect.isfunction(called) or inspect.ismethod(called):
                # Show compiler source at the planning boundary. Recurse through
                # the live checks, execution and recovery that touch the target.
                if (
                    callable_subject is PostgresSession.plan_ddl
                    and inspect.getmodule(called) in _OFFLINE_PLANNERS
                ):
                    call["sourceOnly"] = True
                    continue
                queued.append((called, depth + 1))
        record = {
            "objectId": registered_id,
            "depth": depth,
            "calls": calls,
            "queryIds": list(
                dict.fromkeys(
                    query_id
                    for call in calls
                    for query_id in call.get("queryIds", [])
                )
            ),
            "inlineStatements": _inline_statements(
                registered_id, registry.source_tree(callable_subject),
                source_start_line=metadata["location"]["sourceStartLine"],
            ),
            "truncated": {"calls": calls_truncated},
        }
        callables.append(record)
        callable_by_id[registered_id] = record

    query_by_id = query_registry.records

    def implementation_digest(root_id: str) -> str:
        queued_ids = [root_id]
        visited_ids: set[str] = set()
        materials: list[str] = []
        while queued_ids:
            object_id = queued_ids.pop(0)
            if object_id in visited_ids:
                continue
            visited_ids.add(object_id)
            metadata = registry.get(object_id)
            if metadata is not None:
                materials.append(metadata["source"]["sha256"])
            callable_record = callable_by_id.get(object_id)
            if callable_record is None:
                continue
            for query_id in callable_record["queryIds"]:
                query = query_by_id.get(query_id)
                if query is not None:
                    materials.append(query["sha256"])
            queued_ids.extend(call["objectId"] for call in callable_record["calls"])
        return hashlib.sha256("|".join(materials).encode("utf-8")).hexdigest()

    for operation in operations:
        operation["implementationDigest"] = implementation_digest(
            operation["implementationObjectId"]
        )

    all_inline_statements = [
        statement
        for callable_record in callables
        for statement in callable_record["inlineStatements"]
    ]
    query_records = list(query_registry.records.values())
    return {
        "schemaVersion": 1,
        "analysis": {
            "kind": "bounded-python-source",
            "generation": "application-startup",
            "callGraph": "recursive-first-party-calls",
            "queryDiscovery": "referenced-static-query-constants",
            "serviceBinding": "registered-provider",
            "callableLimit": _MAX_CALLABLES,
            "callDepthLimit": _MAX_CALL_DEPTH,
            "callLimitPerCallable": _MAX_CALLS_PER_CALLABLE,
            "queryLimit": _MAX_QUERIES,
            "querySourceLimit": _MAX_QUERY_CHARACTERS,
            "totalQuerySourceLimit": _MAX_TOTAL_QUERY_CHARACTERS,
            **registry.analysis_limits(),
            "truncated": {
                "callables": callable_graph_truncated,
                "objects": registry.objects_truncated,
                "queries": query_registry.truncated,
                "source": any(
                    item["source"]["truncated"] for item in registry.objects
                ),
            },
            "syntaxHighlighting": "python-tokenize",
        },
        "gateway": {
            "serviceName": "backends",
            "contractObjectId": contract_id,
            "implementationObjectId": implementation_id,
        },
        "operations": operations,
        "callables": callables,
        "queries": query_records,
        "inlineStatements": all_inline_statements,
        "objects": registry.objects,
    }
