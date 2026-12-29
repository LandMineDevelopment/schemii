import { element } from '#common/dom.js';
import { disposeSelects } from '#model/select.js';
import { renderParameterValues } from '#model/filter-controls.js';
import { createSlicerDraft } from './filter-summary.js';
import { dashboardRepair, measureName, overrideText, repairPatch } from './repair-state.js';
import { lockForSave } from './save-dialog.js';

function button(text, action, label) {
  const control = element('button', { type: 'button', text, className: 'ui-button', attrs: { 'aria-label': label } });
  control.onclick = action;
  return control;
}
function list(items) {
  return items.length ? element('ul', {}, items.map(text => element('li', { text }))) : null;
}
function confirmLosses(losses, name) {
  if (!losses.length) return null;
  const check = element('input', { type: 'checkbox', attrs: { required: '', 'aria-label': `Confirm removals for ${name}` } });
  return element('div', { className: 'repair-losses' }, [
    element('strong', { text: 'Settings to remove' }), list(losses),
    element('label', {}, [check, 'Remove the listed settings on update']),
  ]);
}

function dashboardFilters(draft, model, catalog, onLoadDomain) {
  const { scopes } = model.definition;
  const offered = scopes.filter(scope => scope.requirement === 'optional');
  const values = element('div', { className: 'repair-values' }), choices = element('div', { className: 'repair-choices' });
  const controls = element('details', { className: 'repair-filters' }, [
    element('summary', { text: 'Dashboard filters' }), choices, values,
  ]);
  controls.open = !!(draft.losses.length || draft.messages.length);
  const removed = new Map();
  function render() {
    const slicers = createSlicerDraft(model, draft);
    disposeSelects(values);
    values.replaceChildren();
    if (slicers.scopes.length) renderParameterValues(values, {
      draft: slicers, catalog, force: true, optionalSelectionLabel: 'Activate', onLoadDomain,
      onChange: () => { draft.selections = slicers.selections; },
    });
  }
  for (const { id, label } of offered) {
    const toggle = element('input', { type: 'checkbox' });
    toggle.checked = draft.optionalFilters.includes(id);
    const loss = element('div');
    toggle.onchange = () => {
      loss.replaceChildren();
      if (toggle.checked) {
        draft.optionalFilters.push(id);
        if (removed.has(id)) draft.selections[id] = removed.get(id);
      } else {
        draft.optionalFilters = draft.optionalFilters.filter(value => value !== id);
        if (Object.hasOwn(draft.selections, id)) {
          removed.set(id, draft.selections[id]);
          loss.append(confirmLosses([overrideText(label || id, removed.get(id))], label || id));
          delete draft.selections[id];
        }
      }
      render();
    };
    choices.append(element('label', {}, [toggle, `Offer ${label || id}`]), loss);
  }
  render();
  return controls;
}

export const reviewingDashboard = () => !!document.querySelector('dialog.dashboard-repair[open]');

