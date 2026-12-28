import { element as el, normalizedSearch } from './dom.js';
import { button, field, icon } from './accounts-controls.js';

export const count = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'}`;
export const paragraph = text => el('p', { text });

export function section(title, description, nodes = []) {
  return el('section', { className: 'admin-card', attrs: { 'aria-label': title } }, [
    el('h2', { text: title }), description && paragraph(description), ...nodes,
  ]);
}

export function record(title, description, detail, action) {
  const copy = el('div', {}, [el('strong', { text: title }), el('small', { text: description })]);
  if (detail) copy.append(el('small', { text: detail }));
  return el('div', { className: 'account-row' }, [copy, action]);
}

export function searchList(name, rows, empty, { filters = [], searchText } = {}) {
  if (!rows.length) return el('div', { className: 'admin-empty' }, [icon('index'), paragraph(empty)]);
  const search = field('', { type: 'search', required: false, glyph: 'search' });
  search.input.placeholder = `Search ${name}`;
  search.input.setAttribute('aria-label', search.input.placeholder);
  // A filter inside a permission editor must never submit its enclosing form.
  search.input.onkeydown = event => {
    if (event.key === 'Enter' && !event.isComposing) event.preventDefault();
  };
  const controls = el('div', { className: 'admin-search' }, [search.node]);
  const filter = el('select', { className: 'admin-filter', attrs: { 'aria-label': `Filter ${name}` } });
  if (filters.length) {
    filter.append(el('option', { text: `All ${name}`, attrs: { value: '' } }));
    for (const value of filters) filter.append(el('option', { text: value }));
    controls.append(filter);
  }
  const count = el('span', { attrs: { role: 'status' } });
  controls.append(count);
  const list = el('div', { className: 'admin-record-list' }, rows);
  const noResults = el('div', { className: 'admin-empty' }, [
    icon('search'), paragraph(`No ${name} match your search.`), button('Clear filters', () => {
      search.input.value = filter.value = '';
      update();
      search.input.focus();
    }),
  ]);
  const terms = searchText ? null : rows.map(row => normalizedSearch(row.textContent));
  function update() {
    const query = normalizedSearch(search.input.value);
    let visible = 0;
    rows.forEach((row, i) => {
      const matches = !query || (terms ? terms[i] : normalizedSearch(searchText(i))).includes(query);
      const hidden = !matches || (!!filter.value && !row.dataset.filter.split(' ').includes(filter.value));
      if (row.hidden !== hidden) row.hidden = hidden;
      if (!hidden) visible++;
    });
    count.textContent = `${visible} of ${rows.length} shown`;
    list.hidden = !visible;
    noResults.hidden = visible > 0;
  }
  search.input.oninput = filter.onchange = update;
  if (searchText) list.onchange = event => {
    update();
    if (event.target.closest('[hidden]')) search.input.focus();
  };
  update();
  return el('div', { className: 'admin-results' }, [controls, list, noResults]);
}

export function lookupWarning(reload) {
  return el('div', { className: 'admin-lookup admin-warning', attrs: { role: 'status' } }, [
    'Couldn’t load database profiles. Names and availability are unknown.',
    button('Retry lookup', reload, false, 'refresh'),
  ]);
}

export function directoryRow({ name, subtitle, glyph, status, detail, action, warning, filters = [] }) {
  const marker = glyph ? icon(glyph) : el('span', {
    className: 'admin-avatar', attrs: { 'aria-hidden': 'true' },
    text: name.trim().split(/\s+/).slice(0, 2).map(word => Array.from(word)[0]).join('').toUpperCase(),
  });
  const identity = el('div', { className: 'admin-identity' }, [
    marker, el('div', {}, [el('strong', { text: name }), el('small', { text: subtitle })]),
  ]);
  return el('div', { className: 'admin-directory-row', dataset: { filter: filters.join(' ') } }, [
    identity, el('span', { className: warning ? 'admin-warning' : 'admin-state', text: status }),
    el('div', { className: 'admin-detail' }, [detail]), action,
  ]);
}

export function editButton(label, action) {
  const edit = button('Edit', action, false, 'edit');
  edit.setAttribute('aria-label', `Edit ${label}`);
  return edit;
}

export function editorTabs(form, content, definitions, selected, onActivate) {
  const bar = el('div', { className: 'admin-detail-tabs ui-segmented', attrs: { role: 'tablist', 'aria-label': 'Editor sections' } });
  const panels = definitions.map(([id, title, nodes]) => {
    const panel = el('div', { attrs: { role: 'tabpanel', id: `admin-panel-${id}`, 'aria-labelledby': `admin-tab-${id}` } }, nodes);
    const tab = button(title, () => activate(id));
    tab.id = `admin-tab-${id}`;
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-controls', panel.id);
    bar.append(tab);
    return { id, tab, panel };
  });
  function activate(id) {
    for (const item of panels) {
      const active = item.id === id;
      item.tab.setAttribute('aria-selected', String(active));
      item.tab.tabIndex = active ? 0 : -1;
      item.panel.hidden = !active;
    }
    onActivate?.(id);
  }
  bar.onkeydown = event => {
    const index = panels.findIndex(item => item.tab === document.activeElement);
    if (index < 0 || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? panels.length - 1
      : (index + (event.key === 'ArrowRight' ? 1 : -1) + panels.length) % panels.length;
    activate(panels[next].id);
    panels[next].tab.focus();
  };
  form.addEventListener('invalid', event => {
    const item = panels.find(item => item.panel.contains(event.target));
    if (item?.panel.hidden) {
      event.preventDefault();
      activate(item.id);
      requestAnimationFrame(() => event.target.reportValidity());
    }
  }, true);
  content.replaceChildren(bar, ...panels.map(item => item.panel));
  activate(selected);
  return activate;
}
