import { summaryOf, refreshedSelections, staleModelMessage, viewerRequestSelections } from './dashboard-refresh.js';
import { DashboardStreams } from './dashboard-streams.js';
import { createTileGrid } from './tile-grid.js';
import { lostAccess, retryDelay } from './result-cache.js';
import { element } from '#common/dom.js';
import { requestJson } from '#common/http.js';
import { currentAccount, canAccessProduct, canAuthor } from '#common/accounts-session.js';
import { initializeUi, createIconButton, createIconElement } from '#common/ui.js';
import { installProductNavigation } from '#common/product-navigation.js';
import { confirmAction } from '#common/confirmation.js';
import { createProductAssistant } from '#common/model-assistant.js';
import { readExecution } from '#common/query-execution.js';
import { modelSelect, disposeSelects } from '#model/select.js';
import { renderParameterValues } from '#model/filter-controls.js';
import { newTile, dashboardUpdate } from './dashboard-state.js';
import { appliedFilterSummary, createSlicerDraft, missingValues } from './filter-summary.js';
import { openTileEditor } from './tile-editor.js';
import { openExpanded, openSql } from './result-viewer.js';

const $ = id => document.getElementById(id), API = '/api/v1/schemer/dashboards';
let dashboard, model, catalog, library = [], modelList = [], slicerDraft, slicersDirty = false, saving = false;
let slicerEditVersion = 0;
let filtersExpanded = false, author = false, modelAuthor = false;
let permissions = { edit: false, export: false, drill: false };
const selectionBody = (source = dashboard) => ({
  selections: permissions.edit ? source.selections : viewerRequestSelections(model.definition.scopes, source.selections),
});
function renderAccess() {
  for (const id of ['create-dashboard', 'welcome-create']) $(id).hidden = !author || !modelAuthor;
  for (const id of ['rename-dashboard', 'duplicate-dashboard', 'delete-dashboard', 'add-tile', 'manage-dashboard-filters', 'update-dashboard-model', 'review-dashboard-model']) $(id).hidden = !permissions.edit;
  document.querySelector('.model-link').hidden = !modelAuthor;
  if (!author) {
    $('empty-dashboard').querySelector('small').textContent = 'YOUR REPORT LIBRARY';
    $('empty-dashboard').querySelector('h1').textContent = 'Reports shared with you';
    $('empty-dashboard').querySelector('p').textContent = 'Your administrator can assign reports through your roles. Shared dashboards will appear here when access is granted.';
  }
}
let libraryRequest, contextRequest, planRequest, deferredOpen, deferredRun, retryTimer, retryAt = 0;
const session = new AbortController();
const labels = new Map();
const message = text => { $('notice').textContent = text; };
const streams = new DashboardStreams({
  changed: id => grid.schedule(id),
  running: running => { $('stop-dashboard').hidden = !running; },
  denied: error => revoke(error),
  busy: reportBusy, verify: verifyScope,
});
const grid = createTileGrid($('tile-grid'), streams, {
  edit: editTile, move: moveTile, duplicate: duplicateTile,
  remove: deleteTile, sql: showTileSql, expand, retry: runTile,
});

function currentView() {
  return { dashboard, permissions, url: `${API}/${encodeURIComponent(dashboard.id)}`,
    body: { expectedRevision: dashboard.revision, ...selectionBody() } };
}

const assistant = createProductAssistant({
  trigger: $('ai-assistant-button'), getSubjectId: () => dashboard?.id || null,
  api: '/api/v1/schemer/ai', productLabel: 'Schemer', subjectLabel: 'dashboard',
  subjectKey: 'dashboardId', subjectQueryKey: 'dashboard_id', revisionKey: 'dashboardRevision',
  title: 'Dashboard assistant', emptyTitle: 'Explore this dashboard',
  emptyDescription: 'Ask about saved tiles and report results, or describe a dashboard change. Available actions follow your dashboard access.',
  examplePrompts: ['Explain this dashboard and its tiles.', 'What do the results in this dashboard show?', 'Suggest a useful new tile for this dashboard.'],
  resultOperations: ['execute_tile', 'drill_tile', 'parameter_values'],
  resultPrompt: ({ payload }) => payload.operation === 'parameter_values'
    ? `Look up current values for exposed filter ${payload.action?.args?.scopeId || 'this filter'} and explain the choices. The values may have changed since the earlier lookup.`
    : `Rerun tile ${payload.action?.args?.tileId || 'the saved tile'} on this dashboard and explain its current results. The data may have changed since the earlier run.`,
  permissionScopeNote: 'Your dashboard access determines which actions appear here. Assistant settings cannot grant author, export, or drill rights.',
  getAvailableActions: actions => actions.filter(action => (permissions.edit || !action.mutates) && (permissions.export || !action.requiresExport) && (permissions.drill || !action.requiresDrill)).map(action => action.id),
  onSubjectChanged: async id => {
    if (id !== dashboard?.id) return;
    const origin = dashboard;
    const result = await readLibrary();
    if (!result) return 'The dashboard library could not be refreshed.';
    if (dashboard !== origin || session.signal.aborted) return;
    if (slicersDirty || saving) return 'The saved dashboard changed. Your current filter choices are preserved. Apply or discard them before reloading.';
    if (library.some(item => item.id === id)) {
      await openDashboard(id);
      return 'Dashboard refreshed with the assistant’s saved changes.';
    }
    clearView();
    if (library.length) await openDashboard(library[0].id);
    else { $('empty-dashboard').hidden = false; history.replaceState(null, '', '/schemer'); }
    return 'The saved dashboard was deleted. Choose another dashboard to continue.';
  },
});
function icon(name, label, callback, disabled = false) { const button = createIconButton({ icon: name, label, className: 'ui-button' }); button.disabled = disabled; button.onclick = event => { event.stopPropagation(); callback(); }; return button; }
function requiredSelections(source, values = {}) { return Object.fromEntries(source.definition.scopes.filter(s => s.kind === 'required' && s.requirement !== 'optional' && values[s.id]).map(s => [s.id, structuredClone(values[s.id])])); }
function missingSlicers() { return missingValues(slicerDraft); }
function stopRuns({ keepCache = false } = {}) {
  deferredRun = null;
  planRequest?.abort();
  streams.stop(keepCache);
}

