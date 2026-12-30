import { personalChoice, selectedAlternative } from './dashboard-refresh.js';
import { element } from '#common/dom.js';
import { confirmAction } from '#common/confirmation.js';
import { renderParameterValues } from '#model/filter-controls.js';
import { disposeSelects } from '#model/select.js';
import { clearEditorValidation } from '#model/editor-validation.js';
import { appliedFilterSummary, createSlicerDraft, filterIssues, renderFilterSummary, showFilterIssues } from './filter-summary.js';
import { renderCoverage } from './filter-coverage.js';
import { calendarPresets } from './calendar-presets.js';

const $ = id => document.getElementById(id);
const dateComparisons = new Map([
  ['gt', 'After (exclusive)'], ['gte', 'On or after (inclusive)'],
  ['lt', 'Before (exclusive)'], ['lte', 'On or before (inclusive)'],
  ['eq', 'On this date'], ['ne', 'Except this date'], ['range_contains_date', 'Source range contains this date'],
  ['in', 'Any of these dates'], ['not_in', 'Except these dates'],
]);

// The shared editor recreates its fields on a toggle or alternative change.
// Describe only the operators actually bound to each visible date control.
function describePrompts(host, draft, zones, changed) {
  const blocks = host.querySelectorAll('.mf-parameter-block');
  for (const [index, block] of blocks.entries()) {
    const scope = draft.scopes[index];
    const alternative = selectedAlternative(scope, draft.selections[scope.id]);
    const fixed = scope.alternatives.length === 1 && !alternative?.inputs.length && alternative?.conditions.length;
    block.querySelector('.mf-scope-status').textContent = scope.requirement === 'optional'
      ? 'Optional' : fixed ? 'Fixed rule' : 'Required';
    const roots = new Map([...block.querySelectorAll('[data-validation-key]')].map(root => [root.dataset.validationKey, root]));
    const control = id => roots.get(JSON.stringify([scope.id, id]));
    for (const [i, input] of (alternative?.inputs || []).entries()) {
      const root = control(input.id);
      if (input.type !== 'date' || !root) continue;
      const operators = alternative.conditions.filter(item => item.parameterId === input.id)
        .map(item => dateComparisons.get(item.operator)).filter(Boolean);
      const text = [...new Set(operators), '“today” uses the UTC date at run time.'].join(' · ');
      const id = 'dashboard-date-' + index + '-' + i;
      const field = root.matches('input,textarea') ? root : root.querySelector('input,textarea');
      root.closest('.mf-label').append(element('span', { className: 'hint', attrs: { id }, text }));
      if (field) field.setAttribute('aria-describedby', [field.getAttribute('aria-describedby'), id].filter(Boolean).join(' '));
    }
    const range = alternative?.dateWindow;
    if (!range) continue;
    const from = control(range.startId), to = control(range.endId);
    if (!from?.matches('input:enabled') || !to?.matches('input:enabled')) continue;
    block.append(calendarPresets(scope, range, zones, (start, end) => {
      // Commit both bounds in one draft change. Keep the live controls and
      // any other prompt edits, including choices for a different alternative.
      const selection = draft.selections[scope.id];
      draft.selections[scope.id] = { ...selection, alternativeId: alternative.id,
        values: { ...selection?.values, [range.startId]: start, [range.endId]: end } };
      from.value = start;
      to.value = end;
      changed();
      from.focus();
    }));
  }
}

// The model editor's fixed-rule descriptions include source columns and
// literals. Dashboard controls need only the prompt and alternative labels.
function dashboardPrompt(scope) {
  return { ...scope, alternatives: scope.alternatives.map(option =>
    !option.inputs.length && option.conditions.length ? { ...option, conditions: [{ fixed: true }] } : option) };
}