// The review owns the working copy. The viewer continues to own the authorized
// dashboard, including any slicer edits made before opening this dialog.
export async function openDashboardRepair({ dashboard, model, catalog, selections, modelLink, current,
  configureTiles, onLoadDomain, load, save, onError }) {
  const lifetime = new AbortController();
  const dialog = element('dialog', { className: 'ui-dialog dashboard-repair', attrs: { 'aria-label': 'Review dashboard update' } });
  const content = element('div', { className: 'repair-body' }, [
    element('p', { text: 'Checking tiles and filters…', attrs: { role: 'status' } }),
  ]);
  const header = element('header', { className: 'ui-dialog__head' }, [
    element('div', {}, [element('h2', { text: 'Review dashboard update' }),
      element('p', { className: 'hint', text: `${model.name} · v${dashboard.modelRevision} → v${model.revision}` })]),
  ]);
  if (modelLink) header.append(element('a', { text: 'Review model', className: 'ui-button',
    attrs: { href: modelLink, target: '_blank', rel: 'noopener' } }));
  const error = element('p', { className: 'error-message', attrs: { role: 'alert' } });
  const cancel = button('Cancel', close);
  const submit = button('', submitReview);
  submit.hidden = true;
  submit.classList.add('primary');
  dialog.append(header, content, element('footer', { className: 'ui-dialog__actions' }, [error, cancel, submit]));
  let draft, pending = false, dirty = false;
  function close() {
    if (pending || dirty && !window.confirm('Discard your dashboard repairs?')) return;
    dialog.close();
  }
  dialog.oncancel = event => { event.preventDefault(); close(); };
  dialog.oninput = () => { dirty = true; };
  dialog.onclose = () => { lifetime.abort(); disposeSelects(dialog); dialog.remove(); };
  window.addEventListener('beforeunload', event => {
    if (dirty && dialog.open) event.preventDefault();
  }, { signal: lifetime.signal });
  document.body.append(dialog);
  dialog.showModal();
  cancel.focus();

  const progress = element('p', { attrs: { role: 'status' } });
  const tiles = element('div');
  const remaining = () => draft.rows.filter(row => row.repair && !row.edited && !row.removed);
  function edit(rows) {
    configureTiles(rows.map(row => row.tile), edits => {
      if (!dialog.open || !current()) throw new Error('This dashboard changed. Reopen the review.');
      edits.forEach((tile, index) => Object.assign(rows[index], { tile, edited: true }));
      dirty = true;
      renderTiles();
      // Restore a keyboard target after the tile dialog returns to the review.
      requestAnimationFrame(() => { if (dialog.open) submit.focus(); });
    }, 'Stage changes', draft.exposed);
  }
  function renderTiles() {
    error.textContent = '';
    const count = remaining().length;
    const removedCount = draft.rows.filter(row => row.removed).length;
    const edits = draft.rows.filter(row => row.edited && !row.removed).length;
    progress.textContent = [`${draft.rows.length} ${draft.rows.length === 1 ? 'tile' : 'tiles'}`, count && `${count} to repair`,
      edits && `${edits} edited`, removedCount && `${removedCount} to remove`].filter(Boolean).join(' · ');
    submit.textContent = count ? 'Repair tiles' : `Update to v${model.revision}`;
    submit.hidden = false;
    tiles.replaceChildren();
    for (const row of draft.rows) {
      const { tile, removed, edited, messages, losses } = row;
      const status = removed ? 'Will be removed' : edited ? 'Changes staged' : row.repair ? 'Needs repair'
        : messages.length || losses.length ? 'Review' : 'No issues found';
      const summary = element('div', {}, [element('h3', { text: tile.title }), element('small', { text: status, className: removed || row.repair && !edited ? 'attention' : 'hint' })]);
      const actions = element('div', { className: 'actions' });
      if (!removed) actions.append(button('Edit', () => edit([row]), `Edit ${tile.title}`));
      const label = removed ? 'Undo' : 'Remove';
      const remove = button(label, () => {
        row.removed = !removed;
        dirty = true;
        renderTiles();
        row.remove.focus();
      }, `${label} ${tile.title}`);
      row.remove = remove;
      actions.append(remove);
      const section = element('section', { className: 'repair-tile' }, [
        element('div', { className: 'repair-row' }, [summary, actions]),
      ]);
      if (!removed) {
        if (!edited && messages.length) section.append(list(messages));
        if (edited && tile.measure) section.append(element('p', { text: `Saved measure · ${measureName(tile.measure, model)} · v${tile.measure.modelRevision}` }));
        else if (edited && row.original.measure) section.append(element('p', { text: 'Saved measure cleared' }));
        if (losses.length) {
          row.confirmation ||= confirmLosses(losses, tile.title);
          section.append(row.confirmation);
        }
      }
      tiles.append(section);
    }
  }
  async function submitReview() {
    if (pending || !current() || !dialog.open) return;
    const queue = remaining();
    if (queue.length) return edit(queue);
    const unchecked = content.querySelector('.repair-losses input:not(:checked)');
    if (unchecked) {
      error.textContent = 'Confirm the listed filter removals before updating.';
      const group = unchecked.closest('details');
      if (group) group.open = true;
      unchecked.focus();
      return;
    }
    pending = true;
    error.textContent = '';
    const unlock = lockForSave(dialog, submit);
    try {
      await save(repairPatch(draft));
      dialog.close();
    } catch (failure) {
      onError(failure);
      if (dialog.open) error.textContent = failure.message;
    } finally { pending = false; unlock(); }
  }

  try {
    const impact = await load(lifetime.signal);
    if (!current() || !dialog.open) return;
    draft = dashboardRepair(dashboard, model, catalog, selections, impact);
    content.replaceChildren(progress, element('p', { className: 'hint', text: 'Changes save together when you update the dashboard.' }));
    if (impact.dashboardCoverage === 'partial') content.append(element('p', { className: 'hint',
      text: 'Only part of the dashboard library was checked. Review this dashboard before saving.' }));
    if (draft.messages.length) content.append(list(draft.messages));
    if (draft.losses.length) content.append(confirmLosses(draft.losses, dashboard.name));
    if (model.definition.scopes.some(scope => scope.kind === 'required' || scope.requirement === 'optional')) {
      content.append(dashboardFilters(draft, model, catalog, onLoadDomain));
    }
    content.append(tiles);
    renderTiles();
    if (document.activeElement === cancel) submit.focus();
  } catch (failure) {
    if (!dialog.open || !current()) return;
    onError(failure);
    content.replaceChildren();
    error.textContent = failure.message;
    cancel.textContent = 'Close';
  }
}
