import { rowOrder } from './row-order.js';
import { appendDataGridRows, createDataGrid } from '#common/data-grid.js';
import { element } from '#common/dom.js';

/** Only a small window of cached rows enters the DOM, regardless of result size. */
export function createResultGrid(result, decorate = () => {}) {
  const viewport = createDataGrid({ columns: result.columns, rows: [] });
  viewport.classList.add('virtual-result-grid'); viewport.tabIndex = -1;
  viewport.setAttribute('aria-label', 'Cached report rows');
  const body = viewport.querySelector('tbody'), height = 34, windowSize = 100;
  const table = body.parentElement;
  const batch = element('table', {}, [element('tbody')]);
  const spacer = () => element('tr', { className: 'result-spacer', attrs: { 'aria-hidden': 'true' } },
    [element('td', { attrs: { colspan: result.columns.length + 1 } })]);
  const above = spacer(), below = spacer();
  let first = 0, end = 0, count = 0, visible = 0, order, sortable = false;
  let activeRow = 0, activeColumn = 0, activeCell;
  // Sort complete results by index so export, cell inspection and drill keep
  // the original row identity. A truncated preview cannot establish global order.
  function enableSort() {
    sortable = true;
    const headers = [...viewport.querySelectorAll('thead th')].slice(1);
    headers.forEach((header, column) => {
      const sort = element('button', { type: 'button', className: 'sort-column', attrs: { 'aria-label': 'Sort by ' + result.columns[column].name } });
      sort.append(...header.childNodes); header.append(sort);
      sort.onclick = event => {
        event.stopPropagation();
        const ascending = header.getAttribute('aria-sort') !== 'ascending';
        headers.forEach(cell => cell.removeAttribute('aria-sort'));
        header.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
        order = rowOrder(result.rows, column, result.columns[column].dataType, ascending);
        activeRow = 0;
        viewport.scrollTop = 0;
        draw({ reset: true });
        // A different virtual window can change the widths of earlier columns.
        // Reveal the sort control without moving the report or the page.
        const button = sort.getBoundingClientRect();
        const left = viewport.getBoundingClientRect().left, right = left + viewport.clientWidth;
        if (button.right > right) viewport.scrollLeft += Math.ceil(button.right - right);
        else if (button.left < left && button.width <= viewport.clientWidth) viewport.scrollLeft -= Math.ceil(left - button.left);
      };
    });
  }
  function insert(start, stop, before) {
    if (start >= stop) return;
    const rows = order ? order.slice(start, stop).map(index => result.rows[index]) : result.rows.slice(start, stop);
    appendDataGridRows(batch, rows, { rowOffset: start });
    const fragment = document.createDocumentFragment();
    for (let index = start; index < stop; index++) {
      const row = batch.tBodies[0].firstElementChild;
      const original = order?.[index] ?? index;
      row.dataset.resultIndex = String(original);
      row.dataset.displayIndex = String(index);
      row.setAttribute('aria-rowindex', index + 2);
      decorate(row, original);
      for (let i = 1; i < row.cells.length; i++) row.cells[i].tabIndex = -1;
      fragment.append(row);
    }
    body.insertBefore(fragment, before);
  }
  function selectCell(cell) {
    if (activeCell === cell) return;
    if (activeCell) activeCell.tabIndex = -1;
    activeCell = cell;
    if (cell) cell.tabIndex = 0;
  }
  function cellAtCursor() { return body.rows[activeRow - first + (first ? 1 : 0)]?.cells[activeColumn + 1]; }
  function draw({ reset = false } = {}) {
    // A hidden drill parent reports scrollTop zero. Keep its window and
    // selected cell mounted across late scroll events and incoming batches.
    if (viewport.clientHeight) visible = Math.floor(viewport.scrollTop / height);
    if (reset) {
      body.replaceChildren();
      first = end = 0;
    }
    const start = Math.max(0, Math.min(result.rows.length - windowSize, visible - 20));
    const stop = Math.min(result.rows.length, start + windowSize);
    if (first === start && end === stop && count === result.rows.length) return;
    count = result.rows.length;
    // Keep the intersection connected, including its selection, focus and
    // original drill handlers. Large jumps cost at most one window.
    const hadFocus = body.contains(document.activeElement);
    if (!above.parentNode) body.prepend(above);
    if (!below.parentNode) body.append(below);
    for (let i = first; i < Math.min(start, end); i++) above.nextElementSibling.remove();
    for (let i = end; i > Math.max(stop, first); i--) below.previousElementSibling.remove();
    insert(start, Math.min(stop, first), above.nextElementSibling);
    insert(Math.max(start, end), stop, below);
    first = start; end = stop;
    if (first) above.cells[0].style.height = `${first * height}px`;
    else above.remove();
    if (end < count) below.cells[0].style.height = `${(count - end) * height}px`;
    else below.remove();
    if (activeRow < first || activeRow >= end) activeRow = Math.max(first, Math.min(end - 1, visible));
    selectCell(cellAtCursor());
    if (hadFocus && activeCell !== document.activeElement) activeCell?.focus({ preventScroll: true });
  }
  // Rows within one ResultCache are append-only. Finishing a stream enables
  // sorting without replacing the viewport or resetting horizontal scroll.
  viewport.updateResult = data => {
    result = data;
    table.setAttribute('aria-rowcount', result.rows.length + 1);
    const canSort = result.complete && !result.limitReached && !result.error && result.rows.length > 1;
    const reset = sortable && !canSort && Boolean(order);
    if (!sortable && canSort) enableSort();
    // A transport failure after a tile's completion frame invalidates the
    // complete-result guarantee, even if no more rows arrived.
    if (sortable && !canSort) {
      sortable = false;
      for (const button of table.querySelectorAll('.sort-column')) {
        button.parentElement.removeAttribute('aria-sort');
        button.replaceWith(...button.childNodes);
      }
      order = null;
    }
    draw({ reset });
  };
  body.addEventListener('focusin', ({ target }) => {
    if (!target.matches('td')) return;
    selectCell(target);
    activeRow = Number(target.parentElement.dataset.displayIndex);
    activeColumn = target.cellIndex - 1;
  });
  function revealCell(cell) {
    viewport.style.scrollPaddingTop = table.tHead.offsetHeight + 'px';
    cell.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
  body.addEventListener('keydown', event => {
    if (!event.target.matches('td') || event.altKey || event.metaKey) return;
    const lastRow = result.rows.length - 1, lastColumn = result.columns.length - 1;
    switch (event.key) {
      case 'ArrowDown': activeRow = Math.min(activeRow + 1, lastRow); break;
      case 'ArrowUp': activeRow = Math.max(activeRow - 1, 0); break;
      case 'ArrowRight': activeColumn = Math.min(activeColumn + 1, lastColumn); break;
      case 'ArrowLeft': activeColumn = Math.max(activeColumn - 1, 0); break;
      case 'Home': activeColumn = 0; if (event.ctrlKey) activeRow = 0; break;
      case 'End': activeColumn = lastColumn; if (event.ctrlKey) activeRow = lastRow; break;
      default: return;
    }
    event.preventDefault();
    if (activeRow < first || activeRow >= end) {
      viewport.scrollTop = activeRow * height;
      draw();
    }
    const cell = cellAtCursor();
    cell.focus({ preventScroll: true });
    revealCell(cell);
  });
  viewport.addEventListener('scroll', () => draw(), { passive: true });
  viewport.updateResult(result);
  const hint = element('div', { className: 'grid-overflow', text: 'Scroll sideways to see the full row ↔', hidden: true });
  const resize = new ResizeObserver(entries => {
    if (!viewport.isConnected) { resize.disconnect(); return; }
    hint.hidden = viewport.scrollWidth <= viewport.clientWidth;
    if (activeCell === document.activeElement && entries.some(entry => entry.target === viewport)) revealCell(activeCell);
  });
  // Sorting or scrolling the virtual window can resize the table independently.
  resize.observe(viewport);
  resize.observe(table);
  return element('div', { className: 'result-table' }, [hint, viewport]);
}
export function updateStreamStatus(host, result, compact = false) {
  const viewport = host.querySelector('.data-grid-viewport') || host;
  let status = viewport.lastElementChild;
  if (!status?.classList.contains('stream-progress')) status = null;
  if ((!result.rows.length && result.error) || (compact && !result.loading && !result.limitReached && !result.error)) {
    status?.remove();
    return;
  }
  const text = result.error || (result.limitReached ? 'Preview limit reached' : result.loading ? 'Loading more rows…' : 'End of result');
  if (!status) {
    status = element('div', { attrs: { role: 'status' } });
    viewport.append(status);
  }
  if (status.textContent !== text) status.textContent = text;
  status.className = `stream-progress${result.loading ? ' is-loading' : ''}${result.error ? ' is-error' : ''}`;
}

export function resultCount(tile, data) {
  const count = data.rows.length;
  const unit = tile.kind === 'detail' ? 'row' : 'group';
  return `${count} ${unit}${count === 1 ? '' : 's'}${count ? ' cached' : ''}`;
}
