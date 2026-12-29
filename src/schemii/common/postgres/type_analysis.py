"""PostgreSQL type families, equality and data definition analysis."""

from __future__ import annotations

import re

from pglast import ast, parse_sql
from pglast.enums import ConstrType
from pglast.parser import ParseError
from pglast.stream import RawStream

from schemii.common.backends.analysis import (
    DomainCheckDefinition,
    TypeDefinition,
    TypeDefinitionError,
)
from schemii.common.backends.schema import TypeFamily


_NUMERIC = {"smallint", "integer", "bigint", "numeric", "real", "double precision"}
_ALIASES = {
    "int2": "smallint",
    "int4": "integer",
    "int": "integer",
    "int8": "bigint",
    "decimal": "numeric",
    "float4": "real",
    "float8": "double precision",
    "varchar": "character varying",
    "bool": "boolean",
    "timestamp": "timestamp without time zone",
    "timestamptz": "timestamp with time zone",
    "time": "time without time zone",
    "timetz": "time with time zone",
}
_EQUALITY = _NUMERIC | {
    "text",
    "character varying",
    "character",
    "boolean",
    "uuid",
    "date",
    "timestamp without time zone",
    "timestamp with time zone",
    "time without time zone",
    "time with time zone",
    "interval",
    "bytea",
    "jsonb",
    "inet",
    "cidr",
    "macaddr",
    "macaddr8",
    "bit",
    "bit varying",
    "money",
    "oid",
}


def normalized_type(value: str | None) -> str:
    value = re.sub(r"\s+", " ", (value or "").strip().lower())
    value = re.sub(r"\(\s*\d+(?:\s*,\s*\d+)?\s*\)", "", value).strip()
    return _ALIASES.get(value, value)


def comparison_group(kind: str | None) -> str:
    value = normalized_type(kind)
    if value in _NUMERIC:
        return "numeric"
    if value == "character varying":
        return "text"
    return value if value in _EQUALITY else ""


def comparable_types(left: str | None, right: str | None) -> bool:
    group = comparison_group(left)
    return bool(group) and group == comparison_group(right)


_FAMILIES: dict[str, TypeFamily] = {
    "bigint": "integer",
    "integer": "integer",
    "smallint": "integer",
    "numeric": "numeric",
    "real": "float",
    "double precision": "float",
    "text": "text",
    "character varying": "text",
    "character": "text",
    "char": "text",
    "bpchar": "text",
    "name": "text",
    "boolean": "boolean",
    "bytea": "binary",
    "uuid": "uuid",
    "json": "json",
    "jsonb": "json",
    "date": "date",
    "daterange": "date_range",
    "timestamp with time zone": "timestamp",
    "timestamp without time zone": "timestamp",
    "time with time zone": "time",
    "time without time zone": "time",
}


def type_family(declaration: str) -> TypeFamily:
    """Project format_type output while preserving the original declaration."""
    name = normalized_type(declaration)
    if not name or name == "unknown":
        return "unknown"
    if name.endswith("[]"):
        return "array"
    if name == "interval" or name.startswith("interval "):
        return "interval"
    # PostgreSQL also accepts a negative scale for NUMERIC.
    if re.fullmatch(r"numeric\(\d+,\s*-\d+\)", name):
        return "numeric"
    return _FAMILIES.get(name, "other")


def _render(node: object) -> str:
    return RawStream()(node).strip()


def _name(parts: tuple[ast.String, ...], *, category: str) -> str:
    if len(parts) != 1 or not parts[0].sval:
        raise TypeDefinitionError(
            f"Omit the schema from the {category}; the workspace target supplies it",
            code="target_independent_name_required",
        )
    return parts[0].sval


def _collation(statement: ast.CreateDomainStmt) -> str | None:
    clause = statement.collClause
    if clause is None:
        return None
    parts = tuple(clause.collname or ())
    if len(parts) > 1 and parts[0].sval != "pg_catalog":
        raise TypeDefinitionError(
            "Omit the schema from a domain collation unless it is pg_catalog",
            code="target_independent_collation_required",
        )
    rendered = _render(clause)
    return rendered.removeprefix("COLLATE ").strip()


