import { element } from '#common/dom.js';
import { createIconButton } from '#common/ui.js';
import { modelSelect, disposeSelects } from '#model/select.js';
import { renderReportFilters, renderParameterValues } from '#model/filter-controls.js';
import { fieldLabel } from '#model/model-columns.js';
import { aggregateChoices } from './report-state.js';
import { timeDimensions } from './time-analysis.js';
import { renderTimeAnalysis } from './time-analysis-editor.js';
import { TILE_TYPES, tileErrors, fieldChoices, fieldKey } from './dashboard-state.js';

function icon(name, label, onClick, disabled = false) {
  const button = createIconButton({ icon: name, label, className: 'ui-button' }); button.onclick = onClick; button.disabled = disabled; return button;
}
export function openTileEditor({ tile, model, catalog, onSave, onLoadDomain }) {
  const current = structuredClone(tile), original = JSON.stringify(tile);
  current.selections ||= {};
  const modelDraft = { ...structuredClone(model.definition), fields: [], selections: current.selections, reportFilters: current.reportFilters };
  const dialog = element('dialog', { className: 'ui-dialog tile-editor', attrs: { 'aria-label': 'Configure analytics tile' } });
  const body = element('div', { className: 'tile-editor-body' });
  const error = element('p', { className: 'error-message', attrs: { role: 'alert' } });
  const name = element('input', { attrs: { maxlength: 128, 'aria-label': 'Tile title', placeholder: 'Name this view', autofocus: '' } }); name.value = current.title;
  name.oninput = () => { current.title = name.value; };
  const type = modelSelect('Analytics view', TILE_TYPES, current.kind, value => {
    current.kind = value;
    if (value === 'detail') { current.dimensions = []; current.measures = []; current.timeAnalysis = null; }
    if (value === 'kpi') { current.timeAnalysis = null; current.dimensions = []; current.measures = current.measures.slice(0, 1); }
    clearMissingTimeDimension();
    if (value === 'donut') current.measures = current.measures.slice(0, 1);
    render();
  });
  const tabbar = element('div', { className: 'editor-tabs ui-segmented', attrs: { role: 'tablist', 'aria-label': 'Tile configuration' } });
  let tab = 'fields', pending = false, invalid = false;
  function validate() {
    const problem = tileErrors(current).join(' ');
    if (error.textContent !== problem) error.textContent = problem;
    invalid = Boolean(problem);
    return !invalid;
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
  function fieldList(title, key, measure = false) {
    const host = element('section', { className: 'field-section' });
    host.append(element('h3', { text: title }));
    if (!choicesByMode.has(measure)) choicesByMode.set(measure, fieldChoices(model, catalog, '', measure));
    const choices = choicesByMode.get(measure);
    const selectHost = element('div');
    const select = modelSelect(`Add ${title.toLowerCase()}`, choices.map((field, index) => [String(index), field.label]), '', value => {
      const field = choices[Number(value)]; if (!field || current[key].length >= 64) return;
      const options = aggregateChoices(modelDraft, catalog, field);
      const aggregate = measure ? (options.find(([value]) => value === 'count')?.[0] || 'none') : 'none';
      if (current[key].some(f => fieldKey(f) === fieldKey(field) && f.aggregate === aggregate)) {
        invalid = true;
        error.textContent = 'That output is already selected. Choose another aggregation on the existing output before adding it again.';
        return;
      }
      current[key].push({ table: field.table, column: field.column, aggregate }); render();
    });
    selectHost.append(select); host.append(selectHost);
    if (key === 'dimensions' && timeDimensions(current, model, catalog).length > 1) host.append(element('p', { className: 'hint', text: 'Group one date dimension by a calendar period. Choosing another date returns the previous date to exact values.' }));
    current[key].forEach((field, index) => {
      const row = element('div', { className: 'field-output' });
      row.append(element('span', { text: fieldLabel(modelDraft, catalog, field) }));
      const dateDimension = key === 'dimensions' && timeDimensions({ dimensions: [field] }, model, catalog).length > 0;
      const grouped = current.timeAnalysis?.table === field.table && current.timeAnalysis?.column === field.column;
      if (dateDimension) {
        const grouping = modelSelect(`Dimension ${index + 1} group by`, [['none', 'Exact date / time'], ['day', 'Day'], ['week', 'Week'], ['month', 'Month'], ['year', 'Year']], grouped ? current.timeAnalysis.granularity : 'none', value => {
          if (value === 'none') { if (grouped) current.timeAnalysis = null; }
          else current.timeAnalysis = { timezone: 'UTC', weekStart: 'monday', comparison: 'none', runningTotal: false, ...current.timeAnalysis, table: field.table, column: field.column, granularity: value };
          render();
        });
        row.append(grouping);
      }
      if (measure) {
        const opts = aggregateChoices(modelDraft, catalog, field).filter(([value]) => value !== 'none' || model.definition.nodes.find(n => n.id === field.table)?.derivation?.kind === 'aggregate');
        row.append(modelSelect(`Measure ${index + 1} aggregation`, opts, field.aggregate, value => { field.aggregate = value; refreshValidation(); }));
      }
      const move = direction => { const [field] = current[key].splice(index, 1); current[key].splice(index + direction, 0, field); render(); };
      row.append(element('div', { className: 'actions' }, [icon('earlier', `Move ${title} ${index + 1} earlier`, () => move(-1), index === 0), icon('later', `Move ${title} ${index + 1} later`, () => move(1), index === current[key].length - 1), icon('close', `Remove ${title} ${index + 1}`, () => { current[key].splice(index, 1); clearMissingTimeDimension(); render(); })]));
      host.append(row);
      if (dateDimension && grouped) host.append(renderTimeAnalysis(current));
    });
    return host;
  }
  function render() {
    refreshValidation();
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
        body.append(element('p', { className: 'hint', text: current.kind === 'aggregate' ? 'Dimensions become GROUP BY columns. Measures calculate one value per group.' : current.kind === 'kpi' ? 'Choose one measure across all matching records.' : current.kind === 'line' ? 'The first dimension is the horizontal axis; remaining dimensions define separate lines for each measure. Move dimensions to change their roles. Put the date first for time trends. Missing points break lines.' : current.kind === 'donut' ? 'Choose one or more dimensions and one numeric measure. Each complete dimension combination becomes a slice.' : 'Choose one or more dimensions and numeric measures. The first dimension groups the bars. Additional dimensions define the series.' }));
        if (current.kind !== 'kpi') body.append(fieldList('Dimensions', 'dimensions'));
        body.append(fieldList('Measures', 'measures', true));
      }
      body.append(element('p', { className: 'hint', text: 'Results stream automatically into a bounded browser cache. Previews stop at row or memory limits. Browse locally, scrolling does not run another query. Refresh runs the query again. Choose Download full results to run the full query against a fresh snapshot.' }));

    } else if (tab === 'filters') {
      const parameters = element('section'), filters = element('section'); body.append(parameters, filters);
      const optionalDraft = { ...modelDraft, scopes: modelDraft.scopes.filter(scope => scope.kind !== 'required' && scope.requirement !== 'optional') };
      if (optionalDraft.scopes.length) renderParameterValues(parameters, { draft: optionalDraft, catalog, force: true, onChange: () => { current.selections = optionalDraft.selections; }, onLoadDomain });
      renderReportFilters(filters, { draft: modelDraft, catalog, onChange: () => { current.reportFilters = modelDraft.reportFilters; }, onLoadDomain });
      body.prepend(element('p', { className: 'hint', text: 'These filters apply only to this tile. Required model slicers are controlled by the dashboard.' }));
    } else body.append(element('p', { className: 'hint', text: 'Choose the raw columns shown after selecting a chart mark or aggregate value. Schemer adds the clicked group and measure filters automatically. Related detail fields can produce multiple rows per contributing record.' }), fieldList('Drill-through columns', 'detailFields'));
  }
  function close() {
    if (pending) return;
    if (JSON.stringify(current) !== original && !window.confirm('Discard changes to this tile?')) return;
    dialog.close();
  }
  const save = element('button', { type: 'button', className: 'ui-button primary', text: 'Apply & run' });
  save.onclick = async () => {
    if (pending || !validate()) return;
    current.title = current.title.trim();
    pending = true; save.disabled = true; body.inert = true;
    try { await onSave(current); dialog.close(); }
    catch (failure) { error.textContent = failure.message; }
    finally { pending = false; save.disabled = false; body.inert = false; }
  };
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: 'Configure tile' }), icon('close', 'Close tile editor', close)]),
    element('div', { className: 'tile-basics' }, [element('label', { className: 'stack' }, ['Title', name]), element('div', { className: 'stack' }, ['Analytics view', type])]), tabbar, body,
    element('footer', { className: 'ui-dialog__actions' }, [error, element('button', { type: 'button', className: 'ui-button', text: 'Cancel', attrs: { id: 'cancel-tile-edit' } }), save]));
  dialog.querySelector('#cancel-tile-edit').onclick = close;
  dialog.oncancel = event => { event.preventDefault(); close(); };
  dialog.addEventListener('close', () => { disposeSelects(dialog); dialog.remove(); }, { once: true });
  document.body.append(dialog); render(); dialog.showModal(); name.focus();
}
