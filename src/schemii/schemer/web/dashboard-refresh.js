// The editor remembers values while switching alternatives. Only the chosen
// alternative's inputs belong in a viewer request.
export function viewerRequestSelections(scopes, selections) {
  const applied = structuredClone(selections);
  for (const scope of scopes) {
    if (scope.alternatives.length < 2 || !Object.hasOwn(applied, scope.id)) continue;
    const choice = applied[scope.id];
    const option = scope.alternatives.find(item => item.id === choice.alternativeId) || scope.alternatives[0];
    const inputs = new Set(option.inputs.map(input => input.id));
    choice.values = Object.fromEntries(Object.entries(choice.values || {}).filter(([key]) => inputs.has(key)));
  }
  return applied;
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
      && JSON.stringify(previous.selections[scope.id]) !== JSON.stringify(previousSaved?.[scope.id])
      && JSON.stringify(previousScopes.get(scope.id)) === JSON.stringify(scope)) {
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
  const query = ({ title, kind, ...fields }) => [kind === 'detail', kind === 'kpi', fields];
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
