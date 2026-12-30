"""Compile dashboard tiles and their contributing rows from saved model rules.

Drill projections retain the original participating paths. Added detail branches
are LEFT joins; they cannot activate previously inactive conditional scopes or
change a required scope's correlation. Inline tiles warn about repetition.
Saved measures require a proof that each fact still contributes at most once.
"""

from copy import deepcopy
from functools import cached_property

from sqlglot import exp

from schemii.common.api.errors import ApiProblem
from schemii.schemoo.measure_queries import lower_measure
from schemii.schemoo.models import ExploreState
from schemii.schemoo.service import QueryPlanner, document, load_model, model_catalog
from schemii.schemoo.query import bind, validate_scalar
from .dashboard_models import DRILL_LIMIT, KPI_GUIDANCE
from .dashboard_validation import tile_selections
from .filter_coverage import filter_coverage, viewer_scopes
from .models import ReportQuery
from .pivot_plan import plan_pivot, render_pivot
from .tile_measures import drill_components, measure_fields
from .time_analysis import bucket_expression, bucket_value, compile_time_analysis, source_type, time_source


def _problem(message):
    raise ApiProblem(422, "invalid_tile_drill", message)


def _key(field):
    return field.table, field.column


def _pivot_dimensions(tile, scope):
    """Only the selected grain changes. Both axes still participate in the query."""
    if scope == "cell":
        return tile.dimensions
    options = tile.pivot
    for total in options.totals():
        if total.scope == scope and total.enabled:
            axes = dict(zip(options.row_keys + options.column_keys, tile.dimensions, strict=True))
            return [axes[key] for key in total.keys]
    _problem("Choose a pivot cell or an enabled total.")


class DashboardPlanning:
    """One lazy model/catalog projection, owned only by a dashboard request.

    Managed privileges stay uncached across requests. Execution and delivery
    retain their independent current-authority checks through report services.
    """

    def __init__(self, services, owner, dashboard, *, fresh=True):
        self.services, self.owner, self.dashboard = services, owner, dashboard
        self.fresh = fresh
        self.model = self.catalog = self.catalog_error = None
        self.rendered = {}

    @cached_property
    def planner(self):
        model = self.load_model()
        return QueryPlanner(self.model_catalog(), model.definition, model.catalog_fingerprint,
                            model_revision=model.revision if self.dashboard.has_named_measures else None)

    @cached_property
    def prompts(self):
        model = self.load_model()
        if not model.definition.scopes:
            return []
        return viewer_scopes(model, self.dashboard, self.model_catalog())

    def load_model(self):
        if self.model is None:
            self.model = load_model(self.services, self.owner, self.dashboard.model_id,
                                    self.dashboard.model_revision)
        return self.model

    def model_catalog(self):
        if self.catalog_error is not None:
            raise self.catalog_error
        if self.catalog is None:
            try:
                readable = self.dashboard.has_named_measures or self.dashboard.has_comparisons
                catalog = model_catalog(self.services, self.owner, self.load_model(),
                                        fresh=self.fresh or readable, require_readable=readable)
                if readable:
                    self.check_current()
                self.catalog = catalog
            except ApiProblem as error:
                # A shared projection failure belongs to each affected tile;
                # keep the bounded partial-error behavior without reacquisition.
                if error.status_code == 422:
                    self.catalog_error = error
                raise
        return self.catalog

    def check_current(self):
        if self.model is None:
            return
        # load_model reauthorizes the report's pinned binding, including its
        # resource and generation, before we reuse this compiled projection.
        current = load_model(self.services, self.owner, self.dashboard.model_id,
                             self.dashboard.model_revision)
        def identity(model):
            return model.connection_id, model.connection_owner_id, model.database, model.namespace

        if identity(current) != identity(self.model):
            raise ApiProblem(409, "model_source_changed", "The model's source changed. Reload the report.")