// A single admission deadline covers all report reads. Expiry only enables
// controls. The user decides whether to issue another request.
function syncCapacity() {
  const remaining = retryAt - Date.now();
  for (const button of document.querySelectorAll('.dashboard-link, .report-retry')) button.disabled = remaining > 0;
  for (const id of ['refresh-dashboard', 'apply-slicers', 'update-dashboard-model']) $(id).disabled = saving || remaining > 0;
  clearTimeout(retryTimer);
  if (remaining > 0) retryTimer = setTimeout(syncCapacity, Math.min(remaining, 2147483647));
  else retryAt = 0;
}
function holdCapacity(error) {
  if (error.held) return;
  error.held = true;
  const delay = error.retryAfterMs ?? retryDelay(error.retryAfter);
  retryAt = Math.max(retryAt, Date.now() + delay + Math.floor(100 + Math.random() * 400));
  syncCapacity();
}
async function reportRead(url, options) {
  if (Date.now() < retryAt) throw Object.assign(new Error('Reports are busy. Try again shortly.'), { busy: true, held: true });
  try { return await requestJson(url, options); }
  catch (error) {
    if (!options.signal?.aborted && error.status === 503 && error.code === 'report_capacity_exceeded') {
      error.busy = true;
      holdCapacity(error);
    }
    throw error;
  }
}
function retryMessage(text, retry, host = $('notice')) {
  host.textContent = text;
  const button = element('button', { type: 'button', className: 'ui-button compact report-retry', text: 'Retry' });
  button.disabled = Date.now() < retryAt;
  button.onclick = () => {
    if (button.parentNode !== host || document.hidden || Date.now() < retryAt) return;
    retry();
  };
  host.append(button);
}
function reportBusy(error, id, selection) {
  holdCapacity(error);
  if (selection) return;
  const origin = dashboard;
  retryMessage('Reports are busy. Your filters are unchanged.', () => {
    if (dashboard !== origin || saving || slicersDirty) return;
    message('');
    if (!id) void refreshDashboard();
    else void runTile(origin.tiles.find(tile => tile.id === id));
  });
}

