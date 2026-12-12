import { rowOrder } from './row-order.js';
import { createDataGrid } from '#common/data-grid.js';
import { element } from '#common/dom.js';

export function scrollPosition(host) { const viewport = host.querySelector('.data-grid-viewport') || host; return { top: viewport.scrollTop, left: viewport.scrollLeft }; }
export function restoreScroll(host, position) { const viewport = host.querySelector('.data-grid-viewport') || host; viewport.scrollTop = position.top; viewport.scrollLeft = position.left; viewport.dispatchEvent(new Event('scroll')); }

/** Only a small window of cached rows enters the DOM, regardless of result size. */
export function createResultGrid(result, decorate = () => {}) {
  const viewport = createDataGrid({ columns: result.columns, rows: [] });
  viewport.classList.add('virtual-result-grid'); viewport.tabIndex = -1;
  viewport.setAttribute('aria-label', 'Cached report rows');
  const body = viewport.querySelector('tbody'), height = 34, windowSize = 100;
  let previous = -1, order, activeRow = 0, activeColumn = 0;
  // Sort complete results by index so export, cell inspection and drill keep
  // the original row identity. A truncated preview cannot establish global order.
  if (result.complete && !result.limitReached && !result.error && result.rows.length > 1) {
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
        previous = -1; viewport.scrollTop = 0; draw();
      };
    });
  }
  const spacer = size => { const tr = element('tr', { className: 'result-spacer', attrs: { 'aria-hidden': 'true' } }); const td = element('td', { attrs: { colspan: result.columns.length + 1 } }); td.style.height = `${size}px`; tr.append(td); return tr; };
  function draw() {
    const first = Math.max(0, Math.min(Math.max(0, result.rows.length - windowSize), Math.floor(viewport.scrollTop / height) - 20));
    if (first === previous) return; previous = first;
    const hadFocus = body.contains(document.activeElement);
    const end = Math.min(result.rows.length, first + windowSize);
    if (activeRow < first || activeRow >= end) activeRow = Math.min(end - 1, Math.floor(viewport.scrollTop / height));
    const chunk = createDataGrid({ columns: result.columns, rows: order ? order.slice(first, end).map(index => result.rows[index]) : result.rows.slice(first, end), rowOffset: first });
    const rows = [...chunk.querySelectorAll('tbody tr')];
    rows.forEach((row, index) => {
      const original = order?.[first + index] ?? first + index;
      row.dataset.resultIndex = String(original);
      row.dataset.displayIndex = String(first + index);
      decorate(row, original);
      for (const cell of row.querySelectorAll('td')) {
        cell.tabIndex = first + index === activeRow && cell.cellIndex - 1 === activeColumn ? 0 : -1;
      }
    });
    body.replaceChildren(...(first ? [spacer(first * height)] : []), ...rows, ...(end < result.rows.length ? [spacer((result.rows.length - end) * height)] : []));
    if (hadFocus) body.querySelector('td[tabindex="0"]')?.focus({ preventScroll: true });
  }
  body.addEventListener('focusin', ({ target }) => {
    if (!target.matches('td')) return;
    const previousCell = body.querySelector('td[tabindex="0"]');
    if (previousCell) previousCell.tabIndex = -1;
    target.tabIndex = 0;
    activeRow = Number(target.parentElement.dataset.displayIndex);
    activeColumn = target.cellIndex - 1;
  });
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
    if (activeRow < previous || activeRow >= previous + windowSize) {
      viewport.scrollTop = activeRow * height;
      draw();
    }
    const cell = body.querySelector(`tr[data-display-index="${activeRow}"]`).cells[activeColumn + 1];
    cell.focus({ preventScroll: true });
    viewport.style.scrollPaddingTop = viewport.querySelector('thead').offsetHeight + 'px';
    cell.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
  viewport.addEventListener('scroll', draw, { passive: true }); draw(); return viewport;
}
export function appendStreamStatus(host, result) {
  if (!result.rows.length && result.error) return;
  const text = result.error || (result.limitReached ? 'Preview limit reached' : result.loading ? 'Loading more rows…' : 'End of result');
  const status = element('div', { className: `stream-progress${result.loading ? ' is-loading' : ''}${result.error ? ' is-error' : ''}`, attrs: { role: 'status' }, text });
  const viewport = host.querySelector('.data-grid-viewport'); (viewport || host).append(status);
}

export function resultCount(tile, data) {
  const count = data.rows.length;
  const unit = tile.kind === 'detail' ? 'row' : 'group';
  return `${count} ${unit}${count === 1 ? '' : 's'}${count ? ' cached' : ''}`;
}
