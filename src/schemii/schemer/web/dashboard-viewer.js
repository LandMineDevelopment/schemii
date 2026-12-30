import { sourceChanged, verifyReportContext, refreshedSelections, staleModelMessage, viewerRequestSelections } from './dashboard-refresh.js';
import { DashboardStreams } from './dashboard-streams.js';
import { createTileGrid } from './tile-grid.js';
import { lostAccess, retryDelay } from './result-cache.js';
import { element } from '#common/dom.js';
import { requestJson } from '#common/http.js';
import { queryJson } from '#common/query-control.js';
import { readExecution } from '#common/query-execution.js';
import { disposeSelects } from '#model/select.js';
import { renderParameterValues } from '#model/filter-controls.js';
import { clearEditorValidation } from '#model/editor-validation.js';
import { appliedFilterSummary, createSlicerDraft, filterIssues, renderFilterSummary, showFilterIssues } from './filter-summary.js';
import { openExpanded, openSql } from './result-viewer.js';

const $ = id => document.getElementById(id);

// The viewer owns the authorized context. The editor can submit a revision,
// but only this owner can retain the old results or publish a replacement.
export function createDashboardViewer({ API, signal, message, revoke, renderAccess, changed, cleared, access, bindEditor }) {
  let dashboard, model, catalog, slicerDraft, slicersDirty = false, filtersExpanded = false;
  let writing, saving = false, slicerEditVersion = 0;
  let permissions = { edit: false, export: false, drill: false };
  let contextRequest, planRequest, deferredOpen, deferredRun, retryTimer, retryAt = 0, maximumTiles;
  const labels = new Map();
  const editor = bindEditor({
    get dashboard() { return dashboard; },
    get model() { return model; },
    get catalog() { return catalog; },
    get saving() { return saving; },
    get editable() { return permissions.edit; },
    get maximumTiles() { return maximumTiles; },
    get modelLink() { return access().modelAuthor ? $('review-dashboard-model').href : null; },
    get selections() { return slicerDraft.selections; },
    get editVersion() { return slicerEditVersion; },
    checkLeave, beginSave, modelNeedsUpdate, loadDomainOptions, stopRuns, runAll,
    readContext: (id, signal) => reportRead(contextUrl(id), { signal }),
    readImpact: (source, signal) => reportRead(`${API}/models/${encodeURIComponent(source.id)}/impact`,
      { method: 'POST', signal, body: { expectedRevision: source.revision, dashboardId: dashboard.id } }),
    verifyContext: context => verifyReportContext(currentView(), context),
    acceptSave, renderTiles, adoptModel,
  });
  const streams = new DashboardStreams({
    changed: id => grid.schedule(id),
    running: running => { $('stop-dashboard').hidden = !running; },
    denied: revoke,
    busy: reportBusy, verify: verifyScope,
  });
  const grid = createTileGrid($('tile-grid'), streams, {
    ...editor.tiles, sql: showTileSql, expand, retry: runTile,
  });

  function currentView() {
    const selections = permissions.edit ? dashboard.selections : viewerRequestSelections(model.definition.scopes, dashboard.selections);
    return { dashboard, model, catalog, permissions, url: `${API}/${encodeURIComponent(dashboard.id)}`,
      body: { expectedRevision: dashboard.revision, selections } };
  }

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
    const read = /\/(?:domain-values|parameter-values)$/.test(url) ? queryJson : requestJson;
    try { return await read(url, options); }
    catch (error) {
      if (!options.signal?.aborted && error.status === 503 && error.code === 'report_capacity_exceeded') {
        error.busy = true;
        holdCapacity(error);
      }
      throw error;
    }
  }
  function retryMessage(text, retry, host = $('notice'), label = 'Retry') {
    host.textContent = text;
    const button = element('button', { type: 'button', className: 'ui-button compact report-retry', text: label });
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

  // A delayed response from a retired report must never unlock its successor.
  function beginSave() {
    if (saving) throw new Error('A dashboard change is still saving. Try again shortly.');
    const request = writing = new AbortController();
    setSaving(true);
    return {
      signal: request.signal,
      finish() {
        if (writing !== request) return;
        writing = null;
        setSaving(false);
      },
    };
  }

  async function acceptSave(original, saved) {
    if (dashboard !== original) return;
    planRequest?.abort();
    // PUT returns the document only. Never carry rows across that revision
    // without confirming its live connection, column grants and permissions.
    const view = streams.view;
    if (view && streams.main.size && saved.tiles.length) {
      try { await verifyScope(view, writing.signal, saved.revision); }
      catch (error) {
        if (dashboard !== original) return;
        if (lostAccess(error)) { revoke(error); return; }
        if (view === streams.view) {
          clearView();
          retryMessage('Dashboard saved. Reload to verify access before showing results.', () => openDashboard(saved.id));
          return;
        }
      }
      if (dashboard !== original) return;
    }
    dashboard = saved;
    if (streams.view) streams.saved(original, currentView());
    if (saved.name !== original.name || saved.tiles.length !== original.tiles.length) {
      changed(saved); renderHeading();
    }
  }
  function adoptModel(context, version) {
    model = context.model; catalog = context.catalog; maximumTiles = context.maximumTiles; permissions = context.permissions;
    slicersDirty = version !== slicerEditVersion;
    labels.clear(); renderHeading();
    if (slicersDirty) {
      $('apply-slicers').hidden = false; renderFilterDisclosure(); renderTiles();
      return message('Model updated. Apply your newer filter changes when ready.');
    }
    renderSlicers(); renderTiles();
    message('Dashboard updated to the current model.'); void runAll();
  }

  function renderHeading() {
    renderAccess(); renderModelUpdate();
    $('dashboard-name').textContent = dashboard.name;
    $('dashboard-source').textContent = model ? `${model.name} · ${model.connectionName || model.database}.${model.namespace}` : 'Model unavailable';
    $('dashboard-source').title = model?.connectionName ? `${model.database}.${model.namespace}` : '';
    $('dashboard-status').textContent = `${dashboard.tiles.length} ${dashboard.tiles.length === 1 ? 'tile' : 'tiles'} · ${permissions.edit ? 'Editing' : 'View only'}`;
  }
  function modelNeedsUpdate() { return !!model && model.revision !== dashboard?.modelRevision; }
  function renderModelUpdate() {
    const stale = modelNeedsUpdate();
    $('model-update').hidden = !stale || !permissions.edit;
    if (!stale || !permissions.edit) return;
    $('review-dashboard-model').hidden = !access().modelAuthor;
    const review = dashboard.tiles.some(tile => tile.measure) ? ' Reselect each saved measure before saving.' : '';
    $('model-update-message').textContent = `This dashboard uses ${model.name} v${dashboard.modelRevision}. Review tiles and filters before updating to v${model.revision}.${review}`;
    $('review-dashboard-model').href = `/schemoo?model=${encodeURIComponent(model.id)}`;
    $('update-dashboard-model').textContent = `Update to v${model.revision}${slicersDirty ? ' and apply filters' : ''}`;
  }
  function renderSlicers() {
    disposeSelects($('slicers'));
    slicerDraft = createSlicerDraft(model, dashboard);
    renderParameterValues($('slicers'), { draft: slicerDraft, catalog, force: true, optionalSelectionLabel: 'Activate', onLoadDomain: loadDomainOptions, onChange: () => {
      slicerEditVersion += 1;
      const status = $('slicer-status'), pending = modelNeedsUpdate() ? 'Update the model to apply these filters.' : 'Filters changed. Apply to update every tile.';
      if (status.textContent !== pending) { clearEditorValidation($('slicers'), status); status.textContent = pending; }
      if (slicersDirty) return;
      slicersDirty = true; stopRuns(); renderTiles();
      if (retryAt) message('');
      $('apply-slicers').classList.add('primary');
      renderModelUpdate();
      renderFilterDisclosure();
    } });
    renderAppliedFilters();
  }
  function renderAppliedFilters() {
    $('apply-slicers').classList.remove('primary');
    const issues = filterIssues(slicerDraft);
    $('slicer-status').textContent = issues.map(issue => issue.message).join(' ');
    if (issues.length) filtersExpanded = true;
    $('apply-slicers').hidden = !slicerDraft.scopes.length || modelNeedsUpdate();
    renderFilterDisclosure();
  }
  function renderFilterDisclosure() {
    $('slicer-panel').hidden = !filtersExpanded;
    $('toggle-dashboard-filters').setAttribute('aria-expanded', String(filtersExpanded));
    $('toggle-dashboard-filters').title = filtersExpanded ? 'Collapse dashboard filters' : 'Expand dashboard filters';
    $('filter-summary').hidden = filtersExpanded;
    const applied = appliedFilterSummary(slicerDraft.scopes, dashboard.selections, labels);
    renderFilterSummary($('filter-summary'), applied, slicersDirty);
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
    const useModel = permissions.edit && access().modelAuthor;
    if (!useModel && authoring) throw new Error('Browsing model values requires Schemoo access.');
    if (permissions.edit && !useModel && context.scope?.requirement === 'optional' && !report.optionalFilters?.includes(context.scope.id)) {
      throw new Error('Save the dashboard update before browsing values for this new filter.');
    }
    const binding = authoring ? { definition: origin.definition, domain } : { scopeId: context.scope.id, alternativeId: context.alternative.id, parameterId: context.input.id };
    const url = useModel ? `/api/v1/schemoo/models/${origin.id}/${authoring ? 'domain-values' : 'parameter-values'}` : `${API}/${report.id}/parameter-values`;
    const response = await reportRead(url, { method: 'POST', signal, body: { expectedRevision: origin.revision, ...binding, search: context.search, consoleId: `con_${crypto.randomUUID().replaceAll('-', '')}` } });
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

  function renderTiles({ runId, resetFilters = false } = {}) {
    if (resetFilters) { slicersDirty = false; renderSlicers(); }
    // An optional input can still apply on an individual tile. The shared
    // projection deliberately omits which measures require which scopes.
    const hasPrompts = dashboard.optionalFilters?.length && dashboard.tiles.some(tile => tile.kind !== 'detail' && !tile.measures?.length);
    $('slicer-panel').querySelector('header .hint').textContent = hasPrompts
      ? 'Activate a filter to edit its values. Turn it off before applying to use them only on tiles that require it.'
      : 'Applies to every tile';
    const placeholder = slicersDirty ? 'Apply your filters to load this tile.'
      : modelNeedsUpdate() ? 'Waiting for a model update.'
      : filterIssues(slicerDraft).length ? 'Check the dashboard filters to load this tile.' : 'Open or refresh to load this tile.';
    grid.reconcile(dashboard.tiles, permissions.edit, permissions.edit ? dashboard.modelId : null, placeholder);
    if (runId && !streams.main.has(runId)) void runTile(dashboard.tiles.find(tile => tile.id === runId));
  }

  function readyToRun() {
    if (!dashboard || Date.now() < retryAt) return false;
    if (!model || model.revision !== dashboard.modelRevision) { message(staleModelMessage(permissions.edit)); return false; }
    if (slicersDirty) { message('Apply the dashboard slicers first.'); return false; }
    return !filterIssues(slicerDraft).length;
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
    openExpanded({ tile, modelId: permissions.edit ? dashboard.modelId : null, canExport: permissions.export === true,
      verifyExport: permissions.edit ? verifyExport : null, canDrill: permissions.drill === true, canViewSql: permissions.edit === true, cache: streams.main.get(tile.id),
      planDetail: (selection, current) => showTileSql(tile, selection, current),
      createDrillCache: (selection, refresh) => streams.drill(tile, selection, refresh),
      hideDrill: cache => streams.hideDrill(cache), retryAt: () => retryAt, onRefresh: () => void runTile(tile) });
  }

  async function showTileSql(tile, selection, current = () => true) {
    if (!permissions.edit || (selection && !permissions.drill) || !readyToRun()) return;
    const plan = !selection && streams.main.get(tile.id)?.plan;
    if (plan?.sql) { openSql(plan, `${tile.title} · executed SQL`); return; }
    planRequest?.abort();
    const controller = planRequest = new AbortController(), origin = dashboard;
    try {
      const generated = await reportRead(`${API}/${origin.id}/tiles/${encodeURIComponent(tile.id)}/plan`,
        { method: 'POST', body: { ...currentView().body, selection }, signal: controller.signal });
      if (!controller.signal.aborted && origin === dashboard && current()) {
        openSql(generated, `${selection ? 'Detail rows' : tile.title} · generated SQL`);
      }
    } catch (error) {
      if (controller.signal.aborted || origin !== dashboard) return;
      if (lostAccess(error)) revoke(error);
      else if (current()) message(error.message);
    }
  }

  const contextUrl = id => `${API}/${encodeURIComponent(id)}/context?includeDashboard=true`;
  async function verifyScope(view, signal, revision = view.dashboard.revision) {
    const context = await reportRead(contextUrl(view.dashboard.id), { signal });
    signal.throwIfAborted();
    if (view !== streams.view || view.dashboard !== dashboard) throw new DOMException('Report replaced', 'AbortError');
    verifyReportContext(view, context, revision);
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
  function clearView() {
    writing?.abort(); writing = null;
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
    cleared();
    disposeSelects($('slicers')); $('slicers').replaceChildren();
    $('filter-summary').replaceChildren();
    $('filter-summary').hidden = $('slicer-panel').hidden = $('dashboard-content').hidden = true;
    $('toggle-dashboard-filters').setAttribute('aria-expanded', 'false');
    $('dashboard-source').removeAttribute('title');
    $('review-dashboard-model').removeAttribute('href');
    $('model-update-message').textContent = '';
    $('dashboard-name').textContent = $('dashboard-source').textContent = $('dashboard-status').textContent = '';
    $('tile-grid').inert = $('slicers').inert = false;
    setSaving(false);
  }

  async function openDashboard(id, refresh = false, options = {}) {
    if (signal.aborted || (contextRequest?.dashboardId === id && !contextRequest.signal.aborted)) return;
    const confirmation = options.savedName ? `Saved “${options.savedName}”. ` : '';
    if (Date.now() < retryAt) {
      retryMessage(confirmation + 'Reports are busy. Try again shortly.', () => openDashboard(id, refresh, options));
      return;
    }
    if (document.hidden && !refresh) { deferredOpen = { id, options }; return; }
    const origin = dashboard, previousModel = model, wasViewer = !permissions.edit;
    if (refresh) {
      stopRuns({ keepCache: true });
      setSaving(true);
      $('tile-grid').inert = $('slicers').inert = true;
    } else {
      clearView();
      $('empty-dashboard').hidden = true;
    }
    const controller = contextRequest = Object.assign(new AbortController(), { dashboardId: id, options });
    message(refresh ? 'Refreshing dashboard…' : confirmation + 'Loading dashboard…');
    try {
      const context = await reportRead(contextUrl(id), { signal: controller.signal });
      if (controller.signal.aborted || contextRequest !== controller || (refresh && dashboard !== origin)) return;
      const next = context.dashboard;
      if (next?.id !== id || !context.model || next.modelId !== context.model.id || !context.permissions
        || (refresh && next.ownerId !== origin.ownerId)) throw sourceChanged();
      stopRuns(); labels.clear();
      permissions = { ...context.permissions, edit: access().author && context.permissions.edit };
      dashboard = refresh && wasViewer && !permissions.edit
        ? { ...next, selections: refreshedSelections(origin, previousModel, next, context.model) } : next;
      model = context.model; catalog = context.catalog; maximumTiles = context.maximumTiles; slicersDirty = false;
      changed(next, true);
      $('empty-dashboard').hidden = true; $('dashboard-content').hidden = false;
      history.replaceState(null, '', `/schemer?dashboard=${encodeURIComponent(id)}`);
      renderHeading(); renderSlicers(); renderTiles();
      message('');
      if (modelNeedsUpdate()) message(permissions.edit && !access().modelAuthor
        ? 'The source model changed. Review this dashboard before updating.' : staleModelMessage(permissions.edit));
      else void runAll(true);
      options.onOpen?.();
    } catch (error) {
      if (controller.signal.aborted || contextRequest !== controller) return;
      if (lostAccess(error)) { revoke(error, id); return; }
      const text = error.busy ? 'Reports are busy. Try again shortly.'
        : refresh ? error.message : `The source model could not be loaded. ${error.message}`;
      retryMessage(confirmation + text, () => {
        if (refresh) { if (dashboard === origin) void refreshDashboard(); }
        else if (!dashboard) void openDashboard(id, false, options);
      });
    } finally {
      if (contextRequest === controller) {
        contextRequest = null;
        $('tile-grid').inert = $('slicers').inert = false;
        if (refresh) setSaving(false);
      }
    }
  }

  $('refresh-dashboard').addEventListener('click', refreshDashboard, { signal });
  $('stop-dashboard').addEventListener('click', () => stopRuns({ keepCache: true }), { signal });
  $('toggle-dashboard-filters').addEventListener('click', () => {
    if (!model || !slicerDraft) return;
    filtersExpanded = !filtersExpanded; renderFilterDisclosure();
  }, { signal });
  $('apply-slicers').addEventListener('click', async () => {
    if (saving || Date.now() < retryAt || !dashboard || !model || !slicerDraft) return;
    if (showFilterIssues($('slicers'), $('slicer-status'), filterIssues(slicerDraft))) return;
    if (!slicersDirty) return refreshDashboard();
    const draft = slicerDraft, source = model, version = slicerEditVersion;
    let current = dashboard;
    try {
      const selections = structuredClone(draft.selections);
      if (permissions.edit) current = await editor.update({ selections });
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
      if (dashboard !== current || model !== source || slicerDraft !== draft) return;
      if (error.code !== 'invalid_dashboard_filter') return message(error.message);
      if (slicerEditVersion !== version) return;
      filtersExpanded = true; renderFilterDisclosure();
      const key = JSON.stringify([error.details.scopeId, error.details.parameterId]);
      showFilterIssues($('slicers'), $('slicer-status'), [{ key, message: error.message }]);
    }
  }, { signal });
  function visibilityChanged() {
    if (document.hidden) {
      if (contextRequest) {
        contextRequest.abort();
        if (dashboard) {
          retryMessage('Refresh canceled while this tab was hidden.', refreshDashboard);
        } else deferredOpen = { id: contextRequest.dashboardId, options: contextRequest.options };
      }
      if (streams.active.size || streams.drills.size) stopRuns({ keepCache: true });
      planRequest?.abort(); return;
    }
    if (deferredOpen) {
      const { id, options } = deferredOpen; deferredOpen = null;
      void openDashboard(id, false, options);
    } else if (deferredRun && deferredRun === dashboard) void runAll();
  }
  document.addEventListener('visibilitychange', visibilityChanged, { signal });
  window.addEventListener('beforeunload', event => { if (slicersDirty) { event.preventDefault(); event.returnValue = ''; } }, { signal });
  signal.addEventListener('abort', () => { clearTimeout(retryTimer); retryAt = 0; }, { once: true });
  return {
    openDashboard, clearView, checkLeave, retryMessage, reportRead,
    get dashboard() { return dashboard; },
    get permissions() { return permissions; },
    get dirty() { return slicersDirty || editor.reviewing; },
    get saving() { return saving; },
    get busy() { return Date.now() < retryAt; },
    get opening() { return contextRequest?.dashboardId ?? deferredOpen?.id; },
  };
}
