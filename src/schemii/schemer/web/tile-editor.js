import { lockForSave } from './save-dialog.js';
import { element } from '#common/dom.js';
import { confirmAction } from '#common/confirmation.js';
import { createIconButton } from '#common/ui.js';
import { modelSelect, modelPickerFor, disposeSelects } from '#model/select.js';
import { renderReportFilters, renderParameterValues } from '#model/filter-controls.js';
import { aggregateChoices, fieldLabel } from '#model/model-columns.js';
import { timeDimensions } from './time-analysis.js';
import { renderTimeAnalysis } from './time-analysis-editor.js';
import { TILE_TYPES, tileErrors, fieldChoices, fieldKey, drillSourceCount, dimensionLimit, isKpiMeasure, savedMeasure, pivotMeasure } from './dashboard-state.js';
import { pivotFields, pivotForFields } from './pivot-editor.js';
import { pivotSettings } from './pivot-matrix.js';
import { distinctDrillHint } from './pivot.js';
import { measurePicker } from './tile-measures.js';
import { fieldProblems } from './repair-state.js';
import { comparisonEditor } from './kpi-comparison.js';

function icon(name, label, onClick, disabled = false) {
  const button = createIconButton({ icon: name, label, className: 'ui-button' }); button.onclick = onClick; button.disabled = disabled; return button;
}
export function openTileEditor({ tile, model, catalog, onSave, onLoadDomain, step = 1, total = 1, onNext,
  saveLabel = 'Apply & run', exposed, focusAfterSave, canOpenModel }) {
  const current = structuredClone(tile);
  current.selections ||= {};
  current.detailFields ||= [];
  current.measures ||= [];
  let totals = pivotSettings(current.pivot) || pivotSettings();
  if (current.kind === 'pivot') current.pivot = pivotForFields(totals, current.dimensions.length);
  const original = JSON.stringify(current);
  const modelDraft = { ...structuredClone(model.definition), fields: [], selections: current.selections, reportFilters: current.reportFilters };
  const dialog = element('dialog', { className: 'ui-dialog tile-editor', attrs: { 'aria-label': 'Configure analytics tile' } });
  const body = element('div', { className: 'tile-editor-body' });
  const error = element('p', { className: 'error-message', attrs: { role: 'alert' } });
  const name = element('input', { attrs: { maxlength: 128, 'aria-label': 'Tile title', placeholder: 'Name this view', autofocus: '' } }); name.value = current.title;
  name.oninput = () => { current.title = name.value; };
  const type = element('div', { className: 'stack' });
  function renderType() {
    disposeSelects(type);
    type.replaceChildren('Analytics view', modelSelect('Analytics view', TILE_TYPES, current.kind, changeType));
  }
  renderType();
  async function changeType(value) {
    if (current.kind === value) return;
    const removeMeasure = value === 'detail' && current.measure;
    const removeComparison = value !== 'kpi' && current.comparison;
    const losses = [];
    if (value === 'pivot') {
      if (current.measures.length) losses.push('inline measures');
      if (current.timeAnalysis) losses.push('time analysis');
      if (current.dimensions.length > 4) losses.push('dimensions after the first four');
    }
    if (value === 'kpi') {
      if (current.timeAnalysis) losses.push('dimensions, calendar grouping and period calculations');
      if (current.kind === 'pivot') losses.push('pivot axes and totals');
    }
    if (removeMeasure || removeComparison || losses.length) {
      // A modal's close event runs after focus returns. Finish restoring the
      // picker before a quick save can lock the previous set of controls.
      save.disabled = true;
      const accepted = await confirmAction({
        title: losses.length ? (value === 'kpi' ? 'Switch to a KPI?' : 'Switch to a pivot table?') : removeMeasure ? 'Switch to a detail report?' : 'Remove the KPI comparison?',
        message: losses.length ? 'This removes ' + losses.join(' and ') + ' from the tile.'
          : removeMeasure ? 'This removes the saved measure and grouping from this tile.' : 'Only KPIs can show a comparison.',
        details: [removeMeasure && 'The saved measure stays in the model. Drill columns become detail columns.',
          removeComparison && 'Switching views removes the ' + current.comparison.kind + ' and its favorable direction.'].filter(Boolean).join(' '),
        confirmLabel: removeMeasure ? 'Switch to detail' : 'Switch view', busyLabel: 'Switching…', destructive: false, onConfirm() {},
      });
      save.disabled = false;
      if (!dialog.open) return;
      if (!accepted) { renderType(); focusPicker(type); return; }
      if (removeMeasure) current.measure = null;
      if (removeComparison) current.comparison = null;
      focusPicker(type);
    }
    current.kind = value;
    if (value === 'pivot') {
      current.dimensions = current.dimensions.slice(0, 4);
      current.pivot = pivotForFields(totals, current.dimensions.length);
      current.measures = [];
      delete current.timeAnalysis;
    } else if (current.pivot) {
      totals = current.pivot;
      delete current.pivot;
    }
    if (value === 'detail') { current.dimensions = []; current.measures = []; current.timeAnalysis = null; }
    if (value === 'kpi') { current.dimensions = []; current.measures = current.measures.slice(0, 1); }
    clearMissingTimeDimension();
    if (value === 'donut') current.measures = current.measures.slice(0, 1);
    render();
  }
  function focusPicker(host) {
    const input = host.querySelector('input');
    input.focus();
    modelPickerFor(input).close();
  }
  const tabbar = element('div', { className: 'editor-tabs ui-segmented', attrs: { role: 'tablist', 'aria-label': 'Tile configuration' } });
  let tab = 'fields', pending = false, invalid = false;
  function validate() {
    const issues = tileErrors(current, model, catalog);
    if (exposed) issues.push(...fieldProblems(current, model, catalog, exposed));
    const problem = issues.join(' ');
    if (error.textContent !== problem) error.textContent = problem;
    invalid = Boolean(problem);
    return issues.length;
  }
  // Recheck a rejected draft as it changes, but keep server failures until the next save.
  function refreshValidation() { if (invalid) validate(); }
  dialog.oninput = refreshValidation;
  function clearMissingTimeDimension() {
    const time = current.timeAnalysis;
    if (time && !current.dimensions.some(field => field.table === time.table && field.column === time.column)) current.timeAnalysis = null;
  }
  // The model and catalog are fixed for this editor, even when changing a
  // tile field or tab re-renders the controls.
  const choicesByMode = new Map();
  function fieldList(title, key, measure = false, selected) {
    const host = element('section', { className: 'field-section', dataset: { fieldList: key } });
    host.append(element('h3', { text: title }));
    const allowed = selected && new Set(selected.dimensions?.map(fieldKey));
    const mode = !measure ? 'raw' : current.kind === 'kpi' ? 'kpi' : 'measure';
    if (!choicesByMode.has(mode)) choicesByMode.set(mode, fieldChoices(model, catalog, mode));
    const stale = key === 'dimensions' && current.measure && !allowed;
    const choices = stale ? [] : allowed ? choicesByMode.get(mode).filter(field => allowed.has(fieldKey(field))) : choicesByMode.get(mode);
    const select = modelSelect(`Add ${title.toLowerCase()}`, choices.map((field, index) => [String(index), field.label]), '', value => {
      const field = choices[Number(value)]; if (!field) return;
      const limit = selected ? dimensionLimit(selected, current.timeAnalysis) : 64;
      if (current[key].length >= limit) {
        invalid = true;
        error.textContent = allowed ? `This measure allows up to ${limit} dimensions.` : 'Choose no more than 64 output columns.';
        return;
      }
      const options = aggregateChoices(modelDraft, catalog, field);
      const aggregate = measure ? (options.find(([value]) => value === 'count')?.[0] || 'none') : 'none';
      if (current[key].some(f => fieldKey(f) === fieldKey(field) && f.aggregate === aggregate)) {
        invalid = true;
        error.textContent = 'That output is already selected. Choose another aggregation on the existing output before adding it again.';
        return;
      }
      current[key].push({ table: field.table, column: field.column, aggregate });
      render(key, current[key].length - 1);
    });
    const input = select.querySelector('input');
    input.placeholder = 'Search columns to add';
    if (stale || (allowed && !choices.length)) {
      modelPickerFor(input).setDisabled(true);
      input.placeholder = stale ? 'Choose a measure first' : 'No compatible dimensions';
    }
    host.append(select);
    const dates = key === 'dimensions' ? timeDimensions(current, model, catalog, selected) : [];
    if (dates.length > 1) host.append(element('p', { className: 'hint', text: 'Group one date dimension by a calendar period. Choosing another date returns the previous date to exact values.' }));
    if (selected && current.timeAnalysis && !dates.some(field => fieldKey(field) === fieldKey(current.timeAnalysis))) {
      const clear = element('button', { type: 'button', className: 'ui-button', text: 'Remove date grouping' });
      clear.onclick = () => { current.timeAnalysis = null; render(key, -1); };
      host.append(clear);
    }
    current[key].forEach((field, index) => {
      const row = element('div', { className: 'field-output', attrs: { tabindex: -1 } });
      row.append(element('span', { text: fieldLabel(modelDraft, catalog, field) }));
      if (exposed && !exposed.has(fieldKey(field))) row.firstChild.append(element('strong', { className: 'error', text: ' · Unavailable' }));
      else if (allowed && !allowed.has(fieldKey(field))) row.firstChild.append(element('strong', { className: 'error', text: ' · Incompatible' }));
      const dateDimension = dates.includes(field);
      const grouped = current.timeAnalysis?.table === field.table && current.timeAnalysis?.column === field.column;
      if (dateDimension) {
        const grouping = modelSelect(`Dimension ${index + 1} group by`, [['none', 'Exact date / time'], ['day', 'Day'], ['week', 'Week'], ['month', 'Month'], ['year', 'Year']], grouped ? current.timeAnalysis.granularity : 'none', value => {
          if (value === 'none') { if (grouped) current.timeAnalysis = null; }
          else current.timeAnalysis = { timezone: 'UTC', weekStart: 'monday', comparison: 'none', runningTotal: false, ...current.timeAnalysis, table: field.table, column: field.column, granularity: value };
          render(key, index);
        });
        row.append(grouping);
      }
      if (measure) {
        const opts = aggregateChoices(modelDraft, catalog, field).filter(([value]) => value !== 'none' || model.definition.nodes.find(n => n.id === field.table)?.derivation?.kind === 'aggregate');
        row.append(modelSelect(`Measure ${index + 1} aggregation`, opts, field.aggregate, value => { field.aggregate = value; refreshValidation(); }));
      }
      const move = direction => {
        const [field] = current[key].splice(index, 1);
        current[key].splice(index + direction, 0, field);
        render(key, index + direction);
      };
      const actions = element('div', { className: 'actions' });
      if (current[key].length > 1) actions.append(
        icon('earlier', `Move ${title} ${index + 1} earlier`, () => move(-1), index === 0),
        icon('later', `Move ${title} ${index + 1} later`, () => move(1), index === current[key].length - 1));
      actions.append(icon('close', `Remove ${title} ${index + 1}`, () => {
        current[key].splice(index, 1);
        clearMissingTimeDimension();
        render(key, Math.min(index, current[key].length - 1));
      }));
      row.append(actions);
      host.append(row);
      if (dateDimension && grouped) host.append(renderTimeAnalysis(current, selected, () => {
        if (invalid || (selected && current.dimensions.length > dimensionLimit(selected, current.timeAnalysis))) validate();
      }));
    });
    return host;
  }
  function render(focusList, focusIndex) {
    const pivot = current.kind === 'pivot';
    const saved = savedMeasure(current, model);
    const selected = pivot && !pivotMeasure(saved) ? null : saved;
    const allowed = selected && new Set(selected.dimensions?.map(fieldKey));
    const stale = current.measure && !selected;
    const count = drillSourceCount(current, selected);
    if (exposed || invalid || count > 64 || stale
      || (selected && (current.timeAnalysis || !selected.dimensions?.length || current.dimensions.length))
      || (current.kind === 'kpi' && current.measures.length && !isKpiMeasure(current))) validate();
    disposeSelects(body); body.replaceChildren();
    tabbar.replaceChildren();
    const tabs = [['fields', 'View & fields'], ['filters', 'Optional filters'], ...(current.kind === 'detail' ? [] : [['drill', 'Drill-through columns']])];
    if (!tabs.some(([id]) => id === tab)) tab = 'fields';
    for (const [id, label] of tabs) {
      const button = element('button', { type: 'button', className: 'ui-button', text: label, attrs: { role: 'tab', 'aria-selected': id === tab, 'aria-controls': `tile-${id}-pane` } });
      button.onclick = () => { tab = id; render(); tabbar.querySelector('[aria-selected=true]').focus(); }; tabbar.append(button);
    }
    body.id = `tile-${tab}-pane`; body.setAttribute('role', 'tabpanel');
    if (tab === 'fields') {
      if (current.kind === 'detail') body.append(element('p', { className: 'hint', text: 'Return raw joined rows using these columns. No grouping or aggregation is applied.' }), fieldList('Detail columns', 'detailFields'));
      else {
        if (pivot) body.append(element('p', { className: 'hint', text: 'Compare a saved sum, count, average or distinct count across one or two fields per axis.' }));
        else if (!stale) body.append(element('p', { className: 'hint', text: current.kind === 'aggregate' ? 'Dimensions become GROUP BY columns. Measures calculate one value per group.' : current.kind === 'kpi' ? 'Choose one measure across all matching records.' : current.kind === 'line' ? 'The first dimension is the horizontal axis. Additional dimensions define separate lines for each measure. Put the date first for time trends. Missing points break lines.' : current.kind === 'donut' ? 'Choose one or more dimensions and one numeric measure. Each complete dimension combination becomes a slice.' : 'Choose one or more dimensions and numeric measures. The first dimension groups the bars. Additional dimensions define the series.' }));
        const picker = measurePicker(current, model, catalog, selected, () => {
          render();
          focusPicker(body.querySelector('.tile-measure') || body.querySelector('[data-field-list=measures]'));
        }, canOpenModel);
        if (picker) body.append(picker);
        if (pivot) {
          if (!choicesByMode.has('raw')) choicesByMode.set('raw', fieldChoices(model, catalog, 'raw'));
          body.append(pivotFields(current, allowed, choicesByMode.get('raw'), target => {
            render();
            const control = body.querySelector('[data-pivot-field="' + target + '"]');
            if (target === 'swap') control.focus();
            else focusPicker(control);
          }));
        } else if (current.kind !== 'kpi') body.append(fieldList('Dimensions', 'dimensions', false, selected));
        if (!pivot && !current.measure) body.append(fieldList('Measures', 'measures', true));
        if (current.kind === 'kpi') body.append(comparisonEditor(current, refreshValidation));
        if (!stale) body.append(element('p', { className: 'hint', text: current.detailFields.length
          ? `Tile and drill-through use ${count} of 64 distinct source fields.`
          : 'No drill. Add optional drill-through columns to show contributing records.' }));
      }
    } else if (tab === 'filters') {
      const parameters = element('section'), filters = element('section'); body.append(parameters, filters);
      const optionalDraft = { ...modelDraft, scopes: modelDraft.scopes.filter(scope => scope.kind !== 'required' && scope.requirement !== 'optional') };
      if (optionalDraft.scopes.length) renderParameterValues(parameters, { draft: optionalDraft, catalog, force: true,
        requiredScopeIds: selected?.requiredScopeIds, onChange: () => { current.selections = optionalDraft.selections; }, onLoadDomain });
      renderReportFilters(filters, { draft: modelDraft, catalog, onChange: () => { current.reportFilters = modelDraft.reportFilters; refreshValidation(); }, onLoadDomain });
      body.prepend(element('p', { className: 'hint', text: 'These filters apply only to this tile. Required model slicers are controlled by the dashboard.' }));
    } else {
      const guidance = selected?.operation ? 'Viewers choose a component to see its raw contributing records. Choose columns that keep one row per record.'
        : pivot && selected?.aggregate === 'count_distinct' ? distinctDrillHint + '.'
        : current.measure ? 'Choose columns that keep one row per contributing record.' : 'Related columns can repeat contributing records.';
      body.append(element('p', { className: 'hint', text: stale ? 'Choose a measure to check the drill column limit.'
        : `${count} of 64 distinct source fields across this view and drill-through. ${guidance}` }));
      if (current.detailFields.length) {
        const clear = element('button', { type: 'button', className: 'ui-button', text: 'Turn off drill and clear columns' });
        clear.onclick = () => { current.detailFields = []; render(); tabbar.querySelector('[aria-selected=true]').focus(); };
        body.append(clear);
      } else body.append(element('p', { className: 'hint', text: 'No drill. Add a column to enable drill-through.' }));
      body.append(fieldList('Drill-through columns', 'detailFields'));
    }
    if (focusList) {
      const section = body.querySelector(`[data-field-list="${focusList}"]`);
      const target = section.querySelectorAll('.field-output')[focusIndex] || section.querySelector('input:enabled');
      if (target) target.focus();
      else focusPicker(body.querySelector('.tile-measure'));
    }
  }
  function close() {
    if (pending) return;
    if ((step > 1 || JSON.stringify(current) !== original)
        && !window.confirm(total > 1 ? 'Discard all unsaved tile changes?' : 'Discard changes to this tile?')) return;
    dialog.close();
  }
  const save = element('button', { type: 'button', className: 'ui-button primary', text: step < total ? 'Next repair' : saveLabel });
  save.onclick = async () => {
    if (pending) return;
    if (validate()) return;
    const edited = { ...current, title: current.title.trim() };
    if (step < total) {
      dialog.addEventListener('close', () => onNext(edited), { once: true });
      dialog.close();
      return;
    }
    pending = true;
    const unlock = lockForSave(dialog, save);
    try {
      await onSave(edited);
      dialog.close();
      focusAfterSave?.focus();
    }
    catch (failure) { error.textContent = failure.message; }
    finally { pending = false; unlock(); }
  };
  const heading = total > 1 ? `Repair tiles · ${step} of ${total}` : 'Configure tile';
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: heading }), icon('close', 'Close tile editor', close)]),
    element('div', { className: 'tile-basics' }, [element('label', { className: 'stack' }, ['Title', name]), type]), tabbar, body,
    element('footer', { className: 'ui-dialog__actions' }, [error, element('button', { type: 'button', className: 'ui-button', text: 'Cancel', attrs: { id: 'cancel-tile-edit' } }), save]));
  dialog.querySelector('#cancel-tile-edit').onclick = close;
  dialog.oncancel = event => { event.preventDefault(); close(); };
  dialog.addEventListener('close', () => { disposeSelects(dialog); dialog.remove(); }, { once: true });
  document.body.append(dialog); render(); dialog.showModal(); name.focus();
}
