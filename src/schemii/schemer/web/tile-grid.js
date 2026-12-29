import { element } from '#common/dom.js';
import { createIconButton, createIconElement } from '#common/ui.js';
import { TILE_TYPES } from './dashboard-state.js';
import { renderVisualization } from './visualizations.js';
import { updateStreamStatus, resultCount } from './scroll-results.js';

const startTime = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' });
const kinds = new Map(TILE_TYPES);
const icons = { bar: 'bar-chart', line: 'line-chart', detail: 'rows', aggregate: 'tables', kpi: 'kpi', donut: 'donut-chart' };

function tileHeader(entry, actions) {
  const { tile, editable } = entry;
  const title = element('div', { className: 'tile-title' }, [
    createIconElement(icons[tile.kind]),
    element('div', {}, [element('h2', { text: tile.title, title: tile.title }), element('small', { text: kinds.get(tile.kind) })]),
  ]);
  const header = element('header', { className: 'tile-header' }, [title]);
  if (!editable) return header;
  const button = (icon, label, action) => {
    const control = createIconButton({ icon, label: label + tile.title, className: 'ui-button' });
    control.onclick = () => action(entry.tile);
    return control;
  };
  const menu = element('details', { className: 'tile-menu ui-menu', attrs: { name: 'tile-actions' } });
  const trigger = element('summary', { className: 'ui-icon-button', title: 'Tile actions', attrs: { 'aria-label': `More actions for ${tile.title}` } }, [createIconElement('more')]);
  const contents = element('div', { className: 'tile-menu-content ui-menu__surface' });
  function item(text, action) {
    const control = element('button', { type: 'button', text });
    control.onclick = () => { menu.open = false; trigger.focus(); action(); };
    contents.append(control);
    return control;
  }
  entry.earlier = item('Move earlier', () => actions.move(entry.index, -1));
  entry.later = item('Move later', () => actions.move(entry.index, 1));
  item('Duplicate', () => actions.duplicate(entry.tile));
  item('Delete tile', () => actions.remove(entry.tile)).classList.add('danger-text');
  menu.append(trigger, contents);
  menu.onkeydown = event => {
    if (event.key === 'Escape') { menu.open = false; trigger.focus(); }
  };
  menu.onfocusout = event => { if (event.relatedTarget && !menu.contains(event.relatedTarget)) menu.open = false; };
  header.append(element('div', { className: 'tile-actions' }, [
    button('edit', 'Edit ', actions.edit), button('sql', 'SQL for ', actions.sql), menu,
  ]));
  return header;
}

function createCard(id, actions) {
  const body = element('div', { className: 'tile-body' });
  const status = element('span', { className: 'tile-status', attrs: { role: 'status' } });
  const hint = element('span', { className: 'expand-hint' }, ['Expand', createIconElement('fit')]);
  const card = element('article', { className: 'analytics-tile', dataset: { tileId: id }, attrs: { tabindex: 0 } },
    [body, element('footer', { className: 'tile-footer' }, [status, hint])]);
  const entry = { card, body, status };
  card.onclick = event => {
    if (!event.target.closest('button,details,select,label,a')) actions.expand(entry.tile);
  };
  card.onkeydown = event => {
    if (event.target === card && ['Enter', ' '].includes(event.key)) { event.preventDefault(); actions.expand(entry.tile); }
  };
  return entry;
}

