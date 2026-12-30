import { element } from '#common/dom.js';
import { createResultGrid, updateStreamStatus } from './scroll-results.js';
import { dimensionLabel, lineSeries, linePath, lineTicks, measureTicks } from './chart-dimensions.js';
import { barColor, barGroups, dimensionName } from './bar-series.js';
import { chartNotice, chartPreview } from './chart-preview.js';
import { timeSeries } from './time-analysis.js';
import { completeDrillRoles, isKpiMeasure, kpiGuidance, markSelection, resultMeasureCount } from './dashboard-state.js';
import { repetitionNotice } from '#model/repetition.js';
import { compareKpi, comparisonSummary, savedKpiValue } from './kpi-comparison.js';
import { pivotMatrix, renderPivot } from './pivot.js';
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 });
const label = value => value === null ? 'NULL' : String(value);
const numeric = value => value !== null && value !== '' && Number.isFinite(Number(value));
const format = value => numeric(value) ? number.format(Number(value)) : label(value);
function svg(tag, attributes = {}) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
  return node;
}
function actionable(node, text, callback) {
  if (!callback) return;
  node.setAttribute('tabindex', '-1'); node.setAttribute('role', 'button'); node.setAttribute('aria-label', text);
  node.classList.add('drill-mark');
  function select(event) {
    event.stopPropagation();
    node.closest('.expanded-chart-body')?.querySelector('[aria-pressed=true]')?.removeAttribute('aria-pressed');
    node.setAttribute('aria-pressed', 'true');
    callback();
  }
  node.onclick = select;
  node.onkeydown = event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); select(event); } };
}
// Keep one tab stop per chart. The table viewport manages its cells separately.
function chartNavigation(viewport) {
  // The scroll region owns the Tab stop until the chart renders a drillable
  // mark. The displayed metric can change this even with the same permissions.
  if (viewport) viewport.tabIndex = 0;
  const marks = [];
  let current;
  return (node, text, callback) => {
    if (!callback) return;
    actionable(node, text, callback);
    const index = marks.push(node) - 1;
    if (!index) {
      if (viewport) viewport.tabIndex = -1;
      current = node;
      node.tabIndex = 0;
    }
    node.onfocus = () => {
      current.tabIndex = -1;
      current = node;
      current.tabIndex = 0;
    };
    node.addEventListener('keydown', event => {
      let next;
      switch (event.key) {
        case 'Home': next = 0; break;
        case 'End': next = marks.length - 1; break;
        case 'ArrowRight': case 'ArrowDown': next = Math.min(index + 1, marks.length - 1); break;
        case 'ArrowLeft': case 'ArrowUp': next = Math.max(index - 1, 0); break;
        default: return;
      }
      event.preventDefault();
      marks[next].focus({ preventScroll: true });
      marks[next].scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });
  };
}

function kpiMessage(tile, result, count) {
  if (result.error) return result.error;
  if (result.failure || result.stale) return 'The KPI is out of date. Refresh to try again.';
  if (result.limitReached || result.visualTruncated) return 'The preview was truncated. Refresh to get a complete KPI.';
  if (result.loading || result.hasMore) return 'Waiting for the complete KPI…';
  if (!result.complete) return 'The KPI is incomplete. Refresh to try again.';
  if (result.plan?.scalar !== true || !isKpiMeasure(tile, count)) return kpiGuidance;
  if (Boolean(tile.measure) !== Boolean(result.plan.measure)) {
    return 'The result does not match this KPI. Refresh the dashboard.';
  }
  if (!result.rows.length) return '';
  if (result.rows.length > 1 || result.cachedRows > 1 || result.columns.length > 1 || result.rows[0]?.length > 1) {
    return 'This result contains more than one value. Use an aggregation report to see all groups.';
  }
  if (!result.columns[0] || !Array.isArray(result.rows[0]) || result.rows[0][0] === undefined) {
    return 'The KPI is missing its value. Refresh to try again.';
  }
  return '';
}