function checkLeave() { return !slicersDirty || window.confirm('Discard unapplied slicer changes?'); }
function setSaving(value) {
  saving = value;
  for (const id of ['create-dashboard', 'welcome-create', 'rename-dashboard', 'duplicate-dashboard', 'delete-dashboard', 'manage-dashboard-filters', 'add-tile', 'apply-slicers', 'refresh-dashboard', 'update-dashboard-model']) $(id).disabled = value;
  if (retryAt) syncCapacity();
}
async function persistDashboard(original, source, patch) {
  const optionalFilters = patch.optionalFilters || original.optionalFilters || [];
  const allowed = source ? new Set([...optionalFilters, ...source.definition.scopes.filter(scope => scope.kind === 'required' && scope.requirement !== 'optional').map(scope => scope.id)]) : null;
  const selections = Object.fromEntries(Object.entries(patch.selections || original.selections).filter(([id]) => !allowed || allowed.has(id)));
  const saved = await requestJson(`${API}/${original.id}`, { method: 'PUT', body: dashboardUpdate(original, { ...patch, optionalFilters, selections }) })
    .catch(error => { if (dashboard === original && lostAccess(error)) revoke(error); throw error; });
  if (dashboard !== original) return saved;
  planRequest?.abort();
  // PUT returns the document only. Never carry rows across that revision
  // without confirming its live connection, column grants and permissions.
  const view = streams.view;
  if (view && streams.main.size && saved.tiles.length) {
    try { await verifyScope(view, session.signal, saved.revision); }
    catch (error) {
      if (dashboard !== original) return saved;
      if (lostAccess(error)) { revoke(error); return saved; }
      if (view === streams.view) {
        clearView();
        retryMessage('Dashboard saved. Reload to verify access before showing results.', () => openDashboard(saved.id));
        return saved;
      }
    }
    if (dashboard !== original) return saved;
  }
  dashboard = saved;
  if (streams.view) streams.saved(original, currentView());
  if (saved.name !== original.name || saved.tiles.length !== original.tiles.length) {
    library = library.map(item => item.id === saved.id ? summaryOf(saved) : item);
    renderLibrary(); renderHeading();
  }
  return saved;
}
async function update(patch) {
  if (saving) throw new Error('A dashboard change is still saving. Try again shortly.');
  const original = dashboard, source = model;
  setSaving(true);
  try {
    return await persistDashboard(original, source, patch);
  } finally { setSaving(false); }
}
function renderLibrary() {
  const host = $('dashboard-list');
  const previous = [...host.children];
  const buttons = new Map(previous.map(button => [button.dataset.id, button]));
  let reveal;
  const ids = new Set(library.map(item => item.id));
  for (const [id, button] of buttons) if (!ids.has(id)) button.remove();
  library.forEach(({ id, name, tileCount }, index) => {
    let button = buttons.get(id);
    if (!button) {
      button = element('button', { type: 'button', className: 'dashboard-link', dataset: { id } },
        [createIconElement('schemer'), element('span', {}, [element('strong'), element('small')])]);
      button.onclick = () => { if (!saving && checkLeave()) void openDashboard(id); };
    }
    const title = button.querySelector('strong'), count = button.querySelector('small');
    const text = `${tileCount} tile${tileCount === 1 ? '' : 's'}`;
    const renamed = title.textContent !== name;
    if (renamed) title.textContent = name;
    if (count.textContent !== text) count.textContent = text;
    if (id === dashboard?.id) {
      if (renamed || previous[index] !== button || !button.hasAttribute('aria-current')) reveal = button;
      button.setAttribute('aria-current', 'page');
    } else button.removeAttribute('aria-current');
    button.disabled = Date.now() < retryAt;
    if (host.children[index] !== button) host.insertBefore(button, host.children[index] || null);
  });
  if (!library.length) host.append(element('p', { className: 'hint', text: author ? 'Your saved dashboards appear here.' : 'No reports have been shared with you yet.' }));
  // Move only the library. Refreshes must preserve manual browsing and page position.
  if (reveal) {
    const link = reveal.getBoundingClientRect(), list = host.getBoundingClientRect();
    const inset = parseFloat(getComputedStyle(host).paddingLeft);
    const offset = (start, end) => Math.min(0, link[start] - list[start] - inset)
      || Math.max(0, link[end] - list[end] + inset);
    host.scrollBy(offset('left', 'right'), offset('top', 'bottom'));
  }
}
function renderHeading() {
  renderAccess();
  $('dashboard-name').textContent = dashboard.name;
  $('dashboard-source').textContent = model ? `${model.name} · ${model.database}.${model.namespace}` : 'Model unavailable';
  $('dashboard-status').textContent = `${dashboard.tiles.length} ${dashboard.tiles.length === 1 ? 'tile' : 'tiles'} · ${permissions.edit ? 'Editing' : 'View only'}`;
}
function modelNeedsUpdate() { return !!model && model.revision !== dashboard?.modelRevision; }
function renderModelUpdate() {
  const stale = modelNeedsUpdate();
  $('model-update').hidden = !stale || !permissions.edit;
  if (!stale) return;
  $('model-update-message').textContent = `This dashboard uses ${model.name} v${dashboard.modelRevision}; v${model.revision} is available. Updating validates every tile and slicer before saving.`;
  $('review-dashboard-model').href = `/schemoo?model=${encodeURIComponent(model.id)}`;
  $('update-dashboard-model').textContent = `Update to v${model.revision}`;
}
function renderSlicers() {
  disposeSelects($('slicers'));
  slicerDraft = createSlicerDraft(model, dashboard);
  renderParameterValues($('slicers'), { draft: slicerDraft, catalog, force: true, optionalSelectionLabel: 'Activate', onLoadDomain: loadDomainOptions, onChange: () => {
    slicerEditVersion += 1;
    const status = $('slicer-status'), pending = 'Filters changed. Apply to update every tile.';
    if (status.textContent !== pending) status.textContent = pending;
    if (slicersDirty) return;
    slicersDirty = true; stopRuns(); renderTiles();
    if (retryAt) message('');
    $('apply-slicers').classList.add('primary');
    renderFilterDisclosure();
  } });
  renderAppliedFilters();
}
function renderAppliedFilters() {
  $('apply-slicers').classList.remove('primary');
  const missing = missingSlicers(); $('slicer-status').textContent = missing.length ? `Choose ${missing.join(', ')} to load data.` : '';
  if (missing.length) filtersExpanded = true;
  $('apply-slicers').hidden = !slicerDraft.scopes.length;
  renderFilterDisclosure();
}
function renderFilterDisclosure() {
  $('slicer-panel').hidden = !filtersExpanded;
  $('toggle-dashboard-filters').setAttribute('aria-expanded', String(filtersExpanded));
  $('toggle-dashboard-filters').title = filtersExpanded ? 'Collapse dashboard filters' : 'Expand dashboard filters';
  $('filter-summary').hidden = filtersExpanded;
  const applied = appliedFilterSummary(slicerDraft.scopes, dashboard.selections, labels);
  $('filter-summary').replaceChildren(element('span', { className: 'hint', text: applied.length ? 'Applied' : 'No filters applied' }),
    ...applied.slice(0, 3).map(text => element('span', { className: 'filter-summary-chip', text, attrs: { title: text } })));
  if (applied.length > 3) $('filter-summary').append(element('span', { className: 'hint', text: `+${applied.length - 3} more`, attrs: { title: applied.slice(3).join('\n') } }));
  if (slicersDirty) $('filter-summary').append(element('span', { className: 'filter-summary-pending', text: 'Unapplied changes' }));
}
function loadDomainOptions(context) {
  const controller = new AbortController();
  const report = dashboard;
  const task = domainOptions(context, controller.signal).catch(error => {
    if (!controller.signal.aborted && report === dashboard && lostAccess(error)) revoke(error);
    throw error;
  });
  task.abort = () => controller.abort();
  return task;
}
async function domainOptions(context, signal) {
  const origin = model, report = dashboard;
  const authoring = !!context.draft, domain = context.domain || context.input?.domain;
  const binding = authoring ? { definition: origin.definition, domain } : { scopeId: context.scope.id, alternativeId: context.alternative.id, parameterId: context.input.id };
  const response = await reportRead(permissions.edit && modelAuthor ? `/api/v1/schemoo/models/${origin.id}/${authoring ? 'domain-values' : 'parameter-values'}` : `${API}/${dashboard.id}/parameter-values`, { method: 'POST', signal, body: { expectedRevision: origin.revision, ...binding, search: context.search, consoleId: `con_${crypto.randomUUID().replaceAll('-', '')}` } });
  const result = Array.isArray(response.rows) ? response : await readExecution(response, { signal });
  if (signal.aborted || dashboard !== report || model !== origin) return [];
  const hasLabel = domain?.hasLabel ?? (domain?.labelColumn && domain.labelColumn !== domain.column);
  const options = result.rows.filter(row => row[0] !== null).map(row => ({ value: row[0], label: String(hasLabel ? row[1] ?? row[0] : row[0]), description: hasLabel ? String(row[0]) : '' }));
  if (!authoring && hasLabel) {
    const choices = labels.get(context.input) || new Map();
    for (const option of options) choices.set(option.value, option.label);
    while (choices.size > 200) choices.delete(choices.keys().next().value);
    labels.set(context.input, choices);
  }
  return options;
}