function renderBody(entry, cache, actions, placeholder) {
  const { body, status, card, tile } = entry;
  const data = cache?.snapshot();
  if (entry.cache === cache && entry.rowCount === data?.rows.length && entry.loading === data?.loading
    && entry.error === data?.error && entry.limited === data?.limitReached && entry.kind === tile.kind
    && entry.complete === data?.complete && entry.placeholder === placeholder && entry.snapshotAt === data?.snapshotAt) return;
  if (entry.snapshotAt !== data?.snapshotAt) {
    entry.snapshotAt = data?.snapshotAt;
    status.title = data?.snapshotAt ? `Started ${new Date(data.snapshotAt).toLocaleString()}` : '';
    entry.started = data?.snapshotAt ? startTime.format(new Date(data.snapshotAt)) : '';
  }
  Object.assign(entry, { cache, rowCount: data?.rows.length, loading: data?.loading, error: data?.error,
    limited: data?.limitReached, complete: data?.complete, kind: tile.kind, placeholder });
  card.dataset.state = data?.error || data?.limitReached ? 'attention' : data?.loading ? 'loading' : data ? 'ready' : 'idle';
  if (!data) {
    body.replaceChildren(element('p', { className: 'empty-state', text: placeholder }));
    status.textContent = 'Not run';
    return;
  }
  if (data.error && !data.rows.length) {
    const busy = data.failure?.busy;
    status.textContent = busy ? 'Waiting for capacity' : 'Could not load';
    const panel = element('div', { className: 'empty-state' }, [element('p', {
      className: busy ? 'busy-note' : 'tile-error', text: busy ? 'Reports are busy. No query started.' : data.error,
    })]);
    if (!busy) {
      const retry = element('button', { type: 'button', className: 'ui-button', text: entry.editable ? 'Retry tile' : 'Retry dashboard' });
      retry.onclick = () => actions.retry(entry.tile);
      panel.append(retry);
    }
    body.replaceChildren(panel);
    return;
  }
  renderVisualization(body, tile, data, { compact: true, modelId: entry.modelId });
  if (tile.kind !== 'kpi') updateStreamStatus(body, data, true);
  const state = data.error ? 'interrupted' : data.limitReached ? 'preview limit' : data.loading ? 'loading…' : 'complete';
  const started = entry.started;
  status.textContent = !data.rows.length && data.loading ? 'Running…'
    : `${resultCount(tile, data)} · ${state}${started ? ' · ' + started : ''}`;
}

export function createTileGrid(host, streams, actions) {
  const entries = new Map();
  function schedule(id) {
    const entry = entries.get(id);
    if (!entry || entry.scheduled) return;
    entry.scheduled = requestAnimationFrame(() => {
      entry.scheduled = null;
      if (entries.get(id) === entry) renderBody(entry, streams.main.get(id), actions, entry.placeholder);
    });
  }
  function clear() {
    for (const entry of entries.values()) cancelAnimationFrame(entry.scheduled);
    entries.clear(); host.replaceChildren();
  }
  // Reconcile structure only on document or filter edits. A result frame uses
  // the index above and cannot remount another tile or disturb its focus.
  function reconcile(tiles, editable, modelId, placeholder) {
    const existing = new Set(tiles.map(tile => tile.id));
    for (const [id, entry] of entries) {
      if (existing.has(id)) continue;
      cancelAnimationFrame(entry.scheduled);
      entry.card.remove(); entries.delete(id);
    }
    if (!tiles.length) {
      host.replaceChildren(element('div', { className: 'empty-canvas' }, [
        createIconElement('schemer'), element('h2', { text: editable ? 'Add your first tile' : 'No tiles yet' }),
        editable ? 'Choose Add tile above to create a chart or report.' : 'New charts and reports will appear here.',
      ]));
      return;
    }
    host.querySelector('.empty-canvas')?.remove();
    tiles.forEach((tile, index) => {
      const entry = entries.get(tile.id) || createCard(tile.id, actions);
      entries.set(tile.id, entry);
      const headerChanged = entry.tile?.title !== tile.title || entry.tile?.kind !== tile.kind || entry.editable !== editable;
      Object.assign(entry, { tile, editable, index, modelId });
      const { card } = entry;
      if (headerChanged) {
        entry.header?.remove();
        entry.header = tileHeader(entry, actions);
        card.prepend(entry.header);
        card.dataset.kind = tile.kind;
        entry.body.querySelector('.line-chart, .donut-chart')?.setAttribute('aria-label', tile.title);
        card.setAttribute('aria-label', `${tile.title}. Expand tile`);
      }
      if (editable) {
        entry.earlier.disabled = index === 0;
        entry.later.disabled = index === tiles.length - 1;
      }
      if (host.children[index] !== card) host.insertBefore(card, host.children[index] || null);
      renderBody(entry, streams.main.get(tile.id), actions, placeholder);
    });
  }
  return { schedule, clear, reconcile };
}
