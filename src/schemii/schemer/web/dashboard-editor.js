import { lockForSave } from './save-dialog.js';
import { lostAccess } from './result-cache.js';
import { element } from '#common/dom.js';
import { requestJson } from '#common/http.js';
import { currentAccount } from '#common/accounts-session.js';
import { createIconButton, downloadContent } from '#common/ui.js';
import { confirmAction } from '#common/confirmation.js';
import { modelSelect, disposeSelects } from '#model/select.js';
import { sameDocument } from '#model/model-state.js';
import { dashboardHandoff, instructions, omissions } from './dashboard-handoff.js';
import { sourceChanged } from './dashboard-refresh.js';
import { newTile, dashboardUpdate, modelRevisionPatch, needsTileRepair } from './dashboard-state.js';
import { openDashboardRepair, reviewingDashboard } from './dashboard-repair.js';
import { openTileEditor } from './tile-editor.js';
import { checkAuthor, metricTile } from './metric-handoff.js';

const $ = id => document.getElementById(id);
function closeButton(label, close) {
  const button = createIconButton({ icon: 'close', label, className: 'ui-button' });
  button.onclick = event => { event.stopPropagation(); close(); };
  return button;
}
function requiredSelections(source, values = {}) {
  return Object.fromEntries(source.definition.scopes
    .filter(s => s.kind === 'required' && s.requirement !== 'optional' && values[s.id])
    .map(s => [s.id, structuredClone(values[s.id])]));
}