function renderTiles() {
  const placeholder = slicersDirty ? 'Apply your filters to load this tile.'
    : modelNeedsUpdate() ? 'Waiting for a model update.'
    : missingSlicers().length ? 'Set the required filters to load this tile.' : 'Open or refresh to load this tile.';
  grid.reconcile(dashboard.tiles, permissions.edit, permissions.edit ? dashboard.modelId : null, placeholder);
}

function readyToRun() {
  if (!dashboard || Date.now() < retryAt) return false;
  if (!model || model.revision !== dashboard.modelRevision) { message(staleModelMessage(permissions.edit)); return false; }
  if (slicersDirty) { message('Apply the dashboard slicers first.'); return false; }
  const missing = missingSlicers(); if (missing.length) { $('slicer-status').textContent = `Choose ${missing.join(', ')} to load data.`; return false; }
  return true;
}
function runTile(tile) {
  if (!tile || !readyToRun()) return;
  // A viewer grant can change without a new dashboard revision. Replace
  // all sibling caches together from a fresh authorized snapshot.
  if (!permissions.edit) return refreshDashboard();
  return streams.run(currentView(), tile);
}
function runAll(authorized = false) {
  if (dashboard && Date.now() < retryAt) {
    reportBusy({ held: true });
    return;
  }
  if (!readyToRun() || !dashboard.tiles.length) return;
  if (document.hidden) { deferredRun = dashboard; return; }
  deferredRun = null;
  if (!permissions.edit && !authorized) return refreshDashboard();
  return streams.all(currentView());
}
function expand(tile) {
  if (!readyToRun()) return;
  if (!streams.main.has(tile.id)) {
    void runTile(tile);
    if (!streams.main.has(tile.id)) return;
  }
  openExpanded({ tile, modelId: permissions.edit ? dashboard.modelId : null, canExport: permissions.export,
    verifyExport: permissions.edit ? verifyExport : null, canDrill: permissions.drill, canViewSql: permissions.edit, cache: streams.main.get(tile.id),
    createDrillCache: (selection, refresh) => streams.drill(tile, selection, refresh),
    hideDrill: cache => streams.hideDrill(cache), retryAt: () => retryAt, onRefresh: () => void runTile(tile) });
}

async function showTileSql(tile) {
  if (!permissions.edit || !readyToRun()) return;
  const plan = streams.main.get(tile.id)?.plan;
  if (plan?.sql) { openSql(plan, `${tile.title} · executed SQL`); return; }
  planRequest?.abort();
  const controller = planRequest = new AbortController(), origin = dashboard;
  try {
    const generated = await reportRead(`${API}/${origin.id}/tiles/${encodeURIComponent(tile.id)}/plan`,
      { method: 'POST', body: { expectedRevision: origin.revision }, signal: controller.signal });
    if (!controller.signal.aborted && origin === dashboard) openSql(generated, `${tile.title} · generated SQL`);
  } catch (error) {
    if (controller.signal.aborted || origin !== dashboard) return;
    if (lostAccess(error)) revoke(error);
    else message(error.message);
  }
}

