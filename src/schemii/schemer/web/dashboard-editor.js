import { lockForSave } from './save-dialog.js';
import { lostAccess } from './result-cache.js';
import { element } from '#common/dom.js';
import { requestJson } from '#common/http.js';
import { createIconButton } from '#common/ui.js';
import { confirmAction } from '#common/confirmation.js';
import { modelSelect, disposeSelects } from '#model/select.js';
import { newTile, dashboardUpdate, modelRevisionPatch, needsTileRepair } from './dashboard-state.js';
import { openTileEditor } from './tile-editor.js';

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

export function bindDashboardEditor({ API, signal, report, message, revoke, created, removed }) {
  const { checkLeave, beginSave, modelNeedsUpdate, stopRuns, runAll, renderTiles } = report;

  async function persistDashboard(original, source, patch) {
    const optionalFilters = patch.optionalFilters || original.optionalFilters || [];
    const allowed = source ? new Set([...optionalFilters, ...source.definition.scopes.filter(scope => scope.kind === 'required' && scope.requirement !== 'optional').map(scope => scope.id)]) : null;
    const selections = Object.fromEntries(Object.entries(patch.selections || original.selections).filter(([id]) => !allowed || allowed.has(id)));
    const saved = await requestJson(`${API}/${original.id}`, { method: 'PUT', body: dashboardUpdate(original, { ...patch, optionalFilters, selections }) })
      .catch(error => { if (report.dashboard === original && lostAccess(error)) revoke(error); throw error; });
    await report.acceptSave(original, saved);
    return saved;
  }
  async function update(patch) {
    const original = report.dashboard, source = report.model;
    const saving = beginSave();
    try {
      return await persistDashboard(original, source, patch);
    } finally { saving.finish(); }
  }

  function updateDashboardModel() {
    if (!report.dashboard || report.saving || !modelNeedsUpdate() || !report.editable) return;
    const repairs = report.dashboard.tiles.filter(tile => needsTileRepair(tile, report.model));
    if (repairs.length) configureTiles(repairs, saveModelUpdate, $('update-dashboard-model').textContent);
    else void saveModelUpdate();
  }

  async function saveModelUpdate(tiles) {
    const origin = report.dashboard, source = report.model, version = report.editVersion;
    const selections = structuredClone(report.selections);
    const saving = beginSave(); message('Validating this dashboard against the current model…');
    try {
      const context = await report.readContext(origin.id, saving.signal);
      if (saving.signal.aborted || report.dashboard !== origin || report.model !== source) return;
      if (!context.permissions.edit) { revoke({ status: 403 }); return; }
      const patch = modelRevisionPatch(origin, source, context, selections);
      if (tiles) patch.tiles = tiles;
      stopRuns();
      const saved = await persistDashboard(origin, source, patch);
      if (report.dashboard !== saved) return;
      await report.adoptModel(context, version);
    } catch (error) {
      if (report.dashboard?.id === origin.id && !saving.signal.aborted) {
        if (lostAccess(error)) { revoke(error); return; }
        report.renderHeading();
        message(`Dashboard was not updated. ${error.message}`);
        if (tiles) throw error;
      }
    } finally { saving.finish(); }
  }

  function editTile(tile) {
    const { model, dashboard } = report;
    if (!model || report.saving) return;
    if (modelNeedsUpdate() && (model.definition.measures?.length || dashboard.tiles.some(item => needsTileRepair(item, model)))) {
      const button = $('update-dashboard-model');
      message(`Choose “${button.textContent}” to repair tiles and update the dashboard together.`);
      button.focus();
      return;
    }
    const queue = [tile, ...dashboard.tiles.filter(item => item.id !== tile.id && needsTileRepair(item, model))];
    configureTiles(queue, async (tiles, edited) => {
      const saved = await update({ tiles });
      if (saved !== report.dashboard) return;
      renderTiles({ runId: queue.length === 1 ? edited.id : null });
      if (queue.length > 1) void runAll();
    });
  }

  // Stage repairs locally. Only the final step submits the whole dashboard,
  // including a model change only when the author explicitly requested one.
  function configureTiles(queue, submit, saveLabel) {
    const { model, dashboard } = report;
    const tiles = new Map(dashboard.tiles.map(item => [item.id, item]));
    function configure(index) {
      if (signal.aborted || dashboard !== report.dashboard || model !== report.model) return;
      openTileEditor({
        tile: queue[index], model, catalog: report.catalog, onLoadDomain: report.loadDomainOptions,
        step: index + 1, total: queue.length, saveLabel,
        onNext: edited => {
          tiles.set(edited.id, edited);
          configure(index + 1);
        },
        onSave: edited => {
          if (dashboard !== report.dashboard || model !== report.model) throw new Error('The dashboard or model changed. Reopen the tile to continue.');
          tiles.set(edited.id, edited);
          return submit([...tiles.values()], edited);
        },
      });
    }
    configure(0);
  }
  async function moveTile(index, offset) {
    try {
      const tiles = [...report.dashboard.tiles], [tile] = tiles.splice(index, 1);
      tiles.splice(index + offset, 0, tile);
      if (await update({ tiles }) === report.dashboard) renderTiles();
    } catch (error) { if (report.dashboard) message(error.message); }
  }
  async function duplicateTile(tile) {
    try {
      const copied = { ...structuredClone(tile), id: crypto.randomUUID(), title: `${tile.title.slice(0, 120)} copy` };
      if (await update({ tiles: [...report.dashboard.tiles, copied] }) !== report.dashboard) return;
      renderTiles({ runId: copied.id });
    } catch (error) { if (report.dashboard) message(error.message); }
  }
  async function deleteTile(tile) {
    const origin = report.dashboard;
    await confirmAction({
      title: 'Delete tile?', message: `Remove “${tile.title}” from this dashboard?`,
      details: tile.measure ? 'The saved measure stays in the model.' : 'The model and database data are kept.',
      confirmLabel: 'Delete tile', onConfirm: async () => {
        if (report.dashboard !== origin) throw new Error('The dashboard changed. Review the tile before deleting it.');
        const patch = { tiles: origin.tiles.filter(t => t.id !== tile.id) };
        if (tile.measure) patch.removedMeasureTileIds = [tile.id];
        if (await update(patch) === report.dashboard) renderTiles();
      },
    });
  }

  async function dashboardDialog(mode = 'create') {
    if (report.saving || !checkLeave()) return;
    if (mode === 'duplicate' && modelNeedsUpdate() && report.dashboard.tiles.some(tile => tile.measure)) {
      message('Update the dashboard and review its saved measures before duplicating it.');
      $('update-dashboard-model').focus();
      return;
    }
    let modelList;
    if (mode === 'create') {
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
    let modelId = mode === 'create' ? '' : report.dashboard.modelId;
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
    if (mode === 'create') body.append(modelSelect('Schemoo model', modelList.map(m => [m.id, m.name]), '', value => {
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
          saved = await requestJson(API, { method: 'POST', body: { name: name.value.trim(), modelId, modelRevision: source.revision,
            optionalFilters: mode === 'duplicate' ? report.dashboard.optionalFilters || [] : [],
            selections: mode === 'duplicate' ? report.dashboard.selections : requiredSelections(source, source.explore?.selections),
            tiles: mode === 'duplicate' ? report.dashboard.tiles : [] } });
          if (signal.aborted || !dialog.open) return;
        }
        dialog.close();
        if (mode !== 'rename') await created(saved);
      } catch (failure) { error.textContent = failure.message; }
      finally { pending = false; unlock(); }
    };
    dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: title }), closeButton('Close dashboard dialog', () => { if (!pending) dialog.close(); })]), body, element('footer', { className: 'ui-dialog__actions' }, [error, submit]));
    dialog.oncancel = event => { if (pending) event.preventDefault(); };
    dialog.onclose = () => { disposeSelects(dialog); dialog.remove(); };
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
        saved = await persistDashboard(origin, source, { optionalFilters, selections });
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
  $('delete-dashboard').addEventListener('click', deleteDashboard, { signal });
  $('add-tile').addEventListener('click', () => editTile(newTile()), { signal });
  $('manage-dashboard-filters').addEventListener('click', manageDashboardFilters, { signal });
  $('update-dashboard-model').addEventListener('click', updateDashboardModel, { signal });
  return { update, tiles: { edit: editTile, move: moveTile, duplicate: duplicateTile, remove: deleteTile } };
}
