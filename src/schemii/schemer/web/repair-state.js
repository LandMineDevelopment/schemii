import { exposedFields } from '#model/model-state.js';
import { columnComparisonIssue } from '#model/column-comparisons.js';
import { fieldLabel, resolveField } from '#model/model-columns.js';
import { fieldKey, tileErrors, visibleMeasures } from './dashboard-state.js';

const outputNames = { dimensions: 'Dimension', measures: 'Measure', detailFields: 'Detail column' };

// The impact response describes the saved document. Resolve its pointers once,
// before a local edit can reorder fields, change scopes or remove a tile.
function describe(issue, item, model, catalog) {
  const [key, index, , condition, property] = issue.path.slice(1).split('/').map(part =>
    part.replaceAll('~1', '/').replaceAll('~0', '~'));
  const label = field => field && fieldLabel(model.definition, catalog, field);
  let subject;
  if (Object.hasOwn(outputNames, key)) {
    const name = key === 'detailFields' && item.kind !== 'detail' ? 'Drill column' : outputNames[key];
    subject = [name, label(item[key]?.[index])].filter(Boolean).join(' · ');
  }
  if (key === 'measure' && item.measure) subject = `Saved measure · ${measureName(item.measure, model)}`;
  if (key === 'timeAnalysis') subject = label(item.timeAnalysis);
  if (key === 'reportFilters') {
    const field = item.reportFilters?.[index]?.conditions?.[condition];
    const name = property === 'compareColumn' && field ? label({ ...field, column: field.compareColumn }) : label(field);
    subject = [index === undefined ? 'Report filters' : `Report filter ${Number(index) + 1}`, name].filter(Boolean).join(' · ');
  }
  if (key === 'selections' || key === 'optionalFilters') {
    const id = key === 'selections' ? index : item.optionalFilters?.[index];
    subject = model.definition.scopes.find(scope => scope.id === id)?.label || id;
  }
  return subject ? `${subject} — ${issue.message}` : issue.message;
}

export function measureName(pin, model) {
  return visibleMeasures(model).find(item => item.id === pin.id)?.label || pin.id;
}

export function fieldProblems(tile, model, catalog, exposed, reported = []) {
  const problems = [];
  function check(field, path) {
    if (!exposed.has(fieldKey(field)) || !resolveField(model.definition, catalog, field).column) {
      if (reported.some(issue => issue.kind === 'repair' && (issue.path === path || issue.path === path + '/column'))) return;
      problems.push(describe({ path, message: 'This field is unavailable.' }, tile, model, catalog));
    }
  }
  for (const key of Object.keys(outputNames)) {
    tile[key]?.forEach((field, index) => check(field, `/${key}/${index}`));
  }
  for (const [index, group] of (tile.reportFilters || []).entries()) {
    const name = `Report filter ${index + 1}`;
    for (const [position, condition] of group.conditions.entries()) {
      const path = `/reportFilters/${index}/conditions/${position}`;
      check(condition, path);
      if (condition.compareColumn == null) continue;
      check({ table: condition.table, column: condition.compareColumn }, path + '/compareColumn');
      const problem = columnComparisonIssue(condition, model.definition, catalog);
      if (problem) problems.push(`${name} · ${problem}`);
    }
  }
  return problems;
}

export function overrideText(id, selection) {
  const values = Object.entries(selection.values || {}).map(([key, value]) => `${key} = ${JSON.stringify(value)}`);
  return [id, selection.alternativeId, ...values].filter(Boolean).join(' · ');
}

// Only discard unavailable bindings after the author has reviewed their values.
// Overrides remembered for other still-valid alternatives must survive the edit.
function repairSelections(scopes, original, optionalFilters) {
  const selections = structuredClone(original || {}), losses = [];
  for (const [id, selection] of Object.entries(selections)) {
    const scope = scopes.find(item => item.id === id);
    const eligible = scope && (optionalFilters
      ? optionalFilters.includes(id) || scope.kind === 'required' && scope.requirement !== 'optional'
      : scope.kind === 'conditional' && scope.requirement !== 'optional');
    const name = scope?.label || id;
    if (!eligible || !scope.alternatives.length) {
      losses.push(overrideText(name, selection));
      delete selections[id];
      continue;
    }
    if (selection.active && optionalFilters && !optionalFilters.includes(id)) {
      losses.push(`${name} · optional activation (now required)`);
      selection.active = false;
    }
    if (selection.alternativeId != null && !scope.alternatives.some(item => item.id === selection.alternativeId)) {
      losses.push(`${name} · choice ${selection.alternativeId}`);
      selection.alternativeId = null;
    }
    const inputs = new Set(scope.alternatives.flatMap(item => item.inputs.map(input => input.id)));
    for (const [key, value] of Object.entries(selection.values || {})) {
      if (inputs.has(key)) continue;
      losses.push(`${name} · ${key} = ${JSON.stringify(value)}`);
      delete selection.values[key];
    }
  }
  return { selections, losses };
}

export function dashboardRepair(dashboard, model, catalog, selections, impact) {
  const result = impact.dashboards.find(item => item.id === dashboard.id);
  if (!result || !['complete', 'partial'].includes(impact.dashboardCoverage)) {
    throw new Error('This dashboard could not be checked. Try again or refresh the dashboard.');
  }
  if (impact.modelId !== model.id || impact.modelRevision !== model.revision || impact.targetRevision !== model.revision
    || result.revision !== dashboard.revision || result.modelRevision !== dashboard.modelRevision) {
    throw new Error('The dashboard or model changed. Refresh before updating.');
  }
  const { scopes } = model.definition;
  const optionalFilters = (dashboard.optionalFilters || []).filter(id =>
    scopes.some(scope => scope.id === id && scope.requirement === 'optional'));
  const draft = repairSelections(scopes, selections, optionalFilters);
  for (const id of dashboard.optionalFilters || []) {
    if (!optionalFilters.includes(id)) draft.losses.push(`Optional filter · ${id}`);
  }
  const messages = result.issues.filter(issue => issue.path !== '/modelRevision')
    .map(issue => describe(issue, dashboard, model, catalog));
  const exposed = new Set(exposedFields(model.definition, catalog).map(fieldKey));
  const rows = dashboard.tiles.map(tile => {
    const issues = result.tiles.find(entry => entry.id === tile.id)?.issues || [];
    const { selections, losses } = repairSelections(scopes, tile.selections);
    const problems = [...fieldProblems(tile, model, catalog, exposed, issues), ...tileErrors(tile, model, catalog)];
    const messages = issues.map(issue => describe(issue, tile, model, catalog));
    const repair = problems.length > 0 || issues.some(issue => ['repair', 'repin'].includes(issue.kind));
    return { original: tile, tile: tile.selections ? { ...tile, selections } : tile, losses, repair,
      messages: [...new Set([...messages, ...problems])] };
  });
  return { ...draft, optionalFilters, messages, rows, exposed };
}

export function repairPatch(draft) {
  const patch = { optionalFilters: draft.optionalFilters, selections: draft.selections, tiles: [] };
  for (const { tile, removed, original } of draft.rows) {
    if (!removed) patch.tiles.push(tile);
    else {
      if (original.measure) (patch.removedMeasureTileIds ||= []).push(original.id);
      if (original.comparison) (patch.removedComparisonTileIds ||= []).push(original.id);
    }
  }
  return patch;
}