def _domain_definition(statement: ast.CreateDomainStmt) -> TypeDefinition:
    name = _name(tuple(statement.domainname), category="domain name")
    type_parts = tuple(statement.typeName.names or ())
    if not type_parts:
        raise TypeDefinitionError(
            "The domain base type could not be derived",
            code="base_type_required",
        )

    defaults: list[str] = []
    nullability: list[ConstrType] = []
    checks: list[DomainCheckDefinition] = []
    for constraint in statement.constraints or ():
        if constraint.contype == ConstrType.CONSTR_DEFAULT:
            if constraint.raw_expr is None:
                raise TypeDefinitionError(
                    "The domain default expression could not be derived",
                    code="default_expression_required",
                )
            defaults.append(_render(constraint.raw_expr))
        elif constraint.contype in {
            ConstrType.CONSTR_NULL,
            ConstrType.CONSTR_NOTNULL,
        }:
            nullability.append(constraint.contype)
        elif constraint.contype == ConstrType.CONSTR_CHECK:
            if constraint.raw_expr is None:
                raise TypeDefinitionError(
                    "The domain check expression could not be derived",
                    code="check_expression_required",
                )
            checks.append(
                DomainCheckDefinition(
                    name=constraint.conname,
                    expression=_render(constraint.raw_expr),
                )
            )
        else:
            raise TypeDefinitionError(
                "The domain contains an unsupported constraint",
                code="unsupported_domain_constraint",
            )
    if len(defaults) > 1:
        raise TypeDefinitionError(
            "A domain may declare only one default expression",
            code="duplicate_default",
        )
    if len(nullability) > 1:
        raise TypeDefinitionError(
            "A domain may declare NULL or NOT NULL only once",
            code="duplicate_nullability",
        )
    named_checks = [check.name for check in checks if check.name is not None]
    if len(named_checks) != len(set(named_checks)):
        raise TypeDefinitionError(
            "Named domain constraints must be unique",
            code="duplicate_constraint_name",
        )

    return TypeDefinition(
        name=name,
        kind="domain",
        enum_values=(),
        base_type=_render(statement.typeName),
        base_type_name=(type_parts[-1].sval if len(type_parts) == 1 else None),
        default_expression=defaults[0] if defaults else None,
        not_null=(nullability == [ConstrType.CONSTR_NOTNULL]),
        checks=tuple(checks),
        collation=_collation(statement),
    )


def parse_type_statement(definition: str) -> ast.CreateEnumStmt | ast.CreateDomainStmt:
    """Parse one target-independent enum or domain with PostgreSQL's grammar."""

    source = definition.strip()
    if not source:
        raise TypeDefinitionError(
            "Enter one CREATE TYPE AS ENUM or CREATE DOMAIN statement",
            code="definition_required",
        )
    try:
        statements = parse_sql(source)
    except ParseError as error:
        raise TypeDefinitionError(
            "The type definition is not valid PostgreSQL syntax",
            code="invalid_syntax",
        ) from error
    if len(statements) != 1:
        raise TypeDefinitionError(
            "A type definition must contain exactly one statement",
            code="multiple_statements",
        )
    statement = statements[0].stmt
    if isinstance(statement, (ast.CreateEnumStmt, ast.CreateDomainStmt)):
        return statement
    raise TypeDefinitionError(
        "The definition must be CREATE TYPE AS ENUM or CREATE DOMAIN",
        code="create_type_required",
    )


def analyze_type_definition(
    definition: str | ast.CreateEnumStmt | ast.CreateDomainStmt,
) -> TypeDefinition:
    statement = (
        parse_type_statement(definition) if isinstance(definition, str) else definition
    )
    if isinstance(statement, ast.CreateEnumStmt):
        name = _name(tuple(statement.typeName), category="type name")
        values = tuple(value.sval for value in statement.vals or ())
        if not values:
            raise TypeDefinitionError(
                "An enum must contain at least one value",
                code="enum_value_required",
            )
        if len(values) != len(set(values)):
            raise TypeDefinitionError(
                "Enum values must be unique",
                code="duplicate_enum_value",
            )
        if any(len(value.encode("utf-8")) > 63 for value in values):
            raise TypeDefinitionError(
                "Enum values must fit PostgreSQL's 63-byte label limit",
                code="enum_value_too_long",
            )
        return TypeDefinition(
            name=name,
            kind="enum",
            enum_values=values,
            base_type=None,
            base_type_name=None,
            default_expression=None,
            not_null=False,
            checks=(),
            collation=None,
        )
    return _domain_definition(statement)


def is_catalog_type(name: str) -> bool:
    """Common unqualified pg_catalog spellings left unexpanded by the parser."""
    return (
        name in _ALIASES
        or name in _FAMILIES
        or name in _EQUALITY
        or name
        in {"smallserial", "serial", "bigserial", "serial2", "serial4", "serial8"}
        or name
        in {
            "bit",
            "varbit",
            "tsvector",
            "tsquery",
            "xml",
            "jsonpath",
            "pg_lsn",
            "point",
            "line",
            "lseg",
            "box",
            "path",
            "polygon",
            "circle",
            "int4range",
            "int8range",
            "numrange",
            "tsrange",
            "tstzrange",
            "regclass",
            "regtype",
            "regproc",
            "regprocedure",
            "regnamespace",
        }
    )
