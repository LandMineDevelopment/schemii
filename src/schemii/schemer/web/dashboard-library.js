import { element } from '#common/dom.js';
import { createIconElement } from '#common/ui.js';

function revealEntry(host, reveal) {
  const link = reveal.getBoundingClientRect(), list = host.getBoundingClientRect();
  const inset = parseFloat(getComputedStyle(host).paddingLeft);
  const offset = (start, end) => Math.min(0, link[start] - list[start] - inset)
    || Math.max(0, link[end] - list[end] + inset);
  host.scrollBy(offset('left', 'right'), offset('top', 'bottom'));
}

export function createDashboardLibrary(host, navigate, signal) {
  // Resizing the rail can move the current entry out of view when the list
  // becomes a horizontal strip. Don't reset manual browsing on a data refresh.
  let width;
  const observer = new ResizeObserver(([entry]) => {
    if (entry.contentRect.width === width) return;
    width = entry.contentRect.width;
    const current = host.querySelector('[aria-current=page]');
    if (current) revealEntry(host, current);
  });
  observer.observe(host);
  signal.addEventListener('abort', () => observer.disconnect(), { once: true });

  return function render(library, selected, author, blocked) {
    const previous = [...host.children];
    const buttons = new Map(previous.map(button => [button.dataset.id, button]));
    let reveal;
    const ids = new Set(library.map(item => item.id));
    for (const [id, button] of buttons) if (!ids.has(id)) button.remove();
    library.forEach(({ id, name, tileCount }, index) => {
      let button = buttons.get(id);
      if (!button) {
        button = element('button', { type: 'button', className: 'dashboard-link', dataset: { id } },
          [createIconElement('schemer'), element('span', {}, [element('strong'), element('small')])]);
        button.onclick = () => navigate(id);
      }
      const title = button.querySelector('strong'), count = button.querySelector('small');
      const text = `${tileCount} tile${tileCount === 1 ? '' : 's'}`;
      const renamed = title.textContent !== name;
      if (renamed) title.textContent = name;
      if (count.textContent !== text) count.textContent = text;
      if (id === selected) {
        if (renamed || previous[index] !== button || !button.hasAttribute('aria-current')) reveal = button;
        button.setAttribute('aria-current', 'page');
      } else button.removeAttribute('aria-current');
      button.disabled = blocked;
      if (host.children[index] !== button) host.insertBefore(button, host.children[index] || null);
    });
    if (!library.length) host.append(element('p', { className: 'hint', text: author ? 'Your saved dashboards appear here.' : 'No reports are currently available.' }));
    // Move only the library. Refreshes must preserve manual browsing and page position.
    if (reveal) revealEntry(host, reveal);
  };
}