const contextUrl = id => `${API}/${encodeURIComponent(id)}/context?includeDashboard=true`;
function sourceChanged() {
  return Object.assign(new Error('Report access or its data source changed. Reload to continue.'), { code: 'report_source_mismatch' });
}
async function verifyScope(view, signal, revision = view.dashboard.revision) {
  const context = await reportRead(contextUrl(view.dashboard.id), { signal });
  signal.throwIfAborted();
  const next = context.dashboard;
  if (view !== streams.view || view.dashboard !== dashboard) throw new DOMException('Report replaced', 'AbortError');
  if (!next || next.id !== dashboard.id || next.ownerId !== dashboard.ownerId || next.revision !== revision
    || next.modelId !== dashboard.modelId || next.modelRevision !== dashboard.modelRevision
    || context.model?.id !== model.id || context.model.revision !== model.revision
    || context.model.connectionId !== model.connectionId || !context.catalog?.connectionId
    || !Number.isInteger(context.catalog.connectionRevision) || !Array.isArray(context.catalog.tables)
    || ['connectionId', 'connectionRevision', 'database', 'namespace', 'fingerprint'].some(key => context.catalog[key] !== catalog[key])
    // Live column privileges can change without changing the schema fingerprint.
    || JSON.stringify(context.catalog.tables) !== JSON.stringify(catalog.tables)
    || !Array.isArray(context.model.definition?.scopes)
    || JSON.stringify(context.model.definition.scopes) !== JSON.stringify(model.definition.scopes)
    || ['edit', 'export', 'drill'].some(key => context.permissions?.[key] !== permissions[key])) throw sourceChanged();
}
async function verifyExport(cache, signal) {
  if (cache.disposed || !permissions.edit || !permissions.export || !streams.view) return false;
  try {
    await verifyScope(streams.view, signal);
    return !cache.disposed && !signal.aborted;
  } catch (error) {
    if (cache.disposed || signal.aborted) return false;
    if (lostAccess(error)) { revoke(error); return false; }
    throw error;
  }
}
function refreshDashboard() {
  if (dashboard && !saving && checkLeave() && Date.now() >= retryAt) return openDashboard(dashboard.id, true);
}
async function updateDashboardModel() {
  const origin = dashboard;
  if (!origin || saving) return;
  setSaving(true); message('Validating this dashboard against the current model…');
  try {
    const context = await reportRead(contextUrl(origin.id), { signal: session.signal });
    if (dashboard !== origin) return;
    if (!context.permissions.edit) { revoke({ status: 403 }); return; }
    if (context.dashboard.revision !== origin.revision) throw new Error('This dashboard changed. Refresh before updating.');
    const source = model = context.model;
    catalog = context.catalog; permissions = context.permissions;
    if (source.revision !== origin.modelRevision) {
      await stopRuns();
      const eligible = new Set(source.definition.scopes.filter(scope => scope.requirement === 'optional').map(scope => scope.id));
      const optionalFilters = (origin.optionalFilters || []).filter(id => eligible.has(id));
      const allowedSelections = new Set([...optionalFilters, ...source.definition.scopes.filter(scope => scope.kind === 'required' && scope.requirement !== 'optional').map(scope => scope.id)]);
      const selections = Object.fromEntries(Object.entries(origin.selections).filter(([id]) => allowedSelections.has(id)));
      const saved = await requestJson(`${API}/${origin.id}`, { method: 'PUT', body: dashboardUpdate(origin, { modelRevision: source.revision, optionalFilters, selections }) });
      if (dashboard?.id !== origin.id) return;
      dashboard = saved; library = library.map(item => item.id === saved.id ? summaryOf(saved) : item);
    }
    slicersDirty = false; labels.clear(); renderLibrary(); renderHeading(); renderModelUpdate(); renderSlicers(); renderTiles();
    message('Dashboard updated to the current model.'); await runAll();
  } catch (error) {
    if (dashboard?.id === origin.id) {
      if (lostAccess(error)) { revoke(error); return; }
      renderHeading(); renderModelUpdate();
      message(`Dashboard was not updated. ${error.message}`);
    }
  } finally { setSaving(false); }
}
function editTile(tile) {
  if (!model || saving) return;
  openTileEditor({ tile, model, catalog, onLoadDomain: loadDomainOptions, onSave: async edited => {
    const tiles = dashboard.tiles.some(t => t.id === edited.id) ? dashboard.tiles.map(t => t.id === edited.id ? edited : t) : [...dashboard.tiles, edited];
    const saved = await update({ tiles });
    if (saved !== dashboard) return;
    renderTiles();
    if (!streams.main.has(edited.id)) void runTile(saved.tiles.find(item => item.id === edited.id));
  } });
}
async function moveTile(index, offset) {
  try {
    const tiles = [...dashboard.tiles], [tile] = tiles.splice(index, 1);
    tiles.splice(index + offset, 0, tile);
    if (await update({ tiles }) === dashboard) renderTiles();
  } catch (error) { if (dashboard) message(error.message); }
}
async function duplicateTile(tile) {
  try {
    const copied = { ...structuredClone(tile), id: crypto.randomUUID(), title: `${tile.title.slice(0, 120)} copy` };
    if (await update({ tiles: [...dashboard.tiles, copied] }) !== dashboard) return;
    renderTiles(); void runTile(copied);
  } catch (error) { if (dashboard) message(error.message); }
}
async function deleteTile(tile) {
  await confirmAction({ title: 'Delete tile?', message: `Remove “${tile.title}” from this dashboard?`, details: 'The model and database data are kept.', confirmLabel: 'Delete tile', onConfirm: async () => {
    if (await update({ tiles: dashboard.tiles.filter(t => t.id !== tile.id) }) === dashboard) renderTiles();
  } });
}
function clearView() {
  contextRequest?.abort(); contextRequest = null;
  deferredOpen = null;
  stopRuns(); grid.clear(); labels.clear();
  // The first dashboard can finish loading while the product guide is open.
  for (const dialog of document.querySelectorAll('dialog[open]:not(#quick-start-dialog)')) {
    disposeSelects(dialog); dialog.close();
  }
  dashboard = model = catalog = slicerDraft = null;
  slicersDirty = filtersExpanded = false;
  permissions = { edit: false, export: false, drill: false };
  const trigger = $('ai-assistant-button');
  if (trigger.getAttribute('aria-expanded') === 'true') trigger.click();
  trigger.disabled = true;
  void assistant.subjectChanged();
  document.querySelector('.model-ai-messages')?.replaceChildren();
  disposeSelects($('slicers')); $('slicers').replaceChildren();
  $('filter-summary').replaceChildren();
  $('filter-summary').hidden = $('slicer-panel').hidden = $('dashboard-content').hidden = true;
  $('toggle-dashboard-filters').setAttribute('aria-expanded', 'false');
  $('dashboard-name').textContent = $('dashboard-source').textContent = $('dashboard-status').textContent = '';
  $('tile-grid').inert = $('slicers').inert = false;
  setSaving(false);
}
function revoke(error, id = dashboard?.id) {
  const expired = error.status === 401 || ['session_expired', 'authentication_required'].includes(error.code);
  // A list read started before a denial cannot reintroduce the old name.
  if (libraryRequest) libraryRequest.revokedId = id;
  if (expired) {
    libraryRequest?.abort();
    $('library-notice').replaceChildren();
  }
  clearView();
  library = expired ? [] : library.filter(item => item.id !== id);
  if (expired) { author = modelAuthor = false; modelList = []; session.abort(); }
  renderAccess(); renderLibrary();
  $('empty-dashboard').hidden = true;
  if (expired) {
    message('Your session expired. Sign in again to view reports.');
    $('notice').append(element('a', { className: 'ui-button', text: 'Sign in', attrs: { href: '/login' } }));
  } else if (id && ['report_source_mismatch', 'report_connection_changed', 'model_source_changed'].includes(error.code)) {
    retryMessage('Report access or its data source changed. Reload to continue.', () => openDashboard(id));
  } else if (error.code === 'report_access_ambiguous') message(error.message);
  else message(error.status === 404 ? 'Dashboard not found. It may have been removed.'
    : 'This dashboard is no longer available to your account. Ask your administrator to check your access.');
}

