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
export function refreshedSelections(previous, previousModel, next, nextModel) {
  const selections = structuredClone(next.selections || {});
  if (!previousModel || previous.modelId !== next.modelId) return selections;
  const previousScopes = new Map(previousModel.definition.scopes.map(scope => [scope.id, scope]));
  const offered = new Set(next.optionalFilters || []);
  for (const scope of nextModel.definition.scopes) {
    const available = scope.kind === 'required' && scope.requirement !== 'optional' || offered.has(scope.id);
    // Shared scopes include an opaque bindingKey for conditions and domains hidden from viewers.
    if (available && Object.hasOwn(previous.selections || {}, scope.id)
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
  const query = ({ title, kind, ...fields }) => [kind === 'detail', fields];
  return JSON.stringify(query(previous)) === JSON.stringify(query(next));
}