// One render per mounted view. Removing the content also releases its
// snapshot and callbacks. Rows only append within a single ResultCache.
const rendered = new WeakMap();
export function renderVisualization(host, tile, fullResult, settings = {}) {
  const { compact = false, modelId } = settings;
  // Viewer projections hide the configured detail fields. The plan supplies
  // eligibility separately from the caller's current permission to drill.
  const plan = fullResult.plan;
  if (tile.kind === 'pivot' && fullResult.rows.length) {
    const matrix = pivotMatrix(tile, fullResult);
    if (!matrix) {
      host.replaceChildren(element('p', { className: 'empty-state', text: 'The result does not match this pivot. Refresh the dashboard.' }));
      return;
    }
    return renderPivot(host, tile, fullResult, matrix, compact, !compact && plan.drillAvailable === true && settings.onDrill);
  }
  const count = resultMeasureCount(tile, fullResult);
  const onDrill = count && plan?.drillAvailable === true && (!plan.drillComponents || completeDrillRoles(plan.drillComponents))
    ? settings.onDrill : null;
  const message = fullResult.rows.length && tile.kind !== 'detail' && !count ? 'The result does not match this tile. Refresh the dashboard.'
    : tile.kind === 'kpi' ? kpiMessage(tile, fullResult, count) : '';
  if (message || !fullResult.rows.length) {
    const text = message || (fullResult.loading ? 'Waiting for the first rows…' : fullResult.error ? fullResult.error
      : fullResult.limitReached ? 'No rows fit in this preview.' : 'No matching rows for these slicers and filters.');
    host.replaceChildren(element('p', { className: 'empty-state', text }));
    return;
  }
  const options = [['values', 'Period values'], ...(tile.timeAnalysis && tile.timeAnalysis.comparison !== 'none' ? [['change', 'Absolute change'], ['percent', 'Percentage change']] : []), ...(tile.timeAnalysis?.runningTotal ? [['running', 'Running totals']] : [])];
  const metric = options.some(([value]) => value === host.dataset.timeMetric) ? host.dataset.timeMetric : 'values';
  if (host.dataset.timeMetric !== metric) host.dataset.timeMetric = metric;
  const selectedSeries = timeSeries(tile, metric, count);
  const series = tile.kind === 'donut' ? selectedSeries.slice(0, 1) : selectedSeries;
  const chart = ['bar', 'line', 'donut'].includes(tile.kind);
  const grid = tile.kind === 'detail' || tile.kind === 'aggregate' || (chart && !compact && host.dataset.chartView === 'rows');
  const result = grid ? fullResult : chartPreview({ ...tile, measures: series }, fullResult);
  const previous = rendered.get(host.firstElementChild);
  const group = host.dataset.barGroupIndex;
  const sameRows = previous?.result.rows === fullResult.rows;
  const reuse = sameRows && previous.tile === tile && previous.modelId === modelId
    && previous.compact === compact && previous.onDrill === onDrill && previous.metric === metric
    && previous.group === group && previous.grid === grid && (grid || previous.shown === result.rows.length);
  const view = reuse ? previous : { tile, modelId, onDrill, compact, metric, group, count, chart, grid, shown: result.rows.length };
  view.result = fullResult;
  view.settings = settings;
  if (reuse) {
    if (grid) host.querySelector('.data-grid-viewport').updateResult(result);
  } else {
    const top = sameRows ? host.scrollTop : 0, left = sameRows ? host.scrollLeft : 0;
    const keepToggle = sameRows && !grid && host.querySelector('.chart-view-tools button:focus');
    host.replaceChildren();
    const repetition = repetitionNotice(result.plan, { modelId });
    if (repetition) host.append(repetition);
    drawPlot(host, tile, result, view, options, series);
    if (keepToggle) host.querySelector('.chart-view-tools button')?.focus({ preventScroll: true });
    if (top) host.scrollTop = top;
    if (left) host.scrollLeft = left;
  }
  if (chart) updateNotices(host, grid ? 'rows' : tile.kind, result, settings);
  rendered.set(host.firstElementChild, view);
}

