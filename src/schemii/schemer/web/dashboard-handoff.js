import { bindMeasure, fieldKey, measureIndex } from '#model/measure-choices.js';
import { sourceChanged } from './dashboard-refresh.js';
import { needsTileRepair, TILE_TYPES } from './dashboard-state.js';
import { pivotSettings } from './pivot-matrix.js';

export const omissions = 'Private IDs, names, notes, units, connections, credentials, grants, SQL, samples, results, execution IDs, filter values, defaults, selections and KPI reference values.';
export const instructions = 'Map each local reference to the destination model, fields, filters and measures. Restore values and labels, review rules and totals, reauthorize access and save a new dashboard.';

const kinds = TILE_TYPES.map(([kind]) => kind);
const aggregates = ['count', 'count_distinct', 'sum', 'avg', 'min', 'max'];
const inlineAggregates = ['none', ...aggregates];
const operators = ['eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'contains', 'range_contains_date', 'in', 'not_in', 'is_null', 'not_null'];

function requireSetting(valid) {
  if (!valid) throw new Error('Review the saved tiles and filter bindings before downloading this configuration.');
}
function choice(value, options) {
  requireSetting(options.includes(value));
  return value;
}
function references(prefix) {
  const refs = new Map();
  return key => {
    requireSetting(typeof key === 'string' && key.length);
    if (!refs.has(key)) refs.set(key, prefix + (refs.size + 1));
    return refs.get(key);
  };
}

function calendar(time, field) {
  requireSetting(typeof time.timezone === 'string' && typeof time.runningTotal === 'boolean');
  return {
    field: field(time),
    granularity: choice(time.granularity, ['day', 'week', 'month', 'year']),
    timezone: new Intl.DateTimeFormat('en', { timeZone: time.timezone }).resolvedOptions().timeZone,
    weekStart: choice(time.weekStart, ['monday', 'sunday']),
    comparison: choice(time.comparison, ['none', 'previous_period', 'prior_year']),
    runningTotal: time.runningTotal,
  };
}

// Construct from the freshly authorized saved document. Never clone an API
// object into the file, even for seemingly harmless presentation settings.
export function dashboardHandoff({ dashboard, model, catalog, permissions }) {
  if (permissions?.edit !== true || !dashboard.ownerId || model.ownerId !== dashboard.ownerId
    || !dashboard.modelId || dashboard.modelId !== model.id || dashboard.modelRevision !== model.revision
    || !Number.isSafeInteger(dashboard.revision) || dashboard.revision < 1
    || !Number.isSafeInteger(model.revision) || model.revision < 1
    || ['connectionId', 'database', 'namespace'].some(key => !model[key] || model[key] !== catalog?.[key])) {
    throw sourceChanged();
  }
  const table = references('table-'), column = references('field-'), scope = references('filter-');
  function field(item) {
    requireSetting(typeof item.column === 'string' && item.column.length);
    return { table: table(item.table), column: column(fieldKey(item)) };
  }
  function condition(item, inputs) {
    const operator = choice(item.operator, operators);
    const rule = { field: field(item), operator, allowNull: item.allowNull === true };
    if (item.compareColumn != null) rule.compareField = field({ table: item.table, column: item.compareColumn });
    else if (item.parameterId != null) {
      requireSetting(inputs?.has(item.parameterId));
      rule.input = inputs.get(item.parameterId);
    } else if (!['is_null', 'not_null'].includes(operator)) rule.requiresValue = true;
    return rule;
  }
  let inputCount = 0;
  function alternative(option) {
    const inputs = new Map();
    const prompts = option.inputs.map(item => {
      const ref = 'input-' + ++inputCount;
      inputs.set(item.id, ref);
      return { ref, type: choice(item.type, ['source', 'text', 'uuid', 'integer', 'number', 'boolean', 'date']) };
    });
    return { inputs: prompts, conditions: option.conditions.map(item => condition(item, inputs)) };
  }

  const definition = model.definition, index = measureIndex(definition);
  const included = new Set(), measures = new Map();
  function filterRef(id) {
    requireSetting(definition.scopes.some(item => item.id === id));
    included.add(id);
    return scope(id);
  }
  // Only follow the saved pins and their reachable components. bindMeasure
  // verifies visibility, shared grain, filter agreement and cycle freedom.
  function measureRef(id) {
    if (measures.has(id)) return measures.get(id).ref;
    const item = index.get(id);
    requireSetting(item?.visibility === 'visible');
    const ref = 'measure-' + (measures.size + 1);
    const metric = { ref, displayFormat: choice(item.displayFormat, ['auto', 'number', 'percent']) };
    measures.set(id, metric);
    if (item.aggregate) {
      metric.aggregate = choice(item.aggregate, aggregates);
      metric.additivity = choice(item.additivity, ['additive', 'non_additive']);
      metric.input = field(item.input);
      metric.inputFamily = choice(item.input.family, ['integer', 'numeric', 'float', 'text', 'date', 'time', 'timestamp', 'boolean', 'uuid']);
      metric.factKey = item.factKey.map(column => field({ table: item.input.table, column }));
      metric.dimensions = item.dimensions.map(field);
      metric.requiredFilters = item.requiredScopeIds.map(filterRef);
      if (item.timeField) metric.timeField = field(item.timeField);
    } else {
      metric.operation = choice(item.operation, ['ratio', 'percent_of_total']);
      metric.numerator = measureRef(item.numeratorId);
      metric.denominator = measureRef(item.denominatorId);
      metric.denominatorGrain = choice(item.denominatorGrain, ['group', 'total']);
      metric.filterScope = choice(item.filterScope, ['filtered']);
    }
    return ref;
  }

  const optionalFilters = (dashboard.optionalFilters || []).map(filterRef);
  const tiles = dashboard.tiles.map(tile => {
    requireSetting(Number.isInteger(tile.limit) && tile.limit >= 1 && tile.limit <= 100);
    const output = {
      kind: choice(tile.kind, kinds),
      dimensions: tile.dimensions.map(field),
      measures: tile.measures.map(item => ({ field: field(item), aggregate: choice(item.aggregate, inlineAggregates) })),
      detailFields: tile.detailFields.map(field),
      limit: tile.limit,
      reportFilters: tile.reportFilters.map(group => ({
        mode: choice(group.mode, ['rows', 'exists', 'not_exists']),
        conditions: group.conditions.map(item => condition(item)),
      })),
    };
    if (tile.measure) {
      const item = index.get(tile.measure.id);
      requireSetting(tile.measure.modelRevision === model.revision && item?.visibility === 'visible'
        && bindMeasure(index, item).measure);
      output.measure = { ref: measureRef(item.id), modelRevision: model.revision };
    }
    if (tile.kind === 'pivot') {
      requireSetting(!needsTileRepair(tile, model));
      output.pivot = pivotSettings(tile.pivot);
    }
    if (tile.timeAnalysis) output.timeAnalysis = calendar(tile.timeAnalysis, field);
    if (tile.comparison) output.comparison = {
      kind: choice(tile.comparison.kind, ['target', 'baseline']),
      favorable: choice(tile.comparison.favorable, ['higher', 'lower']), requiresValue: true,
    };
    return output;
  });
  const scopes = definition.scopes.filter(item => item.requirement !== 'optional' || included.has(item.id)).map(item => ({
    ref: scope(item.id), kind: choice(item.kind, ['required', 'conditional']),
    requirement: choice(item.requirement, ['required', 'optional']),
    rowBehavior: choice(item.rowBehavior ?? (item.kind === 'required' ? 'require_matching' : 'keep_unmatched'),
      ['require_matching', 'keep_unmatched']),
    alternatives: item.alternatives.map(alternative),
  }));
  return {
    kind: 'schemer.dashboard', version: 1, requiresRebinding: true, requiresRevalidation: true,
    requiresReauthorization: true, requiresResave: true, omissions, instructions,
    dashboardRevision: dashboard.revision, modelRevision: model.revision,
    layout: 'responsive-in-tile-order', tiles, optionalFilters, scopes, measures: [...measures.values()],
  };
}
