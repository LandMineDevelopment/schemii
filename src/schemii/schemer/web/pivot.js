import { element } from '#common/dom.js';

export { pivotMatrix, pivotSettings } from './pivot-matrix.js';

export const pivotTotalsHint = 'Each total is recalculated from all filtered records in its group';
export const distinctDrillHint = 'Drill-through may repeat values counted once by COUNT DISTINCT';

const scopeLabels = {
  cell: 'Cell', row: 'Row total', column: 'Column total', grand: 'Grand total',
  rowSubtotal: 'Row subtotal', columnSubtotal: 'Column subtotal', groupSubtotal: 'Group subtotal',
  rowSubtotalTotal: 'Row group total', columnSubtotalTotal: 'Column group total',
};

// A scope includes either all levels, just the parent or none of each axis.
// Use the same ordered subset for the request and its human-readable chips.
function scoped(scope, rows, columns) {
  switch (scope) {
    case 'cell': return [...rows, ...columns];
    case 'row': return rows;
    case 'column': return columns;
    case 'grand': return [];
    case 'rowSubtotal': return [rows[0], ...columns];
    case 'columnSubtotal': return [...rows, columns[0]];
    case 'groupSubtotal': return [rows[0], columns[0]];
    case 'rowSubtotalTotal': return [rows[0]];
    case 'columnSubtotalTotal': return [columns[0]];
  }
}

export function pivotSelection(tile, pivotScope, row, column) {
  const split = tile.pivot?.rowLevels ?? 1;
  const bind = (fields, key) => {
    const values = Array.isArray(key) ? key : [key];
    return fields.map(({ table, column }, i) => ({ table, column, value: values[i] }));
  };
  const dimensions = scoped(pivotScope, bind(tile.dimensions.slice(0, split), row), bind(tile.dimensions.slice(split), column));
  return { dimensions, measureIndex: 0, pivotScope };
}

export function pivotScopeChips(selection, pivot) {
  const labels = scoped(selection.pivotScope, [pivot.rowLabel, pivot.rowChildLabel].filter(Boolean),
    [pivot.columnLabel, pivot.columnChildLabel].filter(Boolean));
  const values = selection.dimensions.map(({ value }, index) => {
    const label = labels[index];
    return element('span', { text: value === null ? label + ' is NULL' : label + ' = ' + JSON.stringify(value) });
  });
  return [scopeLabels[selection.pivotScope] + ' · ' + pivot.measureLabel, ...values];
}

function dimensionName(value) {
  if (typeof value !== 'string') return value === null ? 'NULL' : String(value);
  return !value.trim() || ['NULL', 'Subtotal'].includes(value) || Object.values(scopeLabels).includes(value) ? JSON.stringify(value) : value;
}

