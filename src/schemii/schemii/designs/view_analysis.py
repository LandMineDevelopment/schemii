"""Schemii-specific enrichment for source-derived view query analysis."""

from __future__ import annotations

from schemii.common.backends.analysis import QueryAnalysis, QueryDefinitionError
from schemii.common.backends.design import SchemiiDesignContent
from schemii.common.backends.registry import analysis_dialect

from .models import (
    DesignViewAnalysis,
    DesignViewAnalysisRequest,
)


def query_relations(
    content: SchemiiDesignContent, *, namespace: str = "desired", exclude: str | None = None,
) -> list[dict[str, object]]:
    relations: list[dict[str, object]] = [
        {
            "namespace": namespace,
            "name": table.name,
            "kind": "table",
            "columns": [
                {"name": column.name, "data_type": column.data_type}
                for column in table.columns
            ],
        }
        for table in content.tables
    ]
    relations.extend(
        {
            "namespace": namespace,
            "name": view.name,
            "kind": view.kind,
            "columns": [],
        }
        for view in content.views
        if view.id != exclude
    )
    return relations


def analyze_design_view(
    content: SchemiiDesignContent,
    request: DesignViewAnalysisRequest,
    *, namespace: str = "desired",
) -> DesignViewAnalysis:
    """Analyze a draft against the current design without persisting derived data."""

    dialect = analysis_dialect({})
    query = dialect.analyze_definition(
        "query",
        request.definition,
        namespace=namespace,
        relations=query_relations(content, namespace=namespace, exclude=request.view_id),
    )
    if not isinstance(query, QueryAnalysis):
        raise TypeError("Expected query analysis")
    analysis = query.model_dump()
    consumers = []
    for view in content.views:
        if view.id == request.view_id:
            continue
        try:
            references = dialect.referenced_relations(
                view.definition,
                current_namespace=namespace,
            )
        except QueryDefinitionError:
            continue
        if (namespace, request.name) in references:
            consumers.append({"id": view.id, "name": view.name, "kind": view.kind})
    if (namespace, request.name) in {(source.namespace, source.name) for source in query.sources}:
        analysis["warnings"] = sorted({*analysis["warnings"], "recursive_reference"})
        analysis["status"] = "partial"
    analysis["consumers"] = consumers
    return DesignViewAnalysis.model_validate(analysis)