def tile_report_query(dashboard, tile, selections=None):
    fields = tile.detail_fields if tile.kind == "detail" else [*tile.dimensions, *tile.measures]
    return ReportQuery(model_id=dashboard.model_id, expected_revision=dashboard.model_revision,
                       explore=ExploreState(fields=fields, measure=tile.measure,
                                            selections=dashboard.selections if selections is None else selections,
                                            reportFilters=tile.report_filters, limit=tile.limit))


def plan_tile_output(planner, tile, explore, *, bounded):
    if tile.kind == "pivot":
        return plan_pivot(planner, tile, explore, bounded=bounded)
    plan = planner.plan(explore, bounded=bounded)
    if tile.kind == "kpi":
        # The compiler knows the aggregate grain before calculation and paging.
        if not plan.scalar:
            raise ApiProblem(422, "invalid_kpi", f"{tile.title}: {KPI_GUIDANCE}")
        plan.metadata["scalar"] = True
    return plan


def plan_drill_fields(planner, explore, original, sources):
    if len(sources) > 64:
        _problem(DRILL_LIMIT)
    raw_fields = [field.model_copy(update={"aggregate": "none"}) for field in sources]
    # Reuse the exact lowering of the displayed selection. This preserves the
    # fact alias, forced scope activation and original aggregate participation.
    if original.named_measure:
        query = document(explore)
        lower_measure(query, original.named_measure)
        # A relative date prompt must keep the value resolved by the aggregate,
        # even when the second compilation crosses UTC midnight.
        for key, values in original.metadata["parameterValues"].items():
            query["selections"].setdefault(key, {})["values"] = values
        participation = query.pop("fields")
        raw = ExploreState(fields=raw_fields, **query)
    else:
        participation = [document(field) for field in explore.fields]
        raw = explore.model_copy(update={"fields": raw_fields})
    outer = original.metadata["outerNodes"]
    plan = planner.plan(raw, bounded=False, participation_fields=participation, scope_outer_nodes=outer)
    if original.named_measure:
        # Keep one row per contributing fact without projecting even one key
        # component or collapsing equal values with DISTINCT.
        parents = planner.preview.paths_from(raw.root)
        for node in set(plan.metadata["outerNodes"]) - set(outer):
            _, edge = parents[node]
            if node not in planner.preview.model.edges[edge].unique:
                _problem("Choose detail fields that cannot repeat a contributing fact.")
    return plan


def _ordered(plan, fields, catalog, definition, page_size):
    # Short nested aliases prevent truncation collisions. Keep complete labels
    # in the response, independent of the order and identifier rules in use.
    sql = plan.select
    labels = [output.alias_or_name for output in sql.expressions]
    aliases = [f"output_{index + 1}" for index in range(len(labels))]
    for output, alias in zip(sql.expressions, aliases):
        output.set("alias", exp.to_identifier(alias, quoted=True))
    columns = [exp.column(alias, table="page_rows", quoted=True) for alias in aliases]
    order = []
    for i, column in enumerate(columns):
        kind = "numeric"
        if i < len(fields):
            field = fields[i]
            _, kind = source_type(catalog, definition, field.table, field.column, field.aggregate)
        value = plan.dialect.ordered_value(column, kind)
        order.append(exp.Ordered(this=value, nulls_first=False))
    # A single retained execution supplies every forward-only page.
    plan.select = exp.select(*columns).from_(sql.subquery("page_rows", copy=False), copy=False)
    plan.select.order_by(*order, copy=False)
    plan.metadata.update(rowLimit=page_size, outputLabels=labels)
    if "pivotScope" in plan.metadata:
        # The selected axes can add binds beyond the saved pivot's budget.
        return render_pivot(plan)
    return plan.render()


