export function selectedAlternative(scope, selection) {
  return scope.alternatives.find(item => item.id === selection?.alternativeId) || scope.alternatives[0];
}

// The editor remembers values while switching alternatives. Only the chosen
// alternative's inputs belong in a viewer request.
export function viewerRequestSelections(scopes, selections) {
  const applied = structuredClone(selections);
  for (const scope of scopes) {
    if (scope.alternatives.length < 2 || !Object.hasOwn(applied, scope.id)) continue;
    const choice = applied[scope.id];
    const option = selectedAlternative(scope, choice);
    const inputs = new Set(option.inputs.map(input => input.id));
    choice.values = Object.fromEntries(Object.entries(choice.values || {}).filter(([key]) => inputs.has(key)));
  }
  return applied;
}

// Inactive alternatives keep draft values for the editor. A measure may still
// require the chosen alternative's inputs when the dashboard toggle is off.
function effectiveChoice(scope, choice) {
  const option = selectedAlternative(scope, choice);
  const active = scope.requirement === 'optional' && choice?.active === true;
  const values = option?.inputs.map(input => {
    const value = choice?.values?.[input.id];
    return value == null || value === '' || (Array.isArray(value) && !value.length) ? input.defaultValue : value;
  });
  return JSON.stringify([active, option?.id, values]);
}

export function personalChoice(scope, selections, saved) {
  return effectiveChoice(scope, selections?.[scope.id]) !== effectiveChoice(scope, saved?.[scope.id]);
}

// Calendar eligibility depends on live column types outside the public scope.
// A DATE becoming a timestamp can change what a fixed pair of dates means.
function filterContract(model, scope) {
  const windows = model.dateWindows?.filter(range => range.scopeId === scope?.id) || [];
  return JSON.stringify([scope, windows]);
}

// Preserve personal viewer choices only while their filter contract is unchanged.
export function refreshedSelections(previous, previousModel, next, nextModel, previousSaved) {
  const selections = structuredClone(next.selections || {});
  if (!previousModel || previous.modelId !== next.modelId) return selections;
  const previousScopes = new Map(previousModel.definition.scopes.map(scope => [scope.id, scope]));
  const offered = new Set(next.optionalFilters || []);
  for (const scope of nextModel.definition.scopes) {
    const available = scope.kind === 'required' && scope.requirement !== 'optional' || offered.has(scope.id);
    // Shared scopes include an opaque bindingKey for conditions and domains hidden from viewers.
    if (available && Object.hasOwn(previous.selections || {}, scope.id)
      && personalChoice(scope, previous.selections, previousSaved)
      && filterContract(previousModel, previousScopes.get(scope.id)) === filterContract(nextModel, scope)) {
      selections[scope.id] = structuredClone(previous.selections[scope.id]);
    }
  }
  return selections;
}
export function staleModelMessage(canEdit) {
  return canEdit
    ? 'The source model changed. Update this dashboard after reviewing the model in Schemoo.'
    : 'This report needs an update from its owner. Ask them to update the dashboard, then refresh it here.';
}

export function summaryOf({ id, name, tiles }) {
  return { id, name, tileCount: tiles.length };
}

// Only a confirmed author save may carry an existing result into the revision
// it just created. A context read (even of the same ID) always starts clean.
export function sameQuery(previous, next) {
  const query = ({ title, kind, ...fields }) => [kind === 'detail', kind === 'kpi', kind === 'pivot', fields];
  return JSON.stringify(query(previous)) === JSON.stringify(query(next));
}

export function sourceChanged() {
  return Object.assign(new Error('Report access or its data source changed. Reload to continue.'), { code: 'report_source_mismatch' });
}

// Only authors receive a catalog. Viewers compare the opaque binding of
// their report, including the live column projection and selected role.
export function verifyReportContext({ dashboard, model, catalog, permissions }, context, revision = dashboard.revision) {
  const next = context?.dashboard, source = context?.model;
  if (!next || next.id !== dashboard.id || next.ownerId !== dashboard.ownerId || next.revision !== revision
    || next.modelId !== dashboard.modelId || next.modelRevision !== dashboard.modelRevision
    || !source || source.id !== model.id || source.revision !== model.revision
    || !Array.isArray(source.definition?.scopes)
    || JSON.stringify(source.definition.scopes) !== JSON.stringify(model.definition.scopes)
    || ['edit', 'export', 'drill'].some(key => typeof permissions[key] !== 'boolean'
      || context.permissions?.[key] !== permissions[key])) throw sourceChanged();
  if (!permissions.edit) {
    if (typeof model.bindingKey !== 'string' || !/^[0-9a-f]{64}$/.test(model.bindingKey)
      || source.bindingKey !== model.bindingKey) throw sourceChanged();
    return;
  }
  const live = context.catalog;
  if (source.connectionId !== model.connectionId || !live?.connectionId
    || !Number.isInteger(live.connectionRevision) || !Array.isArray(live.tables)
    || ['connectionId', 'connectionRevision', 'database', 'namespace', 'fingerprint'].some(key => live[key] !== catalog[key])
    || JSON.stringify(live.tables) !== JSON.stringify(catalog.tables)) throw sourceChanged();
}
