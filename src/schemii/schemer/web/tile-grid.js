import { canExpand } from './result-cache.js';
import { element } from '#common/dom.js';
import { createIconButton, createIconElement } from '#common/ui.js';
import { TILE_TYPES } from './dashboard-state.js';
import { renderVisualization } from './visualizations.js';
import { updateStreamStatus } from './scroll-results.js';
import { dashboardSnapshot, tileSnapshot } from './snapshot-status.js';

const kinds = new Map(TILE_TYPES);
const icons = { bar: 'bar-chart', line: 'line-chart', detail: 'rows', aggregate: 'tables', pivot: 'tables', kpi: 'kpi', donut: 'donut-chart' };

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
  const status = element('span', { className: 'tile-status', attrs: { id: 'snapshot-' + encodeURIComponent(id) } });
  const hint = element('span', { className: 'expand-hint' }, ['Expand', createIconElement('fit')]);
  const retry = element('button', { type: 'button', className: 'ui-button compact report-retry' });
  const card = element('article', { className: 'analytics-tile', dataset: { tileId: id }, attrs: { tabindex: 0, 'aria-describedby': status.id } },
    [body, element('footer', { className: 'tile-footer' }, [status, retry, hint])]);
  const entry = { card, body, status, hint, retry };
  retry.onclick = () => actions.retry(entry.tile);
  card.onclick = event => {
    if (!hint.hidden && !event.target.closest('button,details,select,label,a')) actions.expand(entry.tile);
  };
  card.onkeydown = event => {
    if (!hint.hidden && event.target === card && ['Enter', ' '].includes(event.key)) { event.preventDefault(); actions.expand(entry.tile); }
  };
  return entry;
}

function renderBody(entry, cache, data, placeholder) {
  const { body, tile } = entry;
  if (entry.cache === cache && entry.rowCount === data?.rows.length && entry.loading === data?.loading
    && entry.error === data?.error && entry.limited === data?.limitReached && entry.kind === tile.kind
    && entry.complete === data?.complete && entry.placeholder === placeholder && entry.snapshotAt === data?.snapshotAt) return;
  Object.assign(entry, { cache, rowCount: data?.rows.length, loading: data?.loading, error: data?.error,
    limited: data?.limitReached, complete: data?.complete, kind: tile.kind, placeholder, snapshotAt: data?.snapshotAt });
  if (!data) {
    body.replaceChildren(element('p', { className: 'empty-state', text: placeholder }));
    return;
  }
  if (data.error && !data.rows.length) {
    const busy = data.failure?.busy;
    const panel = element('div', { className: 'empty-state' }, [element('p', {
      className: busy ? 'busy-note' : 'tile-error', text: busy ? 'Reports are busy. No query started.' : data.error,
    })]);
    body.replaceChildren(panel);
    return;
  }
  renderVisualization(body, tile, data, { compact: true, modelId: entry.modelId });
  if (!['kpi', 'pivot'].includes(tile.kind)) updateStreamStatus(body, data, true);
}

function renderTile(entry, cache, placeholder) {
  const shown = cache?.previous || cache;
  const data = shown?.snapshot();
  renderBody(entry, shown, data, placeholder);
  const chartTruncated = data?.complete && !!entry.body.querySelector('.chart-partial-notice');
  const info = tileSnapshot(entry.tile, cache, data, chartTruncated);
  entry.snapshot = info;
  entry.card.dataset.state = info.tone;
  const { status, hint, retry, card } = entry;
  status.replaceChildren(info.status);
  for (const text of [info.stamp, info.comparison]) {
    if (text) status.append(element('span', { text }));
  }
  // A retained snapshot opens read-only, with its original refresh warning.
  retry.hidden = !cache?.error || !!cache.refresh || !!cache.failure?.busy || cache.failure?.stopState === 'requested';
  if (!retry.hidden) retry.textContent = entry.editable ? 'Retry tile' : 'Retry dashboard';
  hint.hidden = !canExpand(cache);
  card.tabIndex = hint.hidden ? -1 : 0;
  const showRun = cache?.previous && !cache.retainedPreview;
  hint.firstChild.textContent = showRun ? 'View run' : 'Expand';
  const action = showRun ? 'View current run' : 'Expand tile';
  card.setAttribute('aria-label', hint.hidden ? entry.tile.title : `${entry.tile.title}. ${action}`);
}

export function createTileGrid(host, streams, actions) {
  const summary = element('p', { className: 'snapshot-summary', attrs: { role: 'status', 'aria-label': 'Dashboard snapshots' } });
  host.before(summary);
  const entries = new Map(), dirty = new Set();
  let frame;
  function summarize() {
    const tiles = Array.from(entries.values(), entry => entry.snapshot);
    actions.describe?.(tiles);
    const labels = dashboardSnapshot(tiles);
    if (summary.textContent === labels.join(' ')) return;
    summary.replaceChildren();
    labels.forEach((text, index) => {
      if (index) summary.append(' ');
      summary.append(element(index ? 'span' : 'strong', { text }));
    });
  }
  function schedule(id) {
    if (!entries.has(id)) return;
    dirty.add(id);
    frame ??= requestAnimationFrame(() => {
      frame = null;
      for (const key of dirty) {
        const entry = entries.get(key);
        if (entry) renderTile(entry, streams.main.get(key), entry.placeholder);
      }
      dirty.clear();
      summarize();
    });
  }
  function clear() {
    cancelAnimationFrame(frame); frame = null;
    entries.clear(); dirty.clear(); host.replaceChildren();
    summary.replaceChildren();
  }
  // Reconcile structure only on document or filter edits. A result frame uses
  // the index above and cannot remount another tile or disturb its focus.
  function reconcile(tiles, editable, modelId, placeholder) {
    const existing = new Set(tiles.map(tile => tile.id));
    for (const [id, entry] of entries) {
      if (existing.has(id)) continue;
      dirty.delete(id);
      entry.card.remove(); entries.delete(id);
    }
    if (!tiles.length) {
      clear();
      actions.describe?.([]);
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
        entry.body.onchange = () => schedule(tile.id);
      }
      if (editable) {
        entry.earlier.disabled = index === 0;
        entry.later.disabled = index === tiles.length - 1;
      }
      if (host.children[index] !== card) host.insertBefore(card, host.children[index] || null);
      renderTile(entry, streams.main.get(tile.id), placeholder);
    });
    summarize();
  }
  return { schedule, clear, reconcile };
}
