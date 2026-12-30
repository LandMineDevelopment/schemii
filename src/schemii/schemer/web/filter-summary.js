import { selectedAlternative } from './dashboard-refresh.js';
import { element } from '#common/dom.js';
import { showEditorValidation } from '#model/editor-validation.js';
import { dateWindowIssue, matchedWindow, windowLabel } from './calendar-window.js';

const empty = value => value == null || value === '' || Array.isArray(value) && !value.length;

function filterChoices(scopes, selections, includeInactive = false) {
  return scopes.flatMap(scope => {
    const selection = selections[scope.id];
    const inactive = scope.requirement === 'optional' && selection?.active !== true;
    const alternative = selectedAlternative(scope, selection);
    if (!alternative || !includeInactive && (inactive || !alternative.conditions.length)) return [];
    const inputs = alternative.inputs.filter(input => alternative.conditions.some(condition => condition.parameterId === input.id));
    const values = inputs.map(input => {
      const entered = selection?.values?.[input.id];
      return { input, value: empty(entered) ? input.defaultValue : entered };
    });
    const bounds = alternative.dateWindow;
    const date = id => String(values.find(({ input }) => input.id === id).value ?? '').trim();
    const range = bounds && { ...bounds, start: date(bounds.startId), end: date(bounds.endId) };
    return [{ label: scope.label || inputs[0]?.label || 'Filter', scope, alternative, values, inactive, range }];
  });
}

export function appliedFilterSummary(scopes, selections, labels = new Map(), includeInactive = false) {
  return filterChoices(scopes, selections, includeInactive).map(({ label, scope, alternative, values, inactive, range }) => {
    const parts = range ? [windowLabel(range)] : values.map(({ input, value }) => {
      const choices = labels.get(input);
      const display = item => choices?.get(item) ?? String(item);
      const text = empty(value) ? 'Not set' : Array.isArray(value) ? value.map(display).join(', ') : display(value);
      return values.length > 1 ? [input.label, text].join(': ') : text;
    });
    const single = values.length === 1 && values[0].input.label;
    const name = single && single !== label ? [label, single].join(' · ') : label;
    const rule = alternative.label || (alternative.conditions.length ? 'Fixed rule' : 'No restriction');
    if (parts.length && scope.alternatives.length > 1 && alternative.label) parts.unshift(alternative.label);
    const choice = parts.length ? parts.join(' · ') : rule;
    return [name, inactive ? 'Off · ' + choice : choice].join(': ');
  });
}

export function renderFilterSummary(host, applied, dirty, personal) {
  const title = personal ? 'Personal choices' : 'Saved choices';
  const empty = personal ? 'Personal choices · no active selections' : 'No active selections';
  host.replaceChildren(element('span', { className: 'hint', text: applied.length ? title : empty }),
    ...applied.slice(0, 3).map(text => element('span', { className: 'filter-summary-chip', text, attrs: { title: text } })));
  if (applied.length > 3) host.append(element('span', { className: 'hint', text: '+' + (applied.length - 3) + ' more', attrs: { title: applied.slice(3).join('\n') } }));
  if (dirty) host.append(element('span', { className: 'filter-summary-pending', text: 'Unapplied changes' }));
}

export function createSlicerDraft(model, dashboard) {
  const configured = new Set(dashboard.optionalFilters || []);
  const scopes = model.definition.scopes.filter(scope =>
    scope.kind === 'required' && scope.requirement !== 'optional'
    || scope.requirement === 'optional' && configured.has(scope.id)).map(scope => ({
      ...scope,
      alternatives: scope.alternatives.map(option => ({
        ...option, dateWindow: matchedWindow(model.dateWindows, scope.id, option),
      })),
    }));
  return { ...model.definition, fields: [], scopes, selections: structuredClone(dashboard.selections) };
}

export function filterIssues(draft) {
  return filterChoices(draft.scopes, draft.selections).flatMap(({ label, scope, values, range }) => {
    const issues = values.flatMap(({ input, value }) => {
      const key = JSON.stringify([scope.id, input.id]);
      const name = input.label && input.label !== label ? [label, input.label].join(': ') : label;
      if (empty(value) || typeof value === 'string' && !value.trim()) return [{ key, message: 'Choose a value for ' + name + '.' }];
      const members = Array.isArray(value) ? value : [value];
      if (input.type === 'integer' && members.some(item => !/^[+-]?\p{Decimal_Number}+$/u.test(String(item).trim()))) {
        return [{ key, message: name + ' requires a whole number.' }];
      }
      return [];
    });
    if (range && !issues.length) {
      const issue = dateWindowIssue(range);
      if (issue) issues.push({ key: JSON.stringify([scope.id, issue.id]), message: label + ': ' + issue.message });
    }
    return issues;
  });
}

export function showFilterIssues(body, status, issues) {
  if (!showEditorValidation(body, status, issues)) return false;
  const first = body.querySelector('[aria-invalid=true]');
  if (first) {
    status.textContent = 'Review the highlighted filters and apply again.';
    first.scrollIntoView({ block: 'nearest' });
  }
  return true;
}
