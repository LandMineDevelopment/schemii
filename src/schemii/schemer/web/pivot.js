import { element } from '#common/dom.js';

const options = ['rowTotals', 'columnTotals', 'grandTotal'];
// Keep the schema check beside the ordered unpacking. These are wire
// names, never display labels or source column identifiers.
const outputs = ['row', 'column', 'value', 'rowTotal', 'columnTotal', 'grandTotal', 'rowCount', 'columnCount',
  'cellPresent', 'rowIsNull', 'columnIsNull', 'valueIsNull', 'rowTotalIsNull', 'columnTotalIsNull',
  'grandTotalIsNull', 'oversized', 'occupiedCount'];

export const pivotTotalsHint = 'Each total is recalculated from all filtered records in its group';
export const distinctDrillHint = 'Drill-through may repeat values counted once by COUNT DISTINCT';

export function pivotAdditivity(aggregate) {
  if (aggregate === 'sum' || aggregate === 'count') return 'additive';
  if (aggregate === 'avg' || aggregate === 'count_distinct') return 'non_additive';
}

export function pivotSettings(value = {}) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const settings = { rowTotals: true, columnTotals: true, grandTotal: true, ...value };
  return Object.keys(settings).length === 3 && options.every(key => typeof settings[key] === 'boolean') ? settings : null;
}

function validProjection(tile, { plan, columns }) {
  const pivot = plan?.pivot;
  if (!pivot || plan.drill || plan.drillComponents || plan.timeAnalysis || tile.timeAnalysis || tile.comparison
    || tile.measures?.length || tile.dimensions.length !== 2 || columns.length !== outputs.length
    || plan.outputLabels?.length !== outputs.length || !outputs.every((name, i) => plan.outputLabels[i] === name)) return false;
  const [row, column] = tile.dimensions;
  if (!row.table || !row.column || !column.table || !column.column
    || row.table === column.table && row.column === column.column) return false;
  // A shared report has no measure pin. Use only the authorized display
  // labels and ordered output, never the author's private definition.
  const measure = plan.measure;
  if (measure) {
    const additivity = pivotAdditivity(measure.aggregate);
    if (!tile.measure || measure.id !== tile.measure.id || measure.modelRevision !== tile.measure.modelRevision
      || measure.outputIndex !== 2 || measure.calculation || !additivity
      || (measure.additivity !== undefined && measure.additivity !== additivity)) return false;
  }
  const settings = pivotSettings(tile.pivot);
  return settings && options.every(key => typeof pivot[key] === 'boolean' && settings[key] === pivot[key])
    && pivot.maxRows === 100 && pivot.maxColumns === 32 && pivot.maxCells === 1000
    && [pivot.rowLabel, pivot.columnLabel, pivot.measureLabel].every(label => typeof label === 'string' && label.trim());
}

function validValue(value, index) {
  if (value === null || Number.isFinite(value)) return true;
  if (index < 2) return typeof value === 'string' || typeof value === 'boolean';
  // Preserve exact decimals and integers supplied as strings.
  return typeof value === 'string' && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(value);
}

// The source emits one row per occupied pair. Totals repeat at their own
// grains. A clipped preview must never turn an unreceived pair into a gap.
export function pivotMatrix(tile, result) {
  if (!validProjection(tile, result)) return null;
  const { pivot } = result.plan;
  const rows = new Map(), columns = new Map();
  const first = result.rows[0];
  if (!result.rows.length) return { pivot, rows, columns };
  if (!Array.isArray(first)) return null;
  const rowCount = first[6], columnCount = first[7], occupiedCount = first[16];
  if (![rowCount, columnCount, occupiedCount].every(n => Number.isSafeInteger(n) && n > 0)
    || rowCount > pivot.maxRows || columnCount > pivot.maxColumns || rowCount * columnCount > pivot.maxCells
    || occupiedCount > rowCount * columnCount || occupiedCount < Math.max(rowCount, columnCount)
    || result.rows.length > occupiedCount) return null;
  for (const record of result.rows) {
    if (!Array.isArray(record) || record.length !== outputs.length) return null;
    const [row, column, value, rowTotal, columnTotal, grandTotal] = record;
    if (record[6] !== rowCount || record[7] !== columnCount || record[16] !== occupiedCount
      || record[8] !== 1 || record[15] !== 0 || grandTotal !== first[5]) return null;
    for (let i = 0; i < 6; i++) {
      const enabled = i < 3 || pivot[options[i - 3]];
      if (!validValue(record[i], i) || (!enabled && record[i] !== null)
        || record[i + 9] !== Number(enabled && record[i] === null)) return null;
    }
    if (!rows.has(row)) rows.set(row, { total: rowTotal, cells: new Map() });
    if (!columns.has(column)) columns.set(column, columnTotal);
    const group = rows.get(row);
    if (group.cells.has(column) || group.total !== rowTotal || columns.get(column) !== columnTotal
      || rows.size > rowCount || columns.size > columnCount) return null;
    group.cells.set(column, value);
  }
  if (result.rows.length === occupiedCount && (rows.size !== rowCount || columns.size !== columnCount)) return null;
  const partial = !result.complete || !!result.limitReached || !!result.error || result.rows.length < occupiedCount;
  return { pivot, rows, columns, rowCount, columnCount, occupiedCount, grandTotal: first[5], partial };
}

