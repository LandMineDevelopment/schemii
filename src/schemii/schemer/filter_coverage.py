"""Dashboard controls and safe, per-tile evidence from the compiled query."""

from typing import Literal

from pydantic import Field

from schemii.schemoo.models import (
    Contract,
    ExploreState,
    Identifier,
    ModelScope,
    ScopeAlternative,
    ScopeSelection,
)
from schemii.schemoo.query import GeneratedQuery

from .dashboard_validation import dashboard_scope, selected_option


class PromptCoverage(Contract):
    scope_id: Identifier
    requirement: Literal["required", "optional"]
    applied: bool
    applied_input_ids: list[Identifier] = Field(max_length=16)
    unused_input_ids: list[Identifier] = Field(max_length=16)


class FilterCoverage(Contract):
    policy_applied: bool
    prompts: list[PromptCoverage] = Field(max_length=20)


def viewer_scopes(model, dashboard, catalog):
    """New model revisions are unpublished until the author updates the dashboard."""
    if model.revision != dashboard.model_revision:
        return []
    return dashboard_prompts(model.definition, dashboard, catalog)


def dashboard_prompts(definition, dashboard, catalog):
    """Controls a viewer can answer if this definition is used for the dashboard."""
    columns = {
        table["name"]: {c["name"] for c in table["columns"]}
        for table in catalog.document["tables"]
    }
    sources = {node.id: node.table for node in definition.nodes if not node.derivation}

    def readable_domain(domain):
        if domain is None:
            return True
        # Like domain_query, resolve aliases before considering any saved table hint.
        table = (
            sources.get(domain.nodeId) if domain.nodeId is not None else domain.table
        )
        fields = columns.get(table, ())
        return domain.column in fields and (
            not domain.labelColumn or domain.labelColumn in fields
        )

    def readable_rule(condition):
        fields = columns.get(sources.get(condition.table), ())
        return (
            condition.column in fields
            and (not condition.compareColumn or condition.compareColumn in fields)
            and readable_domain(condition.domain)
        )

    def available(option):
        return all(readable_rule(c) for c in option.conditions) and all(
            readable_domain(item.domain) for item in option.inputs
        )

    # Dropping individual alternatives could silently change the default.
    return [
        scope
        for scope in definition.scopes
        if dashboard_scope(scope, dashboard.optional_filters)
        and all(available(option) for option in scope.alternatives)
    ]


def public_inputs(option: ScopeAlternative) -> set[str]:
    bound = {condition.parameterId for condition in option.conditions}
    return {item.id for item in option.inputs if item.id in bound}


def filter_coverage(
    plan: GeneratedQuery,
    explore: ExploreState,
    prompts: list[ModelScope],
    forced: set[str],
) -> FilterCoverage:
    """Disclose only the same controls as the dashboard's current projection."""
    coverage = []
    optional = set()
    for scope in prompts:
        choice = explore.selections.get(scope.id) or ScopeSelection()
        required = scope.requirement == "required" or scope.id in forced
        if not required and not choice.active:
            continue
        if not required:
            optional.add(scope.id)
        # Compilation has already validated the choice, even on a pruned path.
        option = selected_option(scope, choice)
        assert option is not None
        public = public_inputs(option)
        applied, unused = [], []
        for item in option.inputs:
            if item.id not in public:
                continue
            if (scope.id, item.id) in plan.scope_inputs:
                applied.append(item.id)
            elif choice.values.get(item.id) not in (None, "", []):
                unused.append(item.id)
        coverage.append(
            PromptCoverage(
                scope_id=scope.id,
                requirement="required" if required else "optional",
                applied=scope.id in plan.effective_scopes,
                applied_input_ids=applied,
                unused_input_ids=unused,
            )
        )

    # Every saved report filter emits a row or existence predicate. Hidden
    # scopes (including unexposed measure requirements) contribute one bit.
    return FilterCoverage(
        policy_applied=bool(explore.reportFilters or plan.effective_scopes - optional),
        prompts=coverage,
    )