function navigate(viewport, previous) {
  const grid = [...viewport.querySelectorAll('tr')].map(row => [...row.querySelectorAll('[data-position]')]).filter(row => row.length);
  const origin = grid.flat().find(item => item.dataset.position === previous?.position) || grid[0][0];
  let current = origin;
  current.tabIndex = 0;
  viewport.addEventListener('focusin', ({ target }) => {
    if (!target.dataset.position) return;
    current.tabIndex = -1;
    current = target;
    current.tabIndex = 0;
  });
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
  const { pivot, rows, columns, rowGroups, columnGroups, grandTotal, partial, occupiedCount } = matrix;
  const previous = host.querySelector('.pivot-viewport');
  const active = previous?.querySelector('[tabindex="0"]');
  const cursor = { position: active?.dataset.position, focused: active === document.activeElement,
    left: previous?.scrollLeft, top: previous?.scrollTop };
  const selected = previous?.querySelector('[aria-pressed=true]')?.dataset.position;
  const prefix = 'matrix-' + (++matrixId) + '-';
  const viewport = element('div', { className: 'pivot-viewport' });
  const rowDepth = pivot.rowLevels ?? 1, columnDepth = pivot.columnLevels ?? 1;
  const rowName = [pivot.rowLabel, pivot.rowChildLabel].filter(Boolean).join(' › ');
  const columnName = [pivot.columnLabel, pivot.columnChildLabel].filter(Boolean).join(' › ');
  const table = element('table', { className: 'pivot-table', dataset: { rowDepth },
    attrs: { 'aria-label': pivot.measureLabel + ' by ' + rowName + ' and ' + columnName } });
  const ids = list => list.map(id => prefix + id).join(' ');
  const header = (text, id, scope, attrs = {}, className) => element('th', {
    attrs: { id: prefix + id, scope, ...attrs }, className, title: text,
  }, [element('span', { text })]);
  const rowspan = columnDepth + 1;
  const top = element('tr', {}, [header(pivot.rowLabel, 'axis', 'col', { rowspan }, 'pivot-axis')]);
  if (rowDepth === 2) top.append(header(pivot.rowChildLabel, 'detail', 'col', { rowspan }, 'pivot-axis pivot-inner'));
  const width = columns.size + (pivot.columnSubtotals ? columnGroups.size : 0);
  const heading = header(columnName, 'group', columnDepth === 1 ? 'colgroup' : null, { colspan: width }, 'pivot-heading');
  if (columnDepth === 2) {
    // Associate both levels with the table header, but announce each field
    // next to its value. A column subtotal has no child dimension.
    heading.firstChild.replaceChildren(
      element('span', { text: pivot.columnLabel, attrs: { id: prefix + 'parent-name' } }), ' › ',
      element('span', { text: pivot.columnChildLabel, attrs: { id: prefix + 'child-name' } }));
  }
  top.append(heading);
  if (pivot.rowTotals) top.append(header(scopeLabels.row, 'right', 'col', { rowspan }));
  const parents = element('tr'), labels = element('tr'), foot = element('tfoot');
  table.append(element('colgroup', { attrs: { span: rowDepth } }));
  const colgroup = span => table.append(element('colgroup', { attrs: { span } }));
  if (columnDepth === 1) colgroup(width);

  function members(group, subtotals) {
    const items = [...group.leaves.values()];
    if (subtotals) items.push(group);
    return items;
  }
  const visibleColumns = [];
  for (const group of columnGroups.values()) {
    const items = members(group, pivot.columnSubtotals);
    if (columnDepth === 2) {
      colgroup(items.length);
      parents.append(header(dimensionName(group.value), group.id, 'colgroup', { colspan: items.length }));
    }
    for (const item of items) {
      const subtotal = item === group;
      const id = subtotal ? group.id + 's' : item.id;
      labels.append(header(subtotal ? 'Subtotal' : dimensionName(item.value), id, 'col', {}, subtotal ? 'pivot-subtotal' : ''));
      const refs = columnDepth === 2 ? ['group', group.id, id] : ['group', id];
      const names = columnDepth === 2 ? ['parent-name', group.id, ...(subtotal ? [] : ['child-name']), id] : refs;
      visibleColumns.push({ item, id, refs, names, subtotal });
    }
  }
  if (pivot.rowTotals) colgroup(1);
  table.append(element('thead', {}, [top, columnDepth === 2 ? parents : null, labels]));
  viewport.append(table);

  function cell(value, scope, row, column) {
    const missing = value === undefined;
    const text = missing ? partial ? '…' : '—' : value === null ? 'NULL' : String(value);
    const refs = scope === 'grand' ? [row.id] : [...row.refs, ...column.refs];
    const headers = ids(refs);
    const td = element('td', { dataset: { scope }, attrs: { headers } });
    const position = row.id + '-' + column.id;
    const label = missing ? partial ? 'Not loaded' : 'No records' : text;
    const valueLabel = element('span', { text, attrs: { id: prefix + position } });
    const corner = scope === 'grand' && row.id === 'bottom';
    if (corner) valueLabel.prepend(element('small', { text: 'Grand total ' }));
    const names = column.names ? ids([...row.refs, ...column.names]) : headers;
    const labelledBy = corner ? valueLabel.id : names + ' ' + valueLabel.id;
    if (missing || value === null) td.classList.add('pivot-empty');
    if (missing) td.setAttribute('aria-label', label);
    td.title = label;
    let target = td;
    if (!missing && onDrill) {
      target = element('button', { type: 'button', className: 'drill-mark', title: 'Show contributing records',
        attrs: { 'aria-labelledby': labelledBy, 'aria-pressed': position === selected } });
      target.onclick = () => {
        table.querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed', 'false');
        target.setAttribute('aria-pressed', 'true');
        onDrill(pivotSelection(tile, scope, row.item?.key, column.item?.key));
      };
      td.append(target);
    } else if (!missing && !compact) td.setAttribute('aria-labelledby', labelledBy);
    target.append(valueLabel);
    if (!compact) {
      target.dataset.position = position;
      target.tabIndex = -1;
    }
    return td;
  }

  const right = { id: 'right', refs: ['right'] }, bottom = { id: 'bottom', refs: ['bottom'] };
  for (const group of rowGroups.values()) {
    const items = members(group, pivot.rowSubtotals);
    const body = element('tbody');
    for (const item of items) {
      const subtotal = item === group;
      const id = subtotal ? group.id + 's' : item.id;
      const tr = element('tr');
      if (rowDepth === 2 && item === items[0]) {
        tr.append(header(dimensionName(group.value), group.id, 'rowgroup', { rowspan: items.length }, 'pivot-axis'));
      }
      tr.append(header(subtotal ? 'Subtotal' : dimensionName(item.value), id, 'row', {},
        'pivot-axis' + (rowDepth === 2 ? ' pivot-inner' : '') + (subtotal ? ' pivot-subtotal' : '')));
      const refs = rowDepth === 1 ? ['axis', id] : subtotal ? ['axis', group.id, id] : ['axis', group.id, 'detail', id];
      const row = { item, id, refs };
      for (const column of visibleColumns) {
        const scope = subtotal ? column.subtotal ? 'groupSubtotal' : 'rowSubtotal' : column.subtotal ? 'columnSubtotal' : 'cell';
        tr.append(cell(item.cells.get(column.item.key), scope, row, column));
      }
      if (pivot.rowTotals) tr.append(cell(item.total, subtotal ? 'rowSubtotalTotal' : 'row', row, right));
      body.append(tr);
    }
    table.append(body);
  }
  if (pivot.columnTotals) {
    const tr = element('tr', {}, [header(scopeLabels.column, bottom.id, 'row', { colspan: rowDepth }, 'pivot-axis')]);
    for (const column of visibleColumns) {
      tr.append(cell(column.item.total, column.subtotal ? 'columnSubtotalTotal' : 'column', bottom, column));
    }
    if (pivot.rowTotals) tr.append(pivot.grandTotal ? cell(grandTotal, 'grand', bottom, right) : element('td'));
    foot.append(tr);
  }
  if (pivot.grandTotal && !(pivot.rowTotals && pivot.columnTotals)) {
    foot.append(element('tr', {}, [
      header(scopeLabels.grand, 'grand', 'row', { colspan: rowDepth + width + Number(pivot.rowTotals) - 1 }, 'pivot-axis'),
      cell(grandTotal, 'grand', { id: 'grand' }, { id: 'value' }),
    ]));
  }
  table.append(foot);

  const summary = element('div', { className: 'pivot-summary' }, [
    element('strong', { text: pivot.measureLabel }),
    element('span', { text: partial ? 'Partial preview · ' + result.rows.length + ' of ' + occupiedCount + ' occupied cells'
      : rows.size + (rows.size === 1 ? ' row' : ' rows') + ' × ' + columns.size + (columns.size === 1 ? ' column' : ' columns'),
      className: partial ? 'pivot-partial' : '' }),
  ]);
  const hints = [];
  if (partial) hints.push('… Not loaded');
  else if (rows.size * columns.size > occupiedCount) hints.push('— No records');
  if (pivot.rowTotals || pivot.columnTotals || pivot.grandTotal || pivot.rowSubtotals || pivot.columnSubtotals) hints.push(pivotTotalsHint);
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
    const firstWidth = top.cells[0].offsetWidth;
    viewport.style.setProperty('--pivot-first-width', firstWidth + 'px');
    viewport.style.setProperty('--pivot-axis-width', firstWidth + (rowDepth === 2 ? top.cells[1].offsetWidth : 0) + 'px');
    viewport.style.setProperty('--pivot-head-height', table.tHead.offsetHeight + 'px');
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