export function pivotSelection(tile, pivotScope, row, column) {
  const dimensions = [];
  const add = ({ table, column }, value) => dimensions.push({ table, column, value });
  if (pivotScope === 'cell' || pivotScope === 'row') add(tile.dimensions[0], row);
  if (pivotScope === 'cell' || pivotScope === 'column') add(tile.dimensions[1], column);
  return { dimensions, measureIndex: 0, pivotScope };
}

const scopeLabels = { cell: 'Cell', row: 'Row total', column: 'Column total', grand: 'Grand total' };
export function pivotScopeChips(selection, pivot) {
  const values = selection.dimensions.map(({ value }, index) => {
    const label = index || selection.pivotScope === 'column' ? pivot.columnLabel : pivot.rowLabel;
    return element('span', { text: value === null ? label + ' is NULL' : label + ' = ' + JSON.stringify(value) });
  });
  return [scopeLabels[selection.pivotScope] + ' · ' + pivot.measureLabel, ...values];
}

function dimensionName(value) {
  if (typeof value !== 'string') return value === null ? 'NULL' : String(value);
  return !value.trim() || value === 'NULL' || Object.values(scopeLabels).includes(value) ? JSON.stringify(value) : value;
}

function navigate(viewport, previous) {
  const grid = [...viewport.querySelectorAll('tr')].map(row => [...row.querySelectorAll('[data-position]')]).filter(row => row.length);
  const origin = grid.flat().find(item => item.dataset.position === previous?.position) || grid[0][0];
  let current = origin;
  current.tabIndex = 0;
  viewport.onfocusin = ({ target }) => {
    if (!target.dataset.position) return;
    current.tabIndex = -1;
    current = target;
    current.tabIndex = 0;
  };
  viewport.onkeydown = event => {
    if (event.altKey || event.metaKey) return;
    let y = grid.findIndex(row => row.includes(current));
    let x = grid[y].indexOf(current);
    switch (event.key) {
      case 'ArrowDown': y++; break;
      case 'ArrowUp': y--; break;
      case 'ArrowRight': x++; break;
      case 'ArrowLeft': x--; break;
      case 'Home': x = 0; if (event.ctrlKey) y = 0; break;
      case 'End': x = Infinity; if (event.ctrlKey) y = grid.length - 1; break;
      default: return;
    }
    event.preventDefault();
    const row = grid[Math.max(0, Math.min(y, grid.length - 1))];
    const next = row[Math.max(0, Math.min(x, row.length - 1))];
    next.focus({ preventScroll: true });
    next.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  };
  if (previous?.focused) current.focus({ preventScroll: true });
}