export function bindDashboardEditor({ API, signal, report, message, revoke, created, removed, canOpenModel }) {
  const { checkLeave, beginSave, modelNeedsUpdate, stopRuns, runAll, renderTiles } = report;

  async function persistDashboard(original, patch, signal) {
    const saved = await requestJson(`${API}/${original.id}`, { method: 'PUT', body: dashboardUpdate(original, patch), signal })
      .catch(error => { if (report.dashboard === original && lostAccess(error)) revoke(error); throw error; });
    await report.acceptSave(original, saved);
    return saved;
  }
  async function update(patch) {
    const original = report.dashboard;
    if (!report.editable || modelNeedsUpdate()) throw new Error('Review the dashboard update before making changes.');
    const saving = beginSave();
    try {
      return await persistDashboard(original, patch, saving.signal);
    } finally { saving.finish(); }
  }

  function updateDashboardModel() {
    if (reviewingDashboard() || !report.dashboard || report.saving || !modelNeedsUpdate() || !report.editable) return;
    const origin = report.dashboard, source = report.model, version = report.editVersion;
    const current = () => !signal.aborted && report.dashboard === origin && report.model === source && report.editable;
    void openDashboardRepair({
      dashboard: origin, model: source, catalog: report.catalog, selections: structuredClone(report.selections),
      modelLink: report.modelLink, current, configureTiles, onLoadDomain: report.loadDomainOptions,
      load: signal => report.readImpact(source, signal),
      onError: error => { if (current() && lostAccess(error)) revoke(error); },
      async save(changes) {
        if (!current()) return;
        const saving = beginSave();
        try {
          const context = await report.readContext(origin.id, saving.signal);
          if (saving.signal.aborted || !current()) return;
          if (!context.permissions?.edit) { revoke({ status: 403 }); return; }
          const patch = modelRevisionPatch(origin, source, context, changes.selections);
          report.verifyContext(context);
          if (version !== report.editVersion) throw new Error('Dashboard filters changed. Reopen the review to include your changes.');
          stopRuns();
          const saved = await persistDashboard(origin, { ...changes, ...patch }, saving.signal);
          if (report.dashboard === saved) report.adoptModel(context, version);
        } finally { saving.finish(); }
      },
    });
  }

  function needsUpdate(afterReview = '') {
    if (!modelNeedsUpdate()) return false;
    const button = $('update-dashboard-model');
    message(`Choose “${button.textContent}” to repair tiles and update the dashboard together.${afterReview}`);
    button.focus();
    return true;
  }
  function hasRoom() {
    const limit = report.maximumTiles;
    if (report.dashboard.tiles.length < limit) return true;
    message(Number.isInteger(limit) ? `This dashboard is full (${limit} ${limit === 1 ? "tile" : "tiles"} maximum). Choose another dashboard or remove a tile.`
      : 'Reload the dashboard to check its tile limit.');
    return false;
  }
  async function startMetric({ ownerId, link }) {
    const { dashboard, model, catalog, editVersion } = report;
    const current = () => !signal.aborted && dashboard === report.dashboard && model === report.model;
    // Opening the destination may have waited for tab visibility or a manual Retry.
    try {
      checkAuthor(await currentAccount(), ownerId);
    } catch (error) {
      if (current()) message(error.message);
      return;
    }
    if (!current()) return;
    if (editVersion !== report.editVersion) return message('Finish your filter changes, then start again from Explore.');
    if (!report.editable || dashboard?.ownerId !== ownerId || !canOpenModel()) {
      return message('You need edit access to this dashboard and its model to start a tile.');
    }
    if (report.saving || document.querySelector('dialog[open]')) return message('Finish editing, then start again from Explore.');
    if (dashboard.modelId !== link.modelId) return message('This dashboard uses a different model. Start again from Explore.');
    if (needsUpdate(' Then start the tile again from Explore.')) return;
    if (!hasRoom()) return;
    try {
      const tile = metricTile(link, model, catalog);
      $('add-tile').focus();
      editTile(tile);
    } catch (error) { message(error.message); }
  }
  function editTile(tile) {
    const { model, dashboard } = report;
    if (!model || report.saving || !report.editable || needsUpdate()) return;
    const queue = [tile, ...dashboard.tiles.filter(item => item.id !== tile.id && needsTileRepair(item, model))];
    configureTiles(queue, async (edits, edited) => {
      const tiles = new Map(dashboard.tiles.map(item => [item.id, item]));
      for (const item of edits) tiles.set(item.id, item);
      const saved = await update({ tiles: [...tiles.values()] });
      if (saved !== report.dashboard) return;
      renderTiles({ runId: queue.length === 1 ? edited.id : null });
      if (queue.length > 1) void runAll();
    });
  }

  // Keep each sequence local until its last tile is accepted.
  function configureTiles(queue, submit, options = {}) {
    const { model, dashboard } = report;
    const edits = [];
    function configure(index) {
      if (signal.aborted || dashboard !== report.dashboard || model !== report.model) return;
      openTileEditor({
        tile: queue[index], model, catalog: report.catalog, onLoadDomain: report.loadDomainOptions,
        canOpenModel: canOpenModel(),
        step: index + 1, total: queue.length, ...options,
        onNext: edited => {
          edits.push(edited);
          configure(index + 1);
        },
        onSave: edited => {
          if (dashboard !== report.dashboard || model !== report.model) throw new Error('The dashboard or model changed. Reopen the tile to continue.');
          return submit([...edits, edited], edited);
        },
      });
    }
    configure(0);
  }
  async function moveTile(index, offset) {
    if (report.saving || !report.editable || needsUpdate()) return;
    try {
      const tiles = [...report.dashboard.tiles], [tile] = tiles.splice(index, 1);
      tiles.splice(index + offset, 0, tile);
      if (await update({ tiles }) === report.dashboard) renderTiles();
    } catch (error) { if (report.dashboard) message(error.message); }
  }
  async function duplicateTile(tile) {
    if (report.saving || !report.editable || needsUpdate() || !hasRoom()) return;
    try {
      const copied = { ...structuredClone(tile), id: crypto.randomUUID(), title: `${tile.title.slice(0, 120)} copy` };
      if (await update({ tiles: [...report.dashboard.tiles, copied] }) !== report.dashboard) return;
      renderTiles({ runId: copied.id });
    } catch (error) { if (report.dashboard) message(error.message); }
  }
  async function deleteTile(tile) {
    if (report.saving || !report.editable || needsUpdate()) return;
    const origin = report.dashboard;
    await confirmAction({
      title: 'Delete tile?', message: `Remove “${tile.title}” from this dashboard?`,
      details: tile.measure ? 'The saved measure stays in the model.' : 'The model and database data are kept.',
      confirmLabel: 'Delete tile', onConfirm: async () => {
        if (report.dashboard !== origin) throw new Error('The dashboard changed. Review the tile before deleting it.');
        const patch = { tiles: origin.tiles.filter(t => t.id !== tile.id) };
        if (tile.measure) patch.removedMeasureTileIds = [tile.id];
        if (tile.comparison) patch.removedComparisonTileIds = [tile.id];
        if (await update(patch) === report.dashboard) renderTiles();
      },
    });
  }

  async function dashboardDialog(mode = 'create', metric) {
    if (report.saving || !checkLeave()) return;
    if (mode !== 'create' && needsUpdate()) return;
    let modelList;
    if (mode === 'create' && !metric) {
      const saving = beginSave();
      try {
        modelList = (await requestJson('/api/v1/schemoo/models', { signal: saving.signal })).models;
        if (saving.signal.aborted) return;
        if (!modelList.length) { message('Create a Schemoo model before creating a dashboard.'); return; }
      } catch (error) { if (!saving.signal.aborted) message(error.message); return; }
      finally { saving.finish(); }
    }
    const title = mode === 'rename' ? 'Rename dashboard' : mode === 'duplicate' ? 'Duplicate dashboard' : 'Create dashboard';
    const dialog = element('dialog', { className: 'ui-dialog dashboard-dialog', attrs: { 'aria-label': title } });
    let modelId = mode === 'create' ? metric?.link.modelId || '' : report.dashboard.modelId;
    const name = element('input', { attrs: { 'aria-label': 'Dashboard name', maxlength: 128, placeholder: 'e.g. Workforce overview' } }); name.value = mode === 'rename' ? report.dashboard.name : mode === 'duplicate' ? `${report.dashboard.name.slice(0, 120)} copy` : '';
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
    if (metric) body.append(element('p', { className: 'hint',
      text: `Creates an empty dashboard for ${metric.modelName} v${metric.link.measure.modelRevision}. Configure your tile next. Set dashboard filters separately.`,
      attrs: { style: 'overflow-wrap: anywhere' } }));
    else if (mode === 'create') body.append(modelSelect('Schemoo model', modelList.map(m => [m.id, m.name]), '', value => {
      modelId = value;
      if (invalid) validate();
    }), element('p', { className: 'hint', text: 'Every tile uses this model. Required filters become shared dashboard slicers.' }));
    const submit = element('button', { type: 'button', className: 'ui-button primary', text: mode === 'rename' ? 'Save name' : title });
    submit.onclick = async () => {
      if (pending || !validate()) return;
      pending = true;
      const unlock = lockForSave(dialog, submit);
      try {
        let saved;
        if (mode === 'rename') {
          saved = await update({ name: name.value.trim() });
          if (report.dashboard !== saved) return;
          renderTiles();
        } else {
          const source = mode === 'duplicate' ? report.model : await requestJson(`/api/v1/schemoo/models/${modelId}`, { signal });
          if (signal.aborted || !dialog.open) return;
          if (metric) {
            metricTile(metric.link, source);
            checkAuthor(await currentAccount(), metric.ownerId);
            if (signal.aborted || !dialog.open) return;
          }
          saved = await requestJson(API, { method: 'POST', body: { name: name.value.trim(), modelId, modelRevision: source.revision,
            optionalFilters: mode === 'duplicate' ? report.dashboard.optionalFilters || [] : [],
            selections: mode === 'duplicate' ? report.dashboard.selections : metric ? {} : requiredSelections(source, source.explore?.selections),
            tiles: mode === 'duplicate' ? report.dashboard.tiles : [] } });
          if (signal.aborted || !dialog.open) return;
        }
        dialog.close('saved');
        if (mode !== 'rename') await created(saved, metric ? () => startMetric(metric) : undefined);
      } catch (failure) { error.textContent = failure.message; }
      finally { pending = false; unlock(); }
    };
    dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: title }), closeButton('Close dashboard dialog', () => { if (!pending) dialog.close(); })]), body, element('footer', { className: 'ui-dialog__actions' }, [error, submit]));
    dialog.oncancel = event => { if (pending) event.preventDefault(); };
    dialog.onclose = () => {
      disposeSelects(dialog); dialog.remove();
      if (metric && dialog.returnValue !== 'saved' && !signal.aborted) message('Dashboard creation canceled. Start again from Explore.');
    };
    document.body.append(dialog); dialog.showModal(); name.focus();
  }

  function manageDashboardFilters() {
    if (!report.model || !checkLeave()) return;
    if (report.saving || modelNeedsUpdate()) { if (modelNeedsUpdate()) message('Update the dashboard model before changing its available filters.'); return; }
    const origin = report.dashboard, source = report.model;
    const available = source.definition.scopes.filter(scope => scope.requirement === 'optional');
    const selected = new Set(origin.optionalFilters || []);
    const dialog = element('dialog', { className: 'ui-dialog dashboard-dialog', attrs: { 'aria-label': 'Choose dashboard filters' } });
    const body = element('div', { className: 'dialog-form dashboard-filter-options' });
    body.append(element('p', { className: 'hint', text: 'Choose which optional filters viewers can use. A saved measure can require a filter even when it is off for the dashboard.' }));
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
      if (pending || report.saving) return;
      if (report.dashboard !== origin || report.model !== source) { error.textContent = 'This dashboard changed. Close this dialog and reopen its filters.'; return; }
      pending = true; const saving = beginSave(); error.textContent = '';
      const unlock = lockForSave(dialog, save);
      let saved;
      try {
        const optionalFilters = available.map(scope => scope.id).filter(id => selected.has(id));
        const optionalIds = new Set(available.map(scope => scope.id));
        const selections = Object.fromEntries(Object.entries(origin.selections).filter(([id]) => !optionalIds.has(id) || selected.has(id)));
        await stopRuns();
        if (!dialog.open) return;
        if (report.dashboard !== origin || report.model !== source) { error.textContent = 'This dashboard changed. Close this dialog and reopen its filters.'; return; }
        saved = await persistDashboard(origin, { optionalFilters, selections }, saving.signal);
        if (report.dashboard !== saved || !dialog.open) return;
        renderTiles({ resetFilters: true }); dialog.close(); message('Available dashboard filters saved.');
      } catch (failure) { error.textContent = failure.message; }
      finally { pending = false; saving.finish(); unlock(); }
      if (saved && report.dashboard === saved) {
        try { await runAll(); }
        catch (failure) { if (report.dashboard === saved) message(failure.message); }
      }
    };
    dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: 'Dashboard filters' }), closeButton('Close dashboard filters', () => { if (!pending) dialog.close(); })]), body,
      element('footer', { className: 'ui-dialog__actions' }, [error, element('button', { type: 'button', className: 'ui-button', text: 'Cancel' }), save]));
    dialog.querySelector('footer .ui-button:not(.primary)').onclick = () => { if (!pending) dialog.close(); };
    dialog.oncancel = event => { if (pending) event.preventDefault(); };
    dialog.onclose = () => dialog.remove(); document.body.append(dialog); dialog.showModal();
  }

  function handoffDashboard() {
    const { dashboard, model } = report;
    if (!dashboard || report.editable !== true || report.saving || needsUpdate()) return;
    const dialog = element('dialog', { className: 'ui-dialog dashboard-dialog dashboard-handoff',
      attrs: { 'aria-labelledby': 'handoff-title' } });
    const close = () => dialog.close();
    const cancel = element('button', { type: 'button', className: 'ui-button', text: 'Cancel' });
    const download = element('button', { type: 'button', className: 'ui-button primary', text: 'Download JSON' });
    const status = element('p', { attrs: { role: 'status' } });
    const block = (title, text) => element('section', {}, [element('h3', { text: title }), element('p', { text })]);
    const count = dashboard.tiles.length;
    dialog.append(
      element('header', { className: 'ui-dialog__head' }, [
        element('div', {}, [
          element('h2', { text: 'Dashboard handoff', attrs: { id: 'handoff-title' } }),
          element('p', { className: 'hint', text: `Saved revision ${dashboard.revision} · Model v${model.revision} · ${count} ${count === 1 ? 'tile' : 'tiles'}` }),
        ]), closeButton('Close dashboard handoff', close),
      ]),
      element('div', { className: 'dialog-form' }, [
        block('Configuration only', 'Tile order, charts, field references, measures and filter structure. Downloading runs no queries and saves no changes.'),
        block('Left out', omissions),
        block('Before use', instructions),
        status,
      ]),
      element('footer', { className: 'ui-dialog__actions' }, [cancel, download]),
    );
    const controller = new AbortController();
    const current = () => dialog.open && !document.hidden && !signal.aborted && !report.saving
      && report.editable === true && report.dashboard === dashboard && report.model === model;
    dialog.onclose = () => { controller.abort(); dialog.remove(); };
    document.addEventListener('visibilitychange', () => {
      if (document.hidden && download.disabled) close();
    }, { signal: controller.signal });
    cancel.onclick = close;
    download.onclick = async () => {
      if (download.disabled || !current()) return;
      download.disabled = true;
      status.textContent = 'Checking the saved revision and your access…';
      try {
        const context = await report.readContext(dashboard.id, controller.signal);
        if (!current()) return close();
        // The context endpoint checks owner edit rights again on delivery.
        // A CSV grant alone must never allow the configuration download.
        report.verifyContext(context);
        if (model.connectionOwnerId !== context.model.connectionOwnerId || !sameDocument(model.definition, context.model.definition)
          || !sameDocument(report.catalog.relationships, context.catalog.relationships)) throw sourceChanged();
        const file = dashboardHandoff(context);
        downloadContent(JSON.stringify(file, null, 2), 'dashboard-configuration.json', 'application/json');
        close();
      } catch (error) {
        if (!current()) return close();
        if (lostAccess(error)) return revoke(error);
        status.textContent = error.busy ? 'Reports are busy. Try again shortly.'
          : 'Could not prepare the configuration. Try again or refresh and review the saved dashboard.';
        download.disabled = false;
        download.focus();
      }
    };
    document.body.append(dialog);
    dialog.showModal();
  }

  async function deleteDashboard() {
    const item = report.dashboard;
    await confirmAction({ title: 'Delete dashboard?', message: `Delete “${item.name}” and its tiles?`, details: 'The Schemoo model is kept.', confirmLabel: 'Delete dashboard', onConfirm: async () => {
      await requestJson(`${API}/${item.id}?expectedRevision=${item.revision}`, { method: 'DELETE' })
        .catch(error => { if (report.dashboard === item && lostAccess(error)) revoke(error); throw error; });
      if (report.dashboard !== item) return;
      await removed(item);
    } });
  }

  for (const id of ['create-dashboard', 'welcome-create']) {
    $(id).addEventListener('click', () => dashboardDialog(), { signal });
  }
  $('rename-dashboard').addEventListener('click', () => dashboardDialog('rename'), { signal });
  $('duplicate-dashboard').addEventListener('click', () => dashboardDialog('duplicate'), { signal });
  $('handoff-dashboard').addEventListener('click', handoffDashboard, { signal });
  $('delete-dashboard').addEventListener('click', deleteDashboard, { signal });
  $('add-tile').addEventListener('click', () => { if (report.dashboard && hasRoom()) editTile(newTile()); }, { signal });
  $('manage-dashboard-filters').addEventListener('click', manageDashboardFilters, { signal });
  $('update-dashboard-model').addEventListener('click', updateDashboardModel, { signal });
  return { update, startMetric, createWithMetric: metric => dashboardDialog('create', metric),
    get reviewing() { return reviewingDashboard(); },
    tiles: { edit: editTile, move: moveTile, duplicate: duplicateTile, remove: deleteTile } };
}