def tile_plan(services, owner, dashboard, tile_id, *, selections=None, selection=None, fresh=False,
              planning=None):
    """Return (saved model, unbounded SQL plan) for one retained execution.

    Composite selections also require a componentIndex from the approved plan.
    No SQL, root overrides, filter operators or arbitrary fields are accepted.
    """
    tile = next((item for item in dashboard.tiles if item.id == tile_id), None)
    if tile is None:
        raise ApiProblem(404, "tile_not_found", "This dashboard tile no longer exists.")
    query = tile_report_query(dashboard, tile, selections)
    if planning is not None and (planning.services is not services or planning.owner != owner
                                 or planning.dashboard is not dashboard):
        raise ValueError("Dashboard planning must belong to this request")
    reuse = selection is None and planning is not None and len(dashboard.tiles) > 1
    planning = planning or DashboardPlanning(services, owner, dashboard, fresh=fresh)
    model = planning.load_model()
    if not tile.measure:
        query.explore.root = model.definition.root
    query.explore.selections = tile_selections(
        model.definition, dashboard.optional_filters, query.explore.selections, tile)
    catalog, planner = planning.model_catalog(), planning.planner
    time_analysis = tile.time_analysis
    # The dashboard owns one validated definition and one fresh projection.
    # Cache only exact duplicate requests, including typed input values.
    if reuse:
        request_key = (query.explore.model_dump_json(), len(tile.dimensions), tile.kind, bool(tile.comparison),
                       tuple(_key(field) for field in tile.detail_fields),
                       time_analysis.model_dump_json() if time_analysis else None,
                       tile.pivot.model_dump_json() if tile.pivot else None)
        if request_key in planning.rendered:
            return model, deepcopy(planning.rendered[request_key])
    original = plan_tile_output(planner, tile, query.explore, bounded=False)
    forced = set(original.named_measure.fact["requiredScopeIds"]) if original.named_measure else set()
    measures = measure_fields(original, tile, catalog, model.definition)
    sources = tile.drill_sources(measures) if tile.kind != "detail" and tile.detail_fields else []
    drill_available = 0 < len(sources) <= 64
    if selection is not None and not drill_available:
        _problem(DRILL_LIMIT if sources else "Choose drill-through detail columns in the tile editor first.")
    components = drill_components(original.named_measure, grouped=bool(tile.dimensions)) if drill_available else []
    time_kind = time_source(tile, catalog, model.definition, original.named_measure)
    if selection is None:
        original.metadata["drillAvailable"] = drill_available
        if components:
            original.metadata["drillComponents"] = [item.describe(i) for i, item in enumerate(components)]
        if time_kind is not None:
            compile_time_analysis(tile, original, time_kind)
        original.metadata["filterCoverage"] = document(
            filter_coverage(original, query.explore, planning.prompts, forced))
        if tile.kind == "pivot":
            rendered = render_pivot(original)
        else:
            # Composite outputs are numeric regardless of their individual inputs.
            fields = query.explore.fields
            if original.named_measure and not original.named_measure.calculations:
                fields = [*fields, *measures]
            rendered = _ordered(original, fields, catalog, model.definition, tile.limit)
        if reuse and len(planning.rendered) < len(dashboard.tiles):
            planning.rendered[request_key] = deepcopy(rendered)
        return model, rendered

    if hasattr(selection, "model_dump"):
        selection = selection.model_dump(mode="json", by_alias=True)
    keys = {"dimensions", "measureIndex"}
    if components:
        keys.add("componentIndex")
    if tile.kind == "pivot":
        keys.add("pivotScope")
    if not isinstance(selection, dict) or set(selection) != keys:
        if components:
            _problem("Select the displayed dimensions, measure and a contributing component.")
        if tile.kind == "pivot":
            _problem("Select the pivot scope, its dimensions and the saved measure.")
        _problem("Select the dimensions and measure of a tile result.")
    measure_index = selection["measureIndex"]
    if type(measure_index) is not int or not 0 <= measure_index < tile.measure_count:
        _problem("The selected measure does not belong to this tile.")
    total = False
    if components:
        index = selection["componentIndex"]
        if type(index) is not int or not 0 <= index < len(components):
            _problem("Choose a contributing measure from this calculation.")
        measure, total = components[index].field, components[index].total
        sources = tile.drill_sources([measure])
    else:
        measure = measures[measure_index]
    fields = tile.dimensions
    if tile.kind == "pivot":
        fields = _pivot_dimensions(tile, selection["pivotScope"])
    values = selection["dimensions"]
    if not isinstance(values, list) or len(values) != len(fields):
        _problem("Supply exactly the dimensions displayed by this tile.")
    selected = {}
    dimensions = {_key(field) for field in fields}
    for field, item in zip(fields, values):
        if not isinstance(item, dict) or set(item) != {"table", "column", "value"}:
            _problem("A dimension selection needs its table, column and value.")
        key = item["table"], item["column"]
        if not all(isinstance(part, str) for part in key) or key in selected or key not in dimensions:
            _problem("The selected dimensions do not match this tile.")
        if tile.kind == "pivot" and key != _key(field):
            _problem("Select dimensions in displayed order, row levels before column levels.")
        value = item["value"]
        if value is not None:
            try:
                validate_scalar(value)
            except ValueError:
                _problem("Select one scalar value for each dimension.")
        selected[key] = value
    # The total still uses the original participating paths and filters. Only
    # the equality predicates for the clicked group's dimension values go away.
    if total:
        selected.clear()
    plan = plan_drill_fields(planner, query.explore, original, sources)
    statement = plan.select
    labels = {_key(field): output.alias for field, output in zip(sources, statement.expressions)}
    # The contributor relation is another nesting boundary: display labels may
    # exceed the identifier limit or collide after truncation.
    # Keep them as presentation metadata and reference compact SQL aliases.
    aliases = {_key(field): f"field_{index + 1}" for index, field in enumerate(sources)}
    statement.set("expressions", [
        output.this.as_(aliases[_key(field)], quoted=True)
        for field, output in zip(sources, statement.expressions)
    ])

    def column(key):
        return exp.column(aliases[key], table="contributors", quoted=True)

    conditions: list[exp.Expression] = []
    for key, value in selected.items():
        if time_analysis and time_kind is not None and key == (time_analysis.table, time_analysis.column):
            expression = bucket_expression(plan.dialect, column(key), time_analysis, time_kind)
            conditions.append(expression.eq(bucket_value(plan, time_analysis, value)))
        elif value is None:
            conditions.append(exp.Is(this=column(key), expression=exp.Null()))
        else:
            conditions.append(column(key).eq(bind(plan.parameters, value)))
    # SQL aggregates ignore NULL inputs, including count(column) and DISTINCT.
    # MIN/MAX drill shows all inputs used to compute the extremum, not just ties.
    conditions.append(exp.Not(this=exp.Is(this=column(_key(measure)), expression=exp.Null())))
    plan.select = exp.select(*(column(_key(field)).as_(labels[_key(field)], quoted=True)
                             for field in tile.detail_fields)).from_(statement.subquery("contributors")).where(*conditions)
    warnings = plan.metadata["warnings"]
    if not tile.measure and set(plan.metadata["outerNodes"]) - set(original.metadata["outerNodes"]):
        warnings.append("Related detail branches can repeat a contributing row. Detail row counts are not the chart measure.")
    if measure.aggregate == "count_distinct":
        warnings.append("These are raw contributing rows; repeated values count once in COUNT DISTINCT.")
    grain = "Raw rows contributing to the selected measure"
    if tile.kind == "pivot":
        scope = selection["pivotScope"]
        plan.metadata["pivotScope"] = scope
        label = {
            "cell": "cell", "row": "row total", "column": "column total", "grand": "grand total",
            "rowSubtotal": "row subtotal", "columnSubtotal": "column subtotal",
            "groupSubtotal": "group subtotal", "rowSubtotalTotal": "row group total",
            "columnSubtotalTotal": "column group total",
        }[scope]
        grain = "Raw rows contributing to the pivot " + label
    if components:
        grain = ("Raw rows contributing to the filtered total" if total else
                 "Raw rows contributing to the selected group")
    plan.metadata.update(grain=grain, drill=True)
    plan.metadata["filterCoverage"] = document(filter_coverage(plan, query.explore, planning.prompts, forced))
    return model, _ordered(plan, tile.detail_fields, catalog, model.definition, tile.limit)
