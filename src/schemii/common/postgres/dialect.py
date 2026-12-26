"""Credential-free PostgreSQL design, catalog and SQL operations."""

from collections.abc import Iterable

from schemii.common.backends.analysis import (
    QueryAnalysis,
    RoutineDefinition,
    TriggerDefinition,
    TypeDefinition,
)

from . import codec
from .analytics import Analytics
from .console import execution
from .ddl.checks import equivalent_check_expressions
from .ddl.compiler import compare_ddl, matches_legacy_target
from .ddl.type_changes import classify_type_change
from .designs import Designs
from .gateway import quote_identifier
from .query_analysis import analyze_query_definition, referenced_relations
from .query_plans import build_explain_sql, query_authorities
from .routine_analysis import analyze_routine_definition
from .trigger_analysis import analyze_trigger_definition
from .type_analysis import analyze_type_definition


class PostgresDialect(Analytics, Designs):
    engine = "postgresql"
    version = 1
    supports_analyze = True
    load_schema = staticmethod(codec.load_schema)
    dump_schema = staticmethod(codec.dump_schema)
    schema_document = staticmethod(codec.schema_document)
    relation_document = staticmethod(codec.relation_document)
    quote_identifier = staticmethod(quote_identifier)
    referenced_relations = staticmethod(referenced_relations)
    assess_type_change = staticmethod(classify_type_change)
    equivalent_checks = staticmethod(equivalent_check_expressions)
    compare_ddl = staticmethod(compare_ddl)
    matches_legacy_target = staticmethod(matches_legacy_target)

    query_authorities = staticmethod(query_authorities)
    build_explain_sql = staticmethod(build_explain_sql)
    validate_read_only = staticmethod(execution.validate_read_only_statements)
    validate_transaction = staticmethod(execution.validate_transaction_statements)
    split_script = staticmethod(execution.split_script)
    transaction_control = staticmethod(execution.transaction_control)
    transaction_action = staticmethod(execution.transaction_action)
    transaction_actions = staticmethod(execution.transaction_actions)
    transaction_sql = staticmethod(execution.transaction_sql)
    plan_sample = staticmethod(execution.plan_sample)
    validate_bulk = staticmethod(execution.validate_bulk)
    valid_copy = staticmethod(execution.valid_copy)
    copy_can_write = staticmethod(execution.copy_can_write)
    build_raw_explain_sql = staticmethod(execution.build_raw_explain_sql)

    @staticmethod
    def paginate(query: str, limit: int, offset: int) -> str:
        if any(type(value) is not int or value < 0 for value in (limit, offset)):
            raise ValueError("Invalid pagination bounds")
        return f"{query.rstrip().removesuffix(';')} OFFSET {offset} LIMIT {limit}"

    @staticmethod
    def analyze_definition(
        kind: str,
        source: str,
        *,
        namespace: str = "desired",
        relations: Iterable[dict[str, object]] = (),
    ) -> QueryAnalysis | TypeDefinition | RoutineDefinition | TriggerDefinition:
        if kind == "query":
            return QueryAnalysis.model_validate(
                analyze_query_definition(source, relations, current_namespace=namespace)
            )
        if kind == "routine":
            return analyze_routine_definition(source)
        if kind == "trigger":
            return analyze_trigger_definition(source)
        if kind == "type":
            return analyze_type_definition(source)
        raise ValueError("Unknown PostgreSQL definition kind")