export function createDashboardFilters({ signal, context, labels, loadDomainOptions, onPending, onReset }) {
  let draft, dirty = false, expanded = false, version = 0, coverageFrame;
  const zones = new Map();
  const body = $('slicers'), status = $('slicer-status'), toggle = $('toggle-dashboard-filters');
  const apply = $('apply-slicers'), reset = $('reset-slicers');
  const list = $('tile-coverage'), coverage = $('coverage-summary');

  function scheduleCoverage(id) {
    // Row batches don't change coverage. Run only on start, completion,
    // failure or a dashboard change and batch sibling notifications.
    if (coverageFrame || !draft) return;
    const cache = context().caches.get(id);
    if (cache?.loading && cache.plan) return;
    coverageFrame = requestAnimationFrame(() => {
      coverageFrame = null;
      const { dashboard, caches } = context();
      renderCoverage(list, coverage, dashboard, draft.scopes, caches, dirty);
    });
  }

  function hasPersonalChoices() {
    const { dashboard, saved, editable } = context();
    return !editable && draft.scopes.some(scope => personalChoice(scope, dashboard.selections, saved));
  }

  function disclose() {
    const { dashboard, editable, stale } = context();
    const personal = hasPersonalChoices();
    const editablePrompts = draft.scopes.some(scope => scope.requirement === 'optional'
      || scope.alternatives.length > 1 || scope.alternatives[0]?.inputs.length);
    $('slicer-panel').hidden = !expanded;
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.title = expanded ? 'Collapse dashboard filters' : 'Expand dashboard filters';
    $('filter-summary').hidden = expanded && !dirty;
    const applied = appliedFilterSummary(draft.scopes, dashboard.selections, labels);
    renderFilterSummary($('selection-summary'), applied, dirty, personal);
    apply.hidden = !editablePrompts || stale;
    apply.classList.toggle('primary', dirty);
    reset.hidden = !editablePrompts;
    reset.disabled = apply.disabled || !dirty && !personal;
    $('filter-mode').textContent = !editablePrompts ? 'No adjustable filters.'
      : stale ? 'The dashboard needs a model update.'
      : editable ? 'Apply saves these choices for everyone.'
      : 'Only you see these changes.';
    $('filter-guidance').textContent = draft.scopes.some(scope => scope.requirement === 'optional')
      ? 'Activate an optional filter to edit it. Turn it off again to use those values only on tiles that require it.'
      : '';
    scheduleCoverage();
  }

  function changed() {
    version++;
    const pending = context().stale ? 'Update the model to apply these filters.' : 'Unapplied changes.';
    if (status.textContent !== pending) {
      clearEditorValidation(body, status);
      status.textContent = pending;
    }
    if (dirty) return;
    dirty = true;
    onPending();
    disclose();
  }

  function render() {
    const { model, dashboard, catalog } = context();
    draft = createSlicerDraft(model, dashboard);
    draft.scopes = draft.scopes.map(dashboardPrompt);
    disposeSelects(body);
    body.replaceChildren();
    if (draft.scopes.length) {
      renderParameterValues(body, { draft, catalog, force: true, optionalSelectionLabel: 'Activate',
        onLoadDomain: loadDomainOptions, onChange: changed });
    }
    applied();
  }
  function applied() {
    dirty = false;
    const issues = filterIssues(draft);
    status.textContent = issues.map(issue => issue.message).join(' ');
    if (issues.length) expanded = true;
    disclose();
  }
  function invalid(issues = filterIssues(draft)) {
    if (issues.length && !expanded) { expanded = true; disclose(); }
    return showFilterIssues(body, status, issues);
  }

  const fields = new MutationObserver(() => { if (draft) describePrompts(body, draft, zones, changed); });
  fields.observe(body, { childList: true });
  signal.addEventListener('abort', () => fields.disconnect(), { once: true });
  body.addEventListener('change', event => {
    if (!event.target.hasAttribute('data-scope-toggle')) return;
    const id = event.target.closest('[data-scope-id]').dataset.scopeId;
    for (const block of body.querySelectorAll('[data-scope-id]')) {
      if (block.dataset.scopeId === id) block.querySelector('[data-scope-toggle]').focus({ preventScroll: true });
    }
  }, { signal });
  toggle.addEventListener('click', () => {
    if (draft) { expanded = !expanded; disclose(); }
  }, { signal });

  reset.addEventListener('click', async () => {
    if (!draft || reset.disabled) return;
    const { dashboard, saved, editable } = context(), original = version;
    const preview = appliedFilterSummary(draft.scopes, saved, labels, true);
    const confirmed = await confirmAction({
      title: 'Restore saved filters?', confirmLabel: 'Restore filters', busyLabel: 'Restoring…', destructive: false,
      message: editable ? 'Discard your unapplied changes? The saved dashboard stays unchanged.'
        : 'Discard personal choices and unapplied changes? This affects only your view.',
      details: preview.join(' · '), signal,
      onConfirm() {
        if (reset.disabled || dashboard !== context().dashboard || original !== version) {
          throw new Error('The dashboard changed. Review the filters again.');
        }
        version++;
        onReset();
      },
    });
    if (confirmed && !signal.aborted && draft) toggle.focus({ preventScroll: true });
  }, { signal });

  function clear() {
    cancelAnimationFrame(coverageFrame);
    zones.clear();
    coverageFrame = draft = null;
    dirty = expanded = false;
    disposeSelects(body);
    body.replaceChildren();
    list.replaceChildren();
    status.textContent = coverage.textContent = $('filter-mode').textContent = $('filter-guidance').textContent = '';
    $('selection-summary').replaceChildren();
    $('filter-summary').hidden = $('slicer-panel').hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
  }

  return {
    render, applied, invalid, disclose, scheduleCoverage, clear,
    get draft() { return draft; },
    get dirty() { return dirty; },
    get version() { return version; },
    get incomplete() { return filterIssues(draft).length > 0; },
    setBlocked(value) {
      apply.disabled = value;
      reset.disabled = value || !draft || !dirty && !hasPersonalChoices();
    },
  };
}