function updateNotices(host, kind, result, { canExport }) {
  const text = chartNotice(kind, result, canExport);
  const donut = host.querySelector('.donut-total');
  if (donut) donut.textContent = text ? 'Preview' : donut.dataset.total;
  let notice = host.querySelector('.chart-partial-notice');
  if (!text) { notice?.remove(); return; }
  if (!notice) {
    notice = element('p', { className: 'chart-partial-notice' });
    const tools = host.querySelector('.chart-view-tools');
    const warning = host.querySelector('.aggregation-warning');
    if (tools) tools.append(notice);
    else if (warning) warning.after(notice);
    else host.prepend(notice);
  }
  if (notice.textContent !== text) notice.textContent = text;
}

function drawPlot(host, tile, result, view, options, series) {
  const { compact, onDrill, metric } = view;
  const redraw = focusLabel => {
    renderVisualization(host, tile, view.result, view.settings);
    updateStreamStatus(host, view.result, compact);
    if (focusLabel) [...host.querySelectorAll('select')].find(node => node.getAttribute('aria-label') === focusLabel)?.focus();
  };
  const drill = (row, index) => onDrill && index !== null ? () => onDrill(markSelection(tile, row, index)) : null;
  if (view.chart && !compact) {
    const toggle = element('button', { type: 'button', className: 'ui-button', text: view.grid ? 'Back to chart' : 'View cached rows' });
    const tools = element('div', { className: 'chart-view-tools' }, [toggle]);
    if (view.grid) {
      host.tabIndex = -1;
      tools.append(element('p', { className: 'hint', text: 'Use arrows to move. Ctrl+End jumps to the last cached row. Escape returns to the chart.' }));
    }
    toggle.onclick = () => {
      host.dataset.chartView = view.grid ? 'chart' : 'rows';
      host.scrollTop = host.scrollLeft = 0;
      redraw();
      host.querySelector(view.grid ? '.chart-view-tools button' : 'td[tabindex="0"]').focus();
    };
    host.append(tools);
  }
  if (view.grid) {
    const grid = createResultGrid(result, (tr, rowIndex) => {
      if (!onDrill) return;
      const cells = [...tr.querySelectorAll('td')], offset = tile.dimensions.length;
      const group = cells.slice(0, offset).map((cell, index) => `${result.columns[index].name} ${cell.textContent}`);
      cells.slice(offset, offset + view.count).forEach((td, index) => {
        const measure = `${result.columns[offset + index].name} ${td.textContent}`;
        actionable(td, `View records for ${[...group, measure].join(' · ')}`, drill(result.rows[rowIndex], index));
      });
    });
    if (view.chart) grid.onkeydown = event => {
      if (event.key === 'Escape') { event.preventDefault(); host.querySelector('.chart-view-tools button').click(); }
    };
    if (tile.timeAnalysis && onDrill) host.append(element('p', { className: 'hint', text: 'Select a period’s base measure to see its contributing records. Comparison and running-total columns combine periods and do not drill through.' }));
    host.append(grid);
    view.settings.onGrid?.(grid, result);
    return;
  }
  const chartMark = chartNavigation(compact ? null : host);
  if (tile.kind === 'kpi') {
    const raw = result.rows[0][0], name = result.columns[0].name;
    const saved = result.plan.measure ?? result.plan.kpiPresentation;
    const presentation = !tile.measures?.length && saved?.displayFormat ? saved : null;
    const comparison = tile.comparison && compareKpi(raw, tile.comparison, presentation);
    const text = tile.comparison ? comparison?.actual ?? (raw === null ? 'NULL' : 'Unavailable')
      : presentation ? savedKpiValue(raw, presentation)
      : typeof raw === 'number' ? format(raw) : label(raw);
    const units = presentation?.units?.trim();
    const caption = units && !(presentation.displayFormat === 'percent' && units === '%') ? name + ' · ' + units : name;
    const value = element('div', { className: 'kpi-value' }, [element('strong', { text }), element('span', { text: caption })]);
    if (presentation) {
      value.classList.add('saved-kpi');
      value.style.setProperty('--kpi-length', Math.max(1, text.length));
    }
    const action = tile.comparison || presentation ? `View contributing records for ${caption}, ${text}` : 'View contributing records';
    chartMark(value, action, drill(result.rows[0], 0));
    host.append(tile.comparison ? comparisonSummary(value, tile.comparison, comparison, presentation) : value);
    return;
  }
  if (tile.timeAnalysis && options.length > 1) {
    const select = element('select', { attrs: { 'aria-label': 'Displayed time measure' } });
    options.forEach(([value, text]) => select.append(element('option', { text, attrs: { value } })));
    select.value = metric;
    select.onclick = event => event.stopPropagation();
    select.onchange = () => { host.dataset.timeMetric = select.value; redraw('Displayed time measure'); };
    host.append(element('label', { className: 'time-chart-control' }, ['Show', select]));
    if (!compact) host.append(element('p', { className: 'hint', text: 'Missing comparisons have no chart mark. Partial periods use the available filtered data.' }));
  }
  if (result.rows.some(row => series.some(({ column }) => row[column] !== null && !numeric(row[column])))) {
    host.append(element('p', { className: 'empty-state error', text: 'This chart needs numeric measures. Edit the tile to choose a numeric measure.' })); return;
  }
  const comparing = metric === 'values' && series.some(item => item.drill === null);
  const drillable = onDrill && series.some(item => item.drill !== null);
  if (tile.kind === 'bar') {
    const groupIndex = Math.min(Math.max(0, Number(host.dataset.barGroupIndex) || 0), tile.dimensions.length - 1);
    const grouped = barGroups(tile, result, series, groupIndex);
    const multidimensional = tile.dimensions.length > 1;
    const toolbar = element('div', { className: 'bar-toolbar' });
    toolbar.onclick = event => event.stopPropagation();
    if (multidimensional) {
      const select = element('select', { attrs: { 'aria-label': 'Group bars by' } });
      tile.dimensions.forEach((_, index) => select.append(element('option', { text: dimensionName(tile, index), attrs: { value: index } })));
      select.value = String(groupIndex);
      select.onclick = event => event.stopPropagation();
      select.onchange = () => { host.dataset.barGroupIndex = select.value; redraw('Group bars by'); };
      toolbar.append(element('label', { className: 'bar-group-control' }, ['Group by', select]));
    }
    if (multidimensional) toolbar.append(element('span', { text: grouped.seriesDimensions.map(index => dimensionName(tile, index)).join(' · ') }));
    if (series.length === 1) toolbar.append(element('span', { className: 'bar-measure-caption', text: result.columns[series[0].column].name }));
    const header = element('div', { className: 'bar-chart-header' }, [toolbar]);
    if (drillable) header.append(element('p', { className: 'drill-hint',
      text: comparing ? 'Select a current-period bar to view records.' : 'Select a bar to view records.' }));
    const chart = element('div', { className: `bar-chart${multidimensional ? ' grouped-bars' : ''}` });
    const values = result.rows.flatMap(row => series.map(({ column }) => Number(row[column] ?? 0)));
    const min = values.reduce((a, b) => Math.min(a, b), 0), max = values.reduce((a, b) => Math.max(a, b), 0), span = max - min || 1;
    for (const { label: groupLabel, bars } of grouped.groups) {
      const group = element('section', { className: 'bar-group', attrs: { 'aria-label': groupLabel } }, [element('div', { className: 'bar-label', text: groupLabel })]);
      for (const { row, series: item } of bars) {
        const { column, drill: measureIndex } = item;
        const n = Number(row[column] ?? 0);
        const bar = element('div', { className: 'bar-mark' });
        bar.style.left = `${(Math.min(0, n) - min) / span * 100}%`; bar.style.width = `${Math.abs(n) / span * 100}%`; if (!numeric(row[column])) bar.hidden = true; bar.style.background = item.color;
        const axis = element('span', { className: 'zero-axis' }); axis.style.left = `${-min / span * 100}%`;
        const track = element('div', { className: 'bar-track' }, [axis, bar]);
        const value = format(row[column]);
        const text = `${dimensionLabel(tile, row)}: ${value}`;
        const rowNode = element('div', { className: 'bar-value-row', title: `${text} · ${item.name}`, dataset: { seriesKey: item.key } });
        if (multidimensional || series.length > 1) rowNode.append(element('span', { className: 'bar-series-label', text: item.label, title: item.label }));
        rowNode.append(track, element('span', { className: 'bar-number', text: value }));
        rowNode.style.setProperty('--series-color', item.color);
        chartMark(bars.length === 1 ? group : rowNode, `${text}${series.length > 1 ? ` · ${item.name}` : ''}. View records`, drill(row, measureIndex));
        group.append(rowNode);
      }
      chart.append(group);
    }
    if (compact && (grouped.groups.length > 5 || grouped.groups.length * grouped.series.length > 5)) {
      toolbar.append(element('span', { className: 'chart-overflow', text: 'Scroll for more ↓' }));
    }
    if (!multidimensional && series.length === 1) {
      const axis = element('div', { className: 'bar-axis', attrs: { 'aria-hidden': 'true' } });
      const ticks = measureTicks(tile, metric, min, max, 2);
      axis.append(...ticks.map(value => element('span', { text: format(value) })));
      chart.append(axis);
    }
    host.append(header, chart); return;
  }
  if (tile.kind === 'line') {
    const lines = lineSeries(tile, result, series);
    const legend = element('div', { className: 'chart-legend' });
    lines.series.forEach(({ label: name, drill }, index) => {
      const text = comparing && drill !== null ? `${name} · Current` : name;
      const item = element('span', { text });
      item.classList.toggle('comparison-key', comparing && drill === null);
      item.style.setProperty('--series-color', barColor(index)); legend.append(item);
    });
    if (drillable && comparing) host.append(element('p', { className: 'drill-hint', text: 'Select a filled point to view current-period records.' }));
    const values = result.rows.flatMap(row => series.map(({ column }) => row[column])).filter(numeric).map(Number);
    const low = values.reduce((a, b) => Math.min(a, b), 0), high = values.reduce((a, b) => Math.max(a, b), 1), span = high - low || 1;
    const chart = svg('svg', { class: 'line-chart', role: onDrill ? 'group' : 'img', 'aria-label': tile.title });
    const axis = element('div', { className: 'line-axis' });
    const plot = element('div', { className: 'line-plot' }, [chart, axis]);
    const viewport = element('div', { className: 'line-viewport' }, [plot]);
    const intervals = lines.axis.at(-1).index;
    // Limit width by real observations, never by the length of an empty period.
    plot.style.minWidth = `${(lines.axis.length - 1) * (compact ? 12 : 16)}px`;
    const x = index => intervals ? index / intervals * 100 : 50;
    const y = n => (high - n) / span * 100;
    for (const value of measureTicks(tile, metric, low, high)) {
      const top = `${y(value)}%`;
      chart.append(svg('line', { x1: 0, x2: '100%', y1: top, y2: top, class: 'chart-gridline' }));
      const text = svg('text', { x: -6, y: top, dy: 4, 'text-anchor': 'end' });
      text.textContent = format(value).length > 6 ? value.toExponential(1) : format(value);
      chart.append(text);
    }
    for (let i = 1; i < lines.axis.length; i++) {
      const previous = lines.axis[i - 1], current = lines.axis[i];
      const missing = current.index - previous.index - 1;
      if (!missing) continue;
      const gap = svg('rect', { class: 'calendar-gap', x: `${x(previous.index + 0.5)}%`, width: `${x(missing)}%`, height: '100%' });
      const title = svg('title');
      title.textContent = `No data between ${previous.value} and ${current.value}`;
      gap.append(title); chart.append(gap);
    }
    if (chart.querySelector('.calendar-gap')) legend.append(element('span', { className: 'gap-key', text: 'No data' }));
    // Only paths need a scaled coordinate space. Labels and interactive points
    // use percentages in the outer SVG, retaining their size at any aspect ratio.
    const paths = svg('svg', { viewBox: '0 0 100 100', preserveAspectRatio: 'none', overflow: 'visible' });
    chart.append(paths);
    // Draw comparisons behind current points so a coincident mark cannot swallow a click.
    const comparisons = svg('g', { class: 'comparison-points' });
    if (comparing) chart.append(comparisons);
    lines.series.forEach(({ column, drill: measureIndex, points, label: name }, seriesIndex) => {
      const path = linePath(points, column, x, y);
      const comparison = comparing && measureIndex === null;
      const color = barColor(seriesIndex);
      const line = svg('path', { d: path, fill: 'none', stroke: color, 'stroke-width': 2.5, 'vector-effect': 'non-scaling-stroke' });
      if (comparison) line.setAttribute('stroke-dasharray', '6 5');
      paths.append(line);
      points.forEach(({ row, index }) => {
        if (!numeric(row[column])) return;
        const point = svg('circle', { cx: `${x(index)}%`, cy: `${y(Number(row[column]))}%`, r: compact ? 4 : 6, fill: color });
        if (comparison) point.setAttribute('stroke', color);
        const title = svg('title'); title.textContent = `${dimensionLabel(tile, row)} · ${name}: ${format(row[column])}`; point.append(title);
        chartMark(point, title.textContent, drill(row, measureIndex));
        (comparison ? comparisons : chart).append(point);
      });
    });
    const hint = element('span', { className: 'chart-overflow', text: 'Scroll chart sideways ↔', hidden: true });
    const resize = new ResizeObserver(([{ target }], observer) => {
      if (!target.isConnected) { observer.disconnect(); return; }
      hint.hidden = target.scrollWidth <= target.clientWidth;
      axis.replaceChildren(...lineTicks(lines.axis, axis.clientWidth).map(({ value, index }) => {
        const tick = element('span', { text: label(value), title: label(value) });
        tick.style.left = `${x(index)}%`;
        return tick;
      }));
    });
    host.append(legend, hint, viewport);
    resize.observe(viewport);
    return;
  }
  if (tile.kind === 'donut') {
    const { column, drill: measureIndex } = series[0];
    const values = result.rows.map(row => Number(row[column] ?? 0)), total = values.reduce((a, b) => a + b, 0);
    if (values.some(v => v < 0) || total <= 0) { host.append(element('p', { className: 'empty-state', text: 'A donut chart requires nonnegative values and a positive total. Use a bar chart for signed values.' })); return; }
    const chart = svg('svg', { viewBox: '0 0 300 300', class: 'donut-chart', role: 'img', 'aria-label': tile.title });
    const radius = 105, circumference = 2 * Math.PI * radius;
    let offset = 0;
    // Each segment has a matching keyboard-accessible entry in the legend.
    const entries = element('div', { className: 'donut-legend' });
    result.rows.forEach((row, index) => {
      const fraction = values[index] / total;
      if (fraction > 0) {
        const mark = svg('circle', { cx: 150, cy: 150, r: radius, fill: 'none', stroke: barColor(index), 'stroke-width': 42, 'stroke-dasharray': `${fraction * circumference} ${circumference}`, 'stroke-dashoffset': -offset * circumference, transform: 'rotate(-90 150 150)' });
        const title = svg('title'); title.textContent = `${dimensionLabel(tile, row)}: ${format(row[column])}`; mark.append(title); actionable(mark, title.textContent, drill(row, measureIndex)); chart.append(mark);
      }
      offset += fraction;
      const percent = fraction > 0 && fraction < .001 ? '<0.1%' : `${(fraction * 100).toFixed(1)}%`;
      const entry = element('div', { className: 'donut-entry', text: `${dimensionLabel(tile, row)} · ${format(row[column])} · ${percent}` });
      entry.style.setProperty('--series-color', barColor(index)); chartMark(entry, entry.textContent, drill(row, measureIndex)); entries.append(entry);
    });
    const text = svg('text', { x: 150, y: 156, 'text-anchor': 'middle', class: 'donut-total' }); text.dataset.total = format(total); chart.append(text);
    host.append(element('div', { className: 'donut-layout' }, [chart, entries]));
  }
}