async function openDashboard(id, refresh = false) {
  if (session.signal.aborted || (contextRequest?.dashboardId === id && !contextRequest.signal.aborted)) return;
  if (Date.now() < retryAt) {
    retryMessage('Reports are busy. Try again shortly.', () => openDashboard(id, refresh));
    return;
  }
  if (document.hidden && !refresh) { deferredOpen = id; return; }
  const origin = dashboard, previousModel = model, wasViewer = !permissions.edit;
  if (refresh) {
    stopRuns({ keepCache: true });
    setSaving(true);
    $('tile-grid').inert = $('slicers').inert = true;
  } else {
    clearView();
    $('empty-dashboard').hidden = true;
  }
  const controller = contextRequest = new AbortController();
  controller.dashboardId = id;
  message(refresh ? 'Refreshing dashboard…' : 'Loading dashboard…');
  try {
    const context = await reportRead(contextUrl(id), { signal: controller.signal });
    if (controller.signal.aborted || contextRequest !== controller || (refresh && dashboard !== origin)) return;
    const next = context.dashboard;
    if (next?.id !== id || !context.model || next.modelId !== context.model.id || !context.permissions
      || (refresh && next.ownerId !== origin.ownerId)) throw sourceChanged();
    stopRuns(); labels.clear();
    permissions = { ...context.permissions, edit: author && context.permissions.edit };
    dashboard = refresh && wasViewer && !permissions.edit
      ? { ...next, selections: refreshedSelections(origin, previousModel, next, context.model) } : next;
    model = context.model; catalog = context.catalog; slicersDirty = false;
    if (library.some(item => item.id === id)) library = library.map(item => item.id === id ? summaryOf(next) : item);
    else library.push(summaryOf(next));
    $('ai-assistant-button').disabled = false;
    void assistant.subjectChanged();
    $('empty-dashboard').hidden = true; $('dashboard-content').hidden = false;
    history.replaceState(null, '', `/schemer?dashboard=${encodeURIComponent(id)}`);
    renderLibrary(); renderHeading(); renderModelUpdate(); renderSlicers(); renderTiles();
    message('');
    if (modelNeedsUpdate()) message(staleModelMessage(permissions.edit));
    else void runAll(true);
  } catch (error) {
    if (controller.signal.aborted || contextRequest !== controller) return;
    if (lostAccess(error)) { revoke(error, id); return; }
    const text = error.busy ? 'Reports are busy. Try again shortly.'
      : refresh ? error.message : `The source model could not be loaded. ${error.message}`;
    retryMessage(text, () => {
      if (refresh) { if (dashboard === origin) void refreshDashboard(); }
      else if (!dashboard) void openDashboard(id);
    });
  } finally {
    if (contextRequest === controller) {
      contextRequest = null;
      $('tile-grid').inert = $('slicers').inert = false;
      if (refresh) setSaving(false);
    }
  }
}
async function dashboardDialog(mode = 'create') {
  if (saving || !checkLeave()) return;
  if (mode === 'create') {
    setSaving(true);
    try {
      modelList = (await requestJson('/api/v1/schemoo/models', { signal: session.signal })).models;
      if (!modelList.length) { message('Create a Schemoo model before creating a dashboard.'); return; }
    } catch (error) { if (!session.signal.aborted) message(error.message); return; }
    finally { setSaving(false); }
  }
  const title = mode === 'rename' ? 'Rename dashboard' : mode === 'duplicate' ? 'Duplicate dashboard' : 'Create dashboard';
  const dialog = element('dialog', { className: 'ui-dialog dashboard-dialog', attrs: { 'aria-label': title } });
  let modelId = mode === 'create' ? '' : dashboard.modelId;
  const name = element('input', { attrs: { 'aria-label': 'Dashboard name', maxlength: 128, placeholder: 'e.g. Workforce overview' } }); name.value = mode === 'rename' ? dashboard.name : mode === 'duplicate' ? `${dashboard.name.slice(0, 120)} copy` : '';
  const error = element('p', { className: 'error-message', attrs: { role: 'alert' } });
  const body = element('div', { className: 'dialog-form' }, [element('label', { className: 'stack' }, ['Dashboard name', name])]);
  let pending = false, invalid = false;
  function validate() {
    const missingName = !name.value.trim();
    const problem = missingName && !modelId ? 'Enter a name and choose a model.'
      : missingName ? 'Enter a dashboard name.' : !modelId ? 'Choose a model.' : '';
    if (error.textContent !== problem) error.textContent = problem;
    invalid = Boolean(problem);
    return !invalid;
  }
  name.oninput = () => { if (invalid) validate(); };
  if (mode === 'create') body.append(modelSelect('Schemoo model', modelList.map(m => [m.id, m.name]), '', value => {
    modelId = value;
    if (invalid) validate();
  }), element('p', { className: 'hint', text: 'Every tile uses this model. Required filters become shared dashboard slicers.' }));
  const submit = element('button', { type: 'button', className: 'ui-button primary', text: mode === 'rename' ? 'Save name' : title });
  submit.onclick = async () => {
    if (pending || !validate()) return;
    pending = true; submit.disabled = true;
    try {
      let saved;
      if (mode === 'rename') {
        saved = await update({ name: name.value.trim() });
        if (dashboard !== saved) return;
        renderTiles();
      } else {
        const source = mode === 'duplicate' ? model : await requestJson(`/api/v1/schemoo/models/${modelId}`);
        saved = await requestJson(API, { method: 'POST', body: { name: name.value.trim(), modelId, modelRevision: source.revision,
          optionalFilters: mode === 'duplicate' ? dashboard.optionalFilters || [] : [],
          selections: mode === 'duplicate' ? dashboard.selections : requiredSelections(source, source.explore?.selections),
          tiles: mode === 'duplicate' ? dashboard.tiles : [] } });
        if (session.signal.aborted || !dialog.open) return;
        library.push(summaryOf(saved));
      }
      dialog.close(); if (mode !== 'rename') await openDashboard(saved.id);
    } catch (failure) { error.textContent = failure.message; }
    finally { pending = false; submit.disabled = false; }
  };
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: title }), icon('close', 'Close dashboard dialog', () => { if (!pending) dialog.close(); })]), body, element('footer', { className: 'ui-dialog__actions' }, [error, submit]));
  dialog.oncancel = event => { if (pending) event.preventDefault(); };
  dialog.onclose = () => { disposeSelects(dialog); dialog.remove(); };
  document.body.append(dialog); dialog.showModal(); name.focus();
}
function manageDashboardFilters() {
  if (!model || !checkLeave()) return;
  if (saving || modelNeedsUpdate()) { if (modelNeedsUpdate()) message('Update the dashboard model before changing its available filters.'); return; }
  const origin = dashboard, source = model;
  const available = source.definition.scopes.filter(scope => scope.requirement === 'optional');
  const selected = new Set(origin.optionalFilters || []);
  const dialog = element('dialog', { className: 'ui-dialog dashboard-dialog', attrs: { 'aria-label': 'Choose dashboard filters' } });
  const body = element('div', { className: 'dialog-form dashboard-filter-options' });
  body.append(element('p', { className: 'hint', text: 'Choose which optional model filters viewers may activate. Inactive filters do not affect dashboard queries.' }));
  if (!available.length) body.append(element('p', { className: 'empty-state', text: 'This model has no optional dashboard filters. Mark a model filter optional in Schemoo first.' }));
  for (const scope of available) {
    const checkbox = element('input', { attrs: { type: 'checkbox', 'aria-label': `Offer ${scope.label || scope.id}` } }); checkbox.checked = selected.has(scope.id);
    checkbox.onchange = () => { if (checkbox.checked) selected.add(scope.id); else selected.delete(scope.id); };
    body.append(element('label', { className: 'dashboard-filter-option' }, [checkbox, element('span', {}, [element('strong', { text: scope.label || scope.id }), element('small', { text: scope.kind === 'required' ? 'Always evaluated when active' : 'Evaluated when active and its source participates' })])]));
  }
  const error = element('p', { className: 'error-message', attrs: { role: 'alert' } });
  const save = element('button', { type: 'button', className: 'ui-button primary', text: 'Save available filters' });
  let pending = false;
  save.onclick = async () => {
    if (pending || saving) return;
    if (dashboard !== origin || model !== source) { error.textContent = 'This dashboard changed. Close this dialog and reopen its filters.'; return; }
    pending = true; setSaving(true); save.disabled = true; body.inert = true; error.textContent = '';
    let saved;
    try {
      const optionalFilters = available.map(scope => scope.id).filter(id => selected.has(id));
      const optionalIds = new Set(available.map(scope => scope.id));
      const selections = Object.fromEntries(Object.entries(origin.selections).filter(([id]) => !optionalIds.has(id) || selected.has(id)));
      await stopRuns();
      if (!dialog.open) return;
      if (dashboard !== origin || model !== source) { error.textContent = 'This dashboard changed. Close this dialog and reopen its filters.'; return; }
      saved = await persistDashboard(origin, source, { optionalFilters, selections });
      if (dashboard !== saved || !dialog.open) return;
      slicersDirty = false; renderSlicers(); renderTiles(); dialog.close(); message('Available dashboard filters saved.');
    } catch (failure) { error.textContent = failure.message; }
    finally { pending = false; setSaving(false); save.disabled = false; body.inert = false; }
    if (saved && dashboard === saved) {
      try { await runAll(); }
      catch (failure) { if (dashboard === saved) message(failure.message); }
    }
  };
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: 'Dashboard filters' }), icon('close', 'Close dashboard filters', () => { if (!pending) dialog.close(); })]), body,
    element('footer', { className: 'ui-dialog__actions' }, [error, element('button', { type: 'button', className: 'ui-button', text: 'Cancel' }), save]));
  dialog.querySelector('footer .ui-button:not(.primary)').onclick = () => { if (!pending) dialog.close(); };
  dialog.oncancel = event => { if (pending) event.preventDefault(); };
  dialog.onclose = () => dialog.remove(); document.body.append(dialog); dialog.showModal();
}
$('create-dashboard').onclick = () => dashboardDialog(); $('welcome-create').onclick = () => dashboardDialog();
$('rename-dashboard').onclick = () => dashboardDialog('rename'); $('duplicate-dashboard').onclick = () => dashboardDialog('duplicate');
$('add-tile').onclick = () => editTile(newTile()); $('refresh-dashboard').onclick = () => { void refreshDashboard(); };
$('manage-dashboard-filters').onclick = manageDashboardFilters;
$('toggle-dashboard-filters').onclick = () => {
  if (!model || !slicerDraft) return;
  filtersExpanded = !filtersExpanded; renderFilterDisclosure();
};
$('update-dashboard-model').onclick = () => { void updateDashboardModel(); };
$('stop-dashboard').onclick = () => { stopRuns({ keepCache: true }); };
$('apply-slicers').onclick = async () => {
  if (saving || Date.now() < retryAt || !dashboard || !model || !slicerDraft) return;
  const missing = missingSlicers(); if (missing.length) { $('slicer-status').textContent = `Choose ${missing.join(', ')}.`; return; }
  // Reapplying an unchanged filter still refreshes the authorized snapshot,
  // without creating a new dashboard revision and revalidating the write.
  if (!slicersDirty) return refreshDashboard();
  const draft = slicerDraft, source = model, version = slicerEditVersion;
  let current = dashboard;
  try {
    const selections = structuredClone(draft.selections);
    if (permissions.edit) current = await update({ selections });
    else {
      current = { ...dashboard, selections };
      dashboard = current;
    }
    if (dashboard !== current || model !== source || slicerDraft !== draft) return;
    message('');
    if (slicerEditVersion !== version) {
      // The saved revision is the base for the next Apply. Keep the live
      // controls and dirty draft, and only refresh the applied summary.
      renderFilterDisclosure();
      return;
    }
    slicersDirty = false;
    if (JSON.stringify(draft.selections) === JSON.stringify(current.selections)) renderAppliedFilters();
    else renderSlicers();
    await runAll();
  } catch (error) {
    if (dashboard === current && model === source) message(error.message);
  }
};
$('delete-dashboard').onclick = async () => {
  const item = dashboard;
  await confirmAction({ title: 'Delete dashboard?', message: `Delete “${item.name}” and its tiles?`, details: 'The Schemoo model is kept.', confirmLabel: 'Delete dashboard', onConfirm: async () => {
    await requestJson(`${API}/${item.id}?expectedRevision=${item.revision}`, { method: 'DELETE' })
      .catch(error => { if (dashboard === item && lostAccess(error)) revoke(error); throw error; });
    if (dashboard !== item) return;
    clearView(); library = library.filter(d => d.id !== item.id); renderLibrary();
    if (library.length) await openDashboard(library[0].id); else { $('dashboard-content').hidden = true; $('empty-dashboard').hidden = false; history.replaceState(null, '', '/schemer'); }
  } });
};
function endSession() {
  session.abort(); libraryRequest?.abort(); clearTimeout(retryTimer); retryAt = 0;
  $('library-notice').replaceChildren();
  clearView(); library = []; modelList = []; author = modelAuthor = false;
  $('dashboard-list').replaceChildren(); message(''); renderAccess();
}
window.addEventListener('schemii:sessionchange', endSession);
window.addEventListener('schemii:logout', endSession);
window.addEventListener('pagehide', endSession);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (contextRequest) {
      contextRequest.abort();
      if (dashboard) {
        retryMessage('Refresh canceled while this tab was hidden.', refreshDashboard);
      } else deferredOpen = contextRequest.dashboardId;
    }
    if (streams.active.size || streams.drills.size) stopRuns({ keepCache: true });
    planRequest?.abort();
    return;
  }
  if (deferredOpen) {
    const id = deferredOpen; deferredOpen = null;
    void openDashboard(id);
  } else if (deferredRun && deferredRun === dashboard) void runAll();
});
window.addEventListener('beforeunload', event => { if (slicersDirty) { event.preventDefault(); event.returnValue = ''; } });
initializeUi(); installProductNavigation($('product-navigation'), { activeProduct: 'schemer' });
async function readLibrary(selectFirst = false) {
  libraryRequest?.abort();
  const controller = libraryRequest = new AbortController();
  const host = $('library-notice');
  host.replaceChildren();
  try {
    const result = await reportRead(API + '?summary=true', { signal: controller.signal });
    if (controller.signal.aborted || session.signal.aborted) return;
    library = result.dashboards.filter(item => item.id !== controller.revokedId);
    renderLibrary();
    if (selectFirst && !dashboard && !contextRequest && !deferredOpen) {
      if (library.length) void openDashboard(library[0].id);
      else $('empty-dashboard').hidden = false;
    }
    return result;
  } catch (error) {
    if (controller.signal.aborted || session.signal.aborted) return;
    if (error.status === 401) { revoke(error); return; }
    retryMessage(error.busy ? 'Dashboard library is busy.' : 'Could not load dashboards.', () => readLibrary(selectFirst), host);
  }
}
async function initialize() {
  try {
    const account = await currentAccount();
    if (session.signal.aborted) return;
    author = canAuthor(account); modelAuthor = canAccessProduct(account, 'schemoo'); renderAccess();
    const selected = new URLSearchParams(location.search).get('dashboard');
    // A deep link is authoritative. Its paired read need not wait for the list.
    if (selected) void openDashboard(selected);
    await readLibrary(!selected);
  } catch (error) {
    if (session.signal.aborted) return;
    if (lostAccess(error)) revoke(error);
    else message(error.message);
  }
}
void initialize();