let matrixId = 0;
export function renderPivot(host, tile, result, matrix, compact, onDrill) {
  const { pivot, rows, columns, grandTotal, partial, occupiedCount } = matrix;
  const previous = host.querySelector('.pivot-viewport');
  const active = previous?.querySelector('[tabindex="0"]');
  const cursor = { position: active?.dataset.position, focused: active === document.activeElement,
    left: previous?.scrollLeft, top: previous?.scrollTop };
  const selected = previous?.querySelector('[aria-pressed=true]')?.dataset.position;
  const prefix = 'matrix-' + (++matrixId) + '-';
  const viewport = element('div', { className: 'pivot-viewport' });
  const table = element('table', { className: 'pivot-table', attrs: { 'aria-label': pivot.measureLabel + ' by ' + pivot.rowLabel + ' and ' + pivot.columnLabel } });
  const header = (text, id, scope, attrs = {}) => element('th', { attrs: { id: prefix + id, scope, ...attrs }, title: text },
    [element('span', { text })]);
  const top = element('tr', {}, [
    header(pivot.rowLabel, 'axis', 'col', { rowspan: 2 }),
    header(pivot.columnLabel, 'group', 'colgroup', { colspan: columns.size }),
  ]);
  if (pivot.rowTotals) top.append(header(scopeLabels.row, 'right', 'col', { rowspan: 2 }));
  const labels = element('tr', {}, [...columns.keys()].map((key, i) => header(dimensionName(key), 'c' + i, 'col')));
  const body = element('tbody'), foot = element('tfoot');
  table.append(element('colgroup'), element('colgroup', { attrs: { span: columns.size } }));
  if (pivot.rowTotals) table.append(element('colgroup'));
  table.append(element('thead', {}, [top, labels]), body, foot);
  viewport.append(table);

  function cell(value, scope, row, column, rowId, colId) {
    const missing = value === undefined;
    const text = missing ? partial ? '…' : '—' : value === null ? 'NULL' : String(value);
    const refs = scope === 'grand' ? [rowId] : [
      ...(scope === 'column' ? [] : ['axis']), rowId, ...(scope === 'row' ? ['right'] : ['group', colId]),
    ];
    const headers = refs.map(id => prefix + id).join(' ');
    const td = element('td', { dataset: { scope }, attrs: { headers } });
    const position = rowId + '-' + colId;
    const label = missing ? partial ? 'Not loaded' : 'No records' : text;
    const valueLabel = element('span', { text, attrs: { id: prefix + position } });
    const corner = scope === 'grand' && rowId === 'bottom';
    if (corner) valueLabel.prepend(element('small', { text: 'Grand total ' }));
    if (missing || value === null) td.classList.add('pivot-empty');
    if (missing) td.setAttribute('aria-label', label);
    td.title = label;
    let target = td;
    if (!missing && onDrill) {
      target = element('button', { type: 'button', className: 'drill-mark', title: 'Show contributing records',
        attrs: { 'aria-labelledby': corner ? valueLabel.id : headers + ' ' + valueLabel.id, 'aria-pressed': position === selected } });
      target.onclick = () => {
        table.querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed', 'false');
        target.setAttribute('aria-pressed', 'true');
        onDrill(pivotSelection(tile, scope, row, column));
      };
      td.append(target);
    }
    target.append(valueLabel);
    if (!compact) {
      target.dataset.position = position;
      target.tabIndex = -1;
    }
    return td;
  }

  let index = 0;
  for (const [row, group] of rows) {
    const id = 'r' + index++;
    const tr = element('tr', {}, [header(dimensionName(row), id, 'row')]);
    let i = 0;
    for (const column of columns.keys()) tr.append(cell(group.cells.get(column), 'cell', row, column, id, 'c' + i++));
    if (pivot.rowTotals) tr.append(cell(group.total, 'row', row, undefined, id, 'right'));
    body.append(tr);
  }
  if (pivot.columnTotals) {
    const tr = element('tr', {}, [header(scopeLabels.column, 'bottom', 'row')]);
    let i = 0;
    for (const [column, total] of columns) tr.append(cell(total, 'column', undefined, column, 'bottom', 'c' + i++));
    if (pivot.rowTotals) tr.append(pivot.grandTotal ? cell(grandTotal, 'grand', undefined, undefined, 'bottom', 'right') : element('td'));
    foot.append(tr);
  }
  if (pivot.grandTotal && !(pivot.rowTotals && pivot.columnTotals)) {
    foot.append(element('tr', {}, [
      header(scopeLabels.grand, 'grand', 'row', { colspan: columns.size + Number(pivot.rowTotals) }),
      cell(grandTotal, 'grand', undefined, undefined, 'grand', 'value'),
    ]));
  }

  const summary = element('div', { className: 'pivot-summary' }, [
    element('strong', { text: pivot.measureLabel }),
    element('span', { text: partial ? 'Partial preview · ' + result.rows.length + ' of ' + occupiedCount + ' occupied cells'
      : rows.size + (rows.size === 1 ? ' row' : ' rows') + ' × ' + columns.size + (columns.size === 1 ? ' column' : ' columns'),
      className: partial ? 'pivot-partial' : '' }),
  ]);
  const hints = [];
  if (partial) hints.push('… Not loaded');
  else if (rows.size * columns.size > occupiedCount) hints.push('— No records');
  if (pivot.rowTotals || pivot.columnTotals || pivot.grandTotal) hints.push(pivotTotalsHint);
  if (onDrill && result.plan.measure?.aggregate === 'count_distinct') hints.push(distinctDrillHint);
  if (!compact) hints.push('Use arrow keys to move' + (onDrill ? ' and Enter to see records' : ''));
  if (result.error) summary.append(element('span', { className: 'pivot-partial', text: result.error }));
  if (hints.length) summary.append(element('span', { text: hints.join(' · ') }));
  const more = element('span', { className: 'pivot-more', text: 'Scroll sideways for more columns ↔', hidden: true });
  summary.append(more);
  host.replaceChildren(summary, viewport);
  const resize = new ResizeObserver(() => {
    if (!viewport.isConnected) { resize.disconnect(); return; }
    more.hidden = viewport.scrollWidth <= viewport.clientWidth;
    viewport.style.setProperty('--pivot-axis-width', top.cells[0].offsetWidth + 'px');
    viewport.style.scrollPaddingTop = table.tHead.offsetHeight + 'px';
    if (viewport.contains(document.activeElement)) {
      document.activeElement.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
  });
  resize.observe(viewport);
  resize.observe(table);
  if (previous) {
    viewport.scrollLeft = cursor.left;
    viewport.scrollTop = cursor.top;
  }
  if (!compact) navigate(viewport, cursor);
}
