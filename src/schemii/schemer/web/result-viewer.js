import { QueryControl, stopText } from '#common/query-control.js';
import { resultCount, createResultGrid, updateStreamStatus } from './scroll-results.js';
import { element } from '#common/dom.js';
import { createIconButton, downloadContent } from '#common/ui.js';
import { renderVisualization } from './visualizations.js';
import { resultMeasureCount } from './dashboard-state.js';
import { chooseComponent, componentSummary } from './drill-components.js';
import { csvContent } from './report-state.js';
import { refreshLabel, snapshotTime, tileSnapshot } from './snapshot-status.js';
import { pivotScopeChips } from './pivot.js';
function selectionLabel({ table, column, value }, time) {
  if (value === null) return `${column} is NULL`;
  if (time && table === time.table && column === time.column) {
    return `${column} · ${time.granularity} starting ${value} (${time.timezone || 'UTC'})`;
  }
  return `${column} = ${JSON.stringify(value)}`;
}

function showStatus(host, tile, data, note = '') {
  const state = data.failure?.busy ? 'Waiting for capacity'
    : data.failure?.stopState ? stopText(data.failure.stopState)
    : data.error ? (data.rows.length ? 'Interrupted · partial result' : 'Query failed')
    : data.limitReached ? 'Preview limit reached' : data.loading ? (data.reading ? 'Reading source…' : 'Waiting for source…') : '';
  const time = (data.rows.length || data.complete) && snapshotTime(data.snapshotAt);
  const refresh = refreshLabel(data.refresh);
  const retained = refresh && refresh + (data.refresh === 'refreshing' ? ' · previous preview' : ' · stale preview');
  host.classList.toggle('attention', !!(retained || data.error || data.limitReached));
  host.textContent = [retained, resultCount(tile, data), state, time && 'Started ' + time, note].filter(Boolean).join(' · ');
}
function icon(name, label, callback) { const button = createIconButton({ icon: name, label, className: 'ui-button' }); button.onclick = callback; return button; }
export function openSql(plan, title = 'Executed SQL') {
  const dialog = element('dialog', { className: 'ui-dialog sql-dialog', attrs: { 'aria-label': title } });
  const status = element('p', { className: 'hint', attrs: { role: 'status' } });
  const copy = icon('copy', 'Copy SQL', async () => {
    try { await navigator.clipboard.writeText(plan.sql); status.textContent = 'SQL copied.'; }
    catch { status.textContent = 'Copy was unavailable. Select the SQL above to copy it.'; }
  });
  const code = element('pre', { attrs: { tabindex: 0 } }, [element('code', { text: plan.sql })]);
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: title }), element('div', { className: 'actions' }, [copy, icon('close', 'Close SQL', () => dialog.close())])]),
    element('div', { className: 'sql-body' }, [code, element('div', { className: 'query-notes' }, (plan.warnings || []).map(text => element('p', { text }))), status]));
  dialog.onclose = () => dialog.remove(); document.body.append(dialog); dialog.showModal();
}
function viewCell(value, name) {
  const dialog = element('dialog', { className: 'ui-dialog cell-dialog', attrs: { 'aria-label': `${name} value` } });
  const text = typeof value === 'object' && value !== null ? JSON.stringify(value, null, 2) : value === null ? 'NULL' : String(value);
  const content = element('textarea', { attrs: { readonly: '', 'aria-label': 'Full cell value' } }); content.value = text;
  const status = element('span', { attrs: { role: 'status' } });
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: name }), icon('close', 'Close value', () => dialog.close())]), content,
    element('footer', { className: 'ui-dialog__actions' }, [status, icon('copy', 'Copy cell value', async () => { try { await navigator.clipboard.writeText(text); status.textContent = 'Copied'; } catch { content.select(); status.textContent = 'Select and copy the value'; } })]));
  dialog.onclose = () => dialog.remove(); document.body.append(dialog); dialog.showModal();
}
function gridInteractions(host, result) {
  const viewport = host.querySelector('.data-grid-viewport'); if (!viewport) return;
  viewport.addEventListener('click', event => {
    const row = event.target.closest('tr[data-result-index]'); if (!row) return;
    if (event.target.closest('th')) { row.classList.toggle('selected-row'); return; }
    const cell = event.target.closest('td'); if (!cell || cell.classList.contains('drill-mark')) return;
    const column = cell.cellIndex - 1;
    viewCell(result.rows[Number(row.dataset.resultIndex)][column], result.columns[column].name);
  });
  viewport.addEventListener('keydown', event => { if (event.key === 'Enter' && event.target.matches('td:not(.drill-mark)')) { event.preventDefault(); event.target.click(); } });
}
export function openExpanded({ tile, modelId, cache, createDrillCache, hideDrill, retryAt = () => 0, onRefresh, onStop,
  refreshLabel = 'Refresh tile', verifyExport, planDetail, canExport = true, canDrill = true, canViewSql = true }) {
  const dialog = element('dialog', { className: 'expanded-dialog', attrs: { 'aria-label': tile.title } });
  const chartPane = element('section', { className: 'expanded-chart-pane' });
  const chartBody = element('div', { className: 'expanded-chart-body', attrs: { role: 'region', 'aria-label': `${tile.title} results` } });
  const detailPane = element('section', { className: 'drill-pane', hidden: true });
  const detailBody = element('div', { className: 'drill-body' });
  const chartTitle = element('button', { type: 'button', className: 'pane-title' }, [
    tile.title, element('span', { text: tile.kind === 'pivot' ? 'Show pivot' : tile.kind === 'aggregate' ? 'Show report' : 'Show chart' }),
  ]);
  const detailTitle = element('button', { type: 'button', className: 'pane-title', attrs: { 'aria-describedby': 'drill-scope' } }, [
    'Model detail rows', element('span', { text: 'Show details' }),
  ]);
  const chartFooter = element('footer', { className: 'viewer-footer' });
  const detailFooter = element('footer', { className: 'viewer-footer' });
  const chips = element('div', { className: 'filter-chips', attrs: { id: 'drill-scope' } });
  const change = element('button', { type: 'button', className: 'ui-button compact', text: 'Change component', hidden: true });
  change.onclick = () => startDrill(currentSelection);
  const chartStatus = element('span', { className: 'viewer-status', attrs: { role: 'status' } });
  const detailStatus = element('span', { className: 'viewer-status', attrs: { role: 'status' } });
  const chartActions = element('div', { className: 'actions' });
  const detailActions = element('div', { className: 'actions' });
  let currentSelection, exportRequest;
  const footers = new Map();
  function clearFooter(host) {
    const mounted = footers.get(host);
    footers.delete(host);
    mounted?.transfer?.abort();
    host.replaceChildren();
  }
  let detailCache, unsubscribeDrill, mainFrame, detailFrame;
  function scheduleMain() {
    mainFrame ??= requestAnimationFrame(() => { mainFrame = null; renderMain(); });
  }
  function scheduleDetails() {
    detailFrame ??= requestAnimationFrame(() => { detailFrame = null; renderDetails(); });
  }
  function pane(which) {
    dialog.classList.toggle('show-details', which === 'details');
    chartTitle.setAttribute('aria-expanded', which === 'chart');
    detailTitle.setAttribute('aria-expanded', which === 'details');
  }
  function closeDetails() {
    exportRequest?.abort();
    clearFooter(detailFooter);
    unsubscribeDrill?.(); unsubscribeDrill = null;
    cancelAnimationFrame(detailFrame); detailFrame = null;
    hideDrill(detailCache);
    detailCache = currentSelection = null;
    detailBody.replaceChildren(); chips.replaceChildren();
    detailStatus.textContent = '';
    closeRows.textContent = 'Close details';
    change.hidden = true;
    detailPane.hidden = true;
  }
  function mustCloseDetails() {
    return !detailPane.hidden && (!detailCache?.reusable || detailCache.loading || detailCache.disposed);
  }
  function returnToChart(close = false) {
    if (close || mustCloseDetails()) closeDetails();
    pane('chart');
    (chartBody.querySelector('[aria-pressed=true]') || chartTitle).focus();
  }
  function onVisibilityChange() {
    if (document.hidden) {
      exportRequest?.abort();
      if (mustCloseDetails()) returnToChart(true);
    }
  }
  document.addEventListener('visibilitychange', onVisibilityChange);
  chartTitle.onclick = () => returnToChart();
  detailTitle.onclick = () => pane('details');
  dialog.oncancel = event => {
    if (!detailPane.hidden && !detailCache) { event.preventDefault(); returnToChart(true); }
  };
  function showScope(selected, component) {
    const grouped = selected.dimensions.length > 0;
    chips.hidden = !grouped && !component && !selected.pivotScope;
    if (component) chips.append(componentSummary(component, grouped));
    if (selected.pivotScope) chips.append(...pivotScopeChips(selected, cache.plan.pivot));
    else if (grouped && component?.grain !== 'total') {
      chips.append(component || !cache.plan.drillComponents ? 'Filtered to' : 'Selected group',
        ...selected.dimensions.map(d => element('span', { text: selectionLabel(d, tile.timeAnalysis) })));
    }
    detailPane.hidden = false;
    pane('details');
  }
  function startDrill(mark) {
    if (!dialog.open || cache.disposed || !cache.plan?.drillAvailable || !canDrill) return;
    const plan = cache.plan;
    if (!plan.drillComponents) return showDetails(mark);
    closeDetails();
    detailTitle.firstChild.textContent = 'Contributing records';
    detailFooter.hidden = true;
    if (detailSql) detailSql.hidden = true;
    showScope(mark);
    chooseComponent(detailBody, plan.drillComponents, mark, selection => {
      if (cache.plan === plan) showDetails(selection);
    });
  }
  function showDetails(selected, refresh = false) {
    if (!dialog.open || cache.disposed || !cache.plan?.drillAvailable || !canDrill || Date.now() < retryAt()) return;
    const component = cache.plan.drillComponents?.find(item => item.componentIndex === selected.componentIndex);
    if (cache.plan.drillComponents && !component) return;
    if (!refresh && detailCache?.complete && !mustCloseDetails()
      && JSON.stringify(currentSelection) === JSON.stringify(selected)) {
      pane('details'); detailTitle.focus();
      return;
    }
    closeDetails();
    currentSelection = selected;
    detailCache = createDrillCache(selected, refresh);
    unsubscribeDrill = detailCache.subscribe(scheduleDetails);
    detailTitle.firstChild.textContent = selected.pivotScope ? 'Contributing records' : component ? 'Raw contributing records' : 'Model detail rows';
    if (detailSql) detailSql.hidden = false;
    change.hidden = !component;
    showScope(selected, component);
    detailTitle.focus();
    if (detailCache.hasMore) void detailCache.loadMore();
    else renderDetails();
  }
  function footer(host, stream, snapshot) {
    host.hidden = !canExport;
    if (!canExport) return;
    const selection = host === detailFooter;
    const existing = footers.get(host);
    if (existing?.stream === stream) return existing.update(snapshot);
    clearFooter(host);
    const status = element('span', { className: 'hint', attrs: { role: 'status' } });
    host.append(status);
    let csv, displayedRows;
    if (verifyExport) {
      csv = element('button', { type: 'button', className: 'ui-button', text: 'Cached CSV',
        title: selection ? 'Export cached records for this selection as CSV' : 'Export cached rows as CSV' });
      csv.onclick = async () => {
        exportRequest?.abort();
        const controller = exportRequest = new AbortController();
        const count = displayedRows;
        csv.disabled = true;
        try {
          if (await verifyExport(stream, controller.signal) && dialog.open && !stream.disposed) {
            // Rows may arrive while the access check runs. Keep the subset
            // the user chose, without retaining it if access is revoked.
            const rows = stream.rows.slice(0, count);
            downloadContent(csvContent({ columns: stream.columns, rows }), 'schemer-cached-rows.csv', 'text/csv;charset=utf-8');
          }
        } catch (error) { status.textContent = error.message; }
        finally { csv.disabled = false; }
      };
      host.append(csv);
    }
    const download = element('button', { type: 'button', className: 'ui-button',
      text: selection ? 'Download selected records' : 'Download full results',
      title: 'Runs a fresh query. Results may differ from this preview.' });
    const note = element('small', { className: 'export-snapshot-note' });
    const fresh = selection ? 'Download reads the selection from the source again.' : 'Download runs a fresh query on the source.';
    const mounted = {
      stream, transfer: null,
      update(result) {
        displayedRows = result.rows.length;
        const cached = csv && displayedRows > 0;
        if (csv) csv.hidden = !cached;
        const partial = !result.complete || result.limitReached;
        const unit = !selection && tile.kind === 'pivot' ? 'occupied cell' : 'row';
        const subset = `Cached CSV saves ${displayedRows} ${unit}${displayedRows === 1 ? '' : 's'}${partial ? ' (partial)' : ''} from this browser. `;
        note.textContent = (cached ? subset : '') + fresh;
        if (!mounted.transfer) download.disabled = !stream.download || stream.disposed;
      },
    };
    footers.set(host, mounted);
    mounted.update(snapshot);
    download.onclick = async () => {
      if (mounted.transfer) {
        download.disabled = true;
        status.textContent = 'Stopping download…';
        mounted.transfer.abort();
        return;
      }
      const controller = new AbortController(), control = new QueryControl();
      mounted.transfer = controller;
      const label = download.textContent, title = download.title;
      download.textContent = 'Stop download';
      download.title = 'Stop this download only';
      try {
        const state = await stream.download(control, controller.signal, text => { status.textContent = text; });
        status.textContent = state === 'completed' && !control.stopping
          ? 'Transfer finished. Check browser downloads.' : stopText(state);
      } catch (error) { status.textContent = error.message; }
      finally {
        mounted.transfer = null;
        download.textContent = label;
        download.title = title;
        download.disabled = !stream.download || stream.disposed;
      }
    };
    host.append(download, note);
  }
  function renderMain() {
    if (!dialog.open) return;
    // A replacement may also fail while its progress dialog is already open.
    const preview = cache.retainedPreview;
    const result = (preview || cache).snapshot();
    renderVisualization(chartBody, tile, result, { modelId: preview ? null : modelId, canExport: canExport && !preview, onGrid: gridInteractions,
      onDrill: preview || !canDrill || tile.kind === 'detail' ? null : startDrill });
    if (!['kpi', 'pivot'].includes(tile.kind)) updateStreamStatus(chartBody, result);
    if (preview) {
      const info = tileSnapshot(tile, cache, result);
      chartStatus.classList.add('attention');
      chartStatus.textContent = [info.status, info.stamp].filter(Boolean).join(' · ');
      tileSql?.remove();
    } else showStatus(chartStatus, tile, result);
    if (preview || (tile.kind !== 'detail' && (result.rows.length || tile.kind === 'pivot') && !resultMeasureCount(tile, result))) {
      closeDetails();
      pane('chart');
      clearFooter(chartFooter);
      chartFooter.hidden = true;
    } else footer(chartFooter, cache, result);
    stop.hidden = !result.loading;
    refresh.hidden = result.loading;
    refresh.disabled = cache.failure?.stopState === 'requested' || Date.now() < retryAt();
  }
  function renderDetails() {
    if (!dialog.open || !detailCache) return;
    const data = detailCache.snapshot();
    closeRows.textContent = data.loading ? 'Stop details' : 'Close details';
    const wrongPivot = currentSelection.pivotScope && (data.plan?.drill !== true || data.plan.pivot || data.plan.measure
      || data.plan.drillComponents || data.plan.pivotScope !== currentSelection.pivotScope);
    if (wrongPivot && (data.rows.length || data.complete)) {
      clearFooter(detailFooter);
      detailFooter.hidden = true;
      detailBody.replaceChildren(element('p', { className: 'empty-state', text: 'These rows do not match this pivot selection. Refresh the dashboard.' }));
      detailStatus.textContent = '';
      return;
    }
    if (data.rows.length) {
      const grid = detailBody.querySelector('.data-grid-viewport');
      if (grid) grid.updateResult(data);
      else {
        detailBody.replaceChildren(createResultGrid(data));
        gridInteractions(detailBody, data);
      }
      updateStreamStatus(detailBody, data);
    } else {
      const text = data.error || (data.limitReached ? 'No rows fit in this preview.' : data.loading ? 'Loading detail rows…' : 'No matching detail rows.');
      detailBody.replaceChildren(element('p', { className: 'empty-state', text }));
    }
    if (data.error && data.failure?.stopState !== 'requested' && !detailBody.querySelector('.report-retry')) {
      const retry = element('button', { type: 'button', className: 'ui-button', text: 'Retry detail rows' });
      retry.classList.add('report-retry');
      retry.disabled = Date.now() < retryAt();
      retry.onclick = () => showDetails(currentSelection, true);
      detailBody.append(retry);
    }
    const warning = data.plan?.warnings?.some(w => w.includes('repeat') || w.includes('DISTINCT'));
    showStatus(detailStatus, { kind: 'detail' }, data, warning ? 'Related or repeated rows may differ from the measure count' : '');
    if (wrongPivot || (currentSelection.componentIndex !== undefined && data.plan?.drill !== true)) {
      clearFooter(detailFooter);
      detailFooter.hidden = true;
    } else footer(detailFooter, detailCache, data);
  }
  const tileSql = canViewSql ? icon('sql', 'Show tile SQL', () => { if (cache.plan?.sql) openSql(cache.plan, `${tile.title} · executed SQL`); }) : null;
  if (tileSql) chartActions.append(tileSql);
  const refresh = icon('refresh', refreshLabel, () => { dialog.close(); onRefresh(); });
  refresh.classList.add('report-retry');
  const stop = element('button', { type: 'button', className: 'ui-button compact', text: 'Stop dashboard',
    title: 'Stop dashboard queries', attrs: { 'aria-label': 'Stop dashboard queries' } });
  stop.onclick = () => { dialog.close(); onStop(); };
  chartActions.append(refresh, stop, icon('close', 'Close expanded tile', () => dialog.close()));
  const detailSql = canViewSql && icon('sql', 'Show detail SQL', () => {
    if (!detailCache || detailCache.disposed) return;
    if (detailCache.plan?.sql) openSql(detailCache.plan, 'Detail rows · executed SQL');
    else {
      const requested = currentSelection;
      planDetail?.(requested, () => dialog.open && dialog.classList.contains('show-details')
        && requested === currentSelection && !detailCache?.disposed);
    }
  });
  if (detailSql) detailActions.append(detailSql);
  const closeRows = element('button', { type: 'button', className: 'ui-button', text: 'Close details' });
  closeRows.onclick = () => {
    if (detailCache?.loading) void detailCache.close();
    else returnToChart(true);
  };
  detailActions.append(closeRows);
  chartPane.append(element('header', { className: 'expanded-pane-header' }, [element('div', {}, [chartTitle, chartStatus]), chartActions]), chartBody, chartFooter);
  detailPane.append(element('header', { className: 'expanded-pane-header' }, [element('div', {}, [detailTitle, chips, change, detailStatus]), detailActions]), detailBody, detailFooter);
  dialog.append(chartPane, detailPane);
  dialog.onkeydown = event => {
    if (event.key !== 'Tab' || event.defaultPrevented) return;
    // Without an export footer the active mark or cell may be the final
    // focusable element. Wrap both directions within the current panes.
    const stops = [...dialog.querySelectorAll('button:enabled, select:enabled, [tabindex="0"]')]
      .filter(node => node.tabIndex >= 0 && node.getClientRects().length);
    const first = stops[0], last = stops.at(-1);
    if (event.target === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  };
  const unsubscribe = cache.subscribe(scheduleMain);
  dialog.onclose = () => {
    document.removeEventListener('visibilitychange', onVisibilityChange);
    clearFooter(chartFooter);
    unsubscribe(); cancelAnimationFrame(mainFrame); closeDetails(); dialog.remove();
  };
  document.body.append(dialog); pane('chart'); dialog.showModal(); renderMain();
}
