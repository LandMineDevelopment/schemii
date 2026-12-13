const empty = value => value == null || value === '' || Array.isArray(value) && !value.length;

// Summarize saved selections, using the same defaults and activation rules as execution.
export function appliedFilterSummary(scopes, selections, labels = new Map()) {
  return scopes.flatMap(scope => {
    const selection = selections[scope.id];
    if (scope.requirement === 'optional' && selection?.active !== true) return [];
    const alternative = scope.alternatives.find(item => item.id === selection?.alternativeId) || scope.alternatives[0];
    if (!alternative?.conditions.length) return [];
    const inputs = alternative.inputs.filter(input => alternative.conditions.some(condition => condition.parameterId === input.id));
    const values = inputs.map(input => {
      const entered = selection?.values?.[input.id];
      const value = empty(entered) ? input.defaultValue : entered;
      const choices = labels.get(input);
      const display = item => choices?.get(item) ?? String(item);
      const text = empty(value) ? 'Not set' : Array.isArray(value) ? value.map(display).join(', ') : display(value);
      return inputs.length > 1 ? `${input.label}: ${text}` : text;
    });
    return [`${scope.label || inputs[0]?.label || 'Filter'}: ${values.length ? values.join(' · ') : alternative.label || 'Fixed rule'}`];
  });
}

export function createSlicerDraft(model, dashboard) {
  const configured = new Set(dashboard.optionalFilters || []);
  const scopes = model.definition.scopes.filter(scope =>
    scope.kind === 'required' && scope.requirement !== 'optional'
    || scope.requirement === 'optional' && configured.has(scope.id));
  return { ...model.definition, fields: [], scopes, selections: structuredClone(dashboard.selections) };
}

export function missingValues(slicerDraft) {
  return slicerDraft.scopes.flatMap(scope => {
    const selection = slicerDraft.selections[scope.id], alternative = scope.alternatives.find(a => a.id === selection?.alternativeId) || scope.alternatives[0];
    if (scope.requirement === 'optional' && selection?.active !== true) return [];
    return (alternative?.inputs || []).filter(input => alternative.conditions.some(c => c.parameterId === input.id)).filter(input => {
      const entered = selection?.values?.[input.id], value = empty(entered) ? input.defaultValue : entered;
      return empty(value);
    }).map(input => `${scope.label}: ${input.label}`);
  });
}
