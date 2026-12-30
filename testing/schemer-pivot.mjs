// From the repo root: node testing/schemer-pivot.mjs [private capture directory]
import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { expect as playwrightExpect } from '@playwright/test';
import { offlineReport, savedModelImpact } from './schemer-fixture.mjs';
import { levelsProjection, options } from './schemer-pivot-levels.mjs';

const expect = playwrightExpect.configure({ timeout: 1500 });
const api = '/api/v1/schemer/dashboards';
const field = column => ({ table: 'sales', column, aggregate: 'none' });
const dimensions = [field('region'), field('channel')];
const measure = { id: 'revenue', label: 'Net sales', visibility: 'visible', aggregate: 'sum', additivity: 'additive',
  input: field('amount'), dimensions, requiredScopeIds: [] };
const model = { id: 'm', revision: 1, name: 'Orders', connectionId: 'shop', database: 'shop', namespace: 'public',
  definition: { scopes: [], nodes: [{ id: 'sales', label: 'Sales', table: 'orders' }],
    measures: [measure,
      { ...measure, id: 'avg', label: 'Average sale', aggregate: 'avg', additivity: 'non_additive' },
      { ...measure, id: 'buyers', label: 'Unique buyers', aggregate: 'count_distinct', additivity: 'non_additive', input: field('buyer') },
      { ...measure, id: 'min', label: 'Smallest sale', aggregate: 'min', additivity: 'non_additive' },
      { ...measure, id: 'invalid', label: 'Unmarked sum', additivity: 'non_additive' },
    ] } };
const catalog = { connectionId: 'shop', connectionRevision: 1, tables: [{ name: 'orders', columns: [
  { name: 'id', family: 'integer' }, { name: 'region', family: 'text' },
  { name: 'channel', family: 'text' }, { name: 'amount', family: 'numeric' }, { name: 'buyer', family: 'text' },
] }] };
const permissions = { edit: true, drill: true, export: true };
const dashboard = { id: 'a', name: 'Sales overview', ownerId: 'author', modelId: 'm', modelRevision: 1, revision: 1,
  optionalFilters: [], selections: {}, tiles: [] };
const labels = ['row', 'column', 'value', 'rowTotal', 'columnTotal', 'grandTotal', 'rowCount', 'columnCount',
  'cellPresent', 'rowIsNull', 'columnIsNull', 'valueIsNull', 'rowTotalIsNull', 'columnTotalIsNull',
  'grandTotalIsNull', 'oversized', 'occupiedCount'];
const sales = [
  ['North', 'Online', 1250, 1970, 2100], ['North', 'Retail', 720, 1970, 1170], ['North', 'Partner', 0, 1970, 450],
  ['South', 'Retail', 450, 900, 1170], ['South', 'Partner', 450, 900, 450], ['South', null, null, 900, null],
  [null, 'Online', 850, 850, 2100],
];
// Filtered facts per cell: North/Online (10 A, 10 A, 10 B), North/Retail (50 A),
// South/Online (30 B), South/Retail (94 C). The server supplies each grain.
const projections = {
  sum: { cells: sales, grand: 3720 },
  avg: { cells: [
    ['North', 'Online', 10, 20, 15], ['North', 'Retail', 50, 20, 72],
    ['South', 'Online', 30, 62, 15], ['South', 'Retail', 94, 62, 72],
  ], grand: 34 },
  count_distinct: { cells: [
    ['North', 'Online', 2, 2, 2], ['North', 'Retail', 1, 2, 2],
    ['South', 'Online', 1, 2, 2], ['South', 'Retail', 1, 2, 2],
  ], grand: 3 },
};
const totals = { rowTotals: true, columnTotals: true, grandTotal: true };
const queries = [], plans = [], downloads = [];
let mode = 'complete';
function projection(tile) {
  if (tile.pivot.rowLevels) {
    const result = levelsProjection(tile.pivot, mode);
    result.plan.filterCoverage = { prompts: [], policyApplied: false };
    if (permissions.edit) result.plan.measure = { ...tile.measure, outputIndex: 2, aggregate: 'sum' };
    return result;
  }
  const { rowTotals, columnTotals, grandTotal } = tile.pivot;
  const { label, aggregate } = model.definition.measures.find(item => item.id === tile.measure.id);
  const { cells, grand } = projections[aggregate];
  const rowCount = new Set(cells.map(cell => cell[0])).size, columnCount = new Set(cells.map(cell => cell[1])).size;
  const rows = cells.map(([row, col, value, right, bottom]) => [
    row, col, value, rowTotals ? right : null, columnTotals ? bottom : null, grandTotal ? grand : null,
    rowCount, columnCount, 1, Number(row === null), Number(col === null), Number(value === null),
    Number(rowTotals && right === null), Number(columnTotals && bottom === null), 0, 0, cells.length,
  ]);
  const pivot = { ...tile.pivot, maxRows: 100, maxColumns: 32, maxCells: 1000,
    rowLabel: 'Region', columnLabel: 'Channel', measureLabel: label };
  const plan = { outputLabels: labels, pivot, drillAvailable: true, filterCoverage: { prompts: [], policyApplied: false } };
  if (permissions.edit) plan.measure = { ...tile.measure, outputIndex: 2, aggregate };
  if (mode === 'wide') {
    return { plan, rows: Array.from({ length: 960 }, (_, i) => [
      'Region ' + (1 + Math.floor(i / 32)), 'Channel ' + (1 + i % 32), 1, 32, 30, 960,
      30, 32, 1, 0, 0, 0, 0, 0, 0, 0, 960,
    ]) };
  }
  return { plan, rows: mode === 'empty' ? [] : mode === 'partial' ? rows.slice(0, -1) : rows };
}
function contributors(tile, selection) {
  const plan = { drill: true, pivotScope: mode === 'wrongScope' ? 'grand' : selection.pivotScope, outputLabels: ['Order ID'] };
  if (tile.measure.id !== 'buyers') return { plan, rows: [[18]] };
  assert.equal(selection.pivotScope, 'grand');
  plan.outputLabels.push('Buyer');
  plan.warnings = ['Related or repeated rows may differ from the measure count.'];
  return { plan, rows: ['A', 'A', 'B', 'A', 'B', 'C'].map((buyer, index) => [index + 1, buyer]) };
}
async function routeReport(route, path) {
  const ok = json => route.fulfill({ json });
  if (path === '/api/v1/auth/me') return ok({ user: { username: 'test' }, capabilities: permissions.edit
    ? ['schemer:access', 'schemer:author', 'schemoo:access'] : ['schemer:access'] });
  if (path === api) return ok({ dashboards: [{ id: 'a', name: dashboard.name, tileCount: dashboard.tiles.length }] });
  if (path.endsWith('/context')) {
    if (permissions.edit) return ok({ dashboard, model, catalog, permissions, maximumTiles: 24 });
    const tiles = dashboard.tiles.map(({ id, title, kind, dimensions, pivot }) => ({ id, title, kind, dimensions, pivot, measures: [], detailFields: [] }));
    return ok({ dashboard: { ...dashboard, tiles }, permissions, model: { ...model, definition: { scopes: [] }, bindingKey: 'a'.repeat(64) } });
  }
  if (path.endsWith('/impact')) return ok(savedModelImpact(dashboard, model));
  if (path === api + '/a' && route.request().method() === 'PUT') {
    const { expectedRevision, ...body } = route.request().postDataJSON();
    assert.equal(expectedRevision, dashboard.revision);
    Object.assign(dashboard, body, { revision: expectedRevision + 1 });
    return ok(dashboard);
  }
  if (path.endsWith('/plan')) {
    plans.push(route.request().postDataJSON());
    return ok({ sql: 'SELECT id FROM orders' });
  }
  if (!path.endsWith('/executions/stream')) return route.abort();
  const body = route.request().postDataJSON(), { selection } = body;
  queries.push(body);
  const tile = dashboard.tiles[0], tileId = tile.id;
  const { plan, rows } = selection ? contributors(tile, selection) : projection(tile);
  const frames = [{ type: 'start', snapshotAt: '2026-10-08T14:00:00Z', tiles: [{ tileId, plan }] }];
  if (mode === 'oversize') {
    frames.push({ type: 'error', tileId, code: 'pivot_too_large',
      message: 'Filter this pivot to at most 100 rows, 32 columns and 1000 cells.' });
  } else {
    frames.push({ type: 'rows', tileId, columns: plan.outputLabels.map(name => ({ name })), rows },
      { type: 'complete', tileId, rowCount: rows.length, limitReached: !selection && mode === 'partial' });
  }
  frames.push({ type: 'end' });
  return route.fulfill({ contentType: 'application/x-ndjson', body: frames.map(frame => JSON.stringify(frame) + '\n').join('') });
}

await offlineReport(routeReport, async page => {
  const button = name => page.getByRole('button', { name, exact: true });
  const press = name => button(name).press('Enter');
  const combo = name => page.getByRole('combobox', { name, exact: true });
  const choose = async (name, value) => {
    await combo(name).fill(value);
    await combo(name).press('Enter');
  };
  const capture = async name => {
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      if (name === 'levels-editor') await editor.locator('.pivot-totals').scrollIntoViewIfNeeded();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth
        && [...document.querySelectorAll('dialog[open], .tile-editor-body, .viewer-footer, .expanded-pane-header')]
          .every(node => node.scrollWidth <= node.clientWidth + 1)), name + ' ' + width);
      if (name === 'wide') await expect(at('bottom-right')).toBeInViewport({ ratio: 0.95 });
      if (process.argv[2]) await writeFile(process.argv[2] + '/' + name + '-' + width + '.png', await page.screenshot());
    }
  };
  await page.context().route('**/export', route => {
    downloads.push(JSON.parse(new URLSearchParams(route.request().postData()).get('payload')));
    return route.fulfill({ contentType: 'text/csv', headers: { 'Content-Disposition': 'attachment; filename="fresh.csv"' }, body: 'Order ID\n18' });
  });
  const editor = page.locator('.tile-editor'), card = page.locator('.analytics-tile');
  const dialog = page.locator('.expanded-dialog'), grid = dialog.locator('.pivot-table');
  const at = position => grid.locator('[data-position="' + position + '"]');
  await press('Add tile');
  await page.getByLabel('Tile title').fill('Sales by channel');
  await choose('Analytics view', 'Pivot table');
  await press('Apply & run');
  await expect(editor.getByRole('alert')).toContainText('average or distinct count');
  await combo('Saved measure').click();
  await expect(page.getByRole('option', { name: /Average sale|Unique buyers/ })).toHaveCount(2);
  await expect(page.getByRole('option', { name: /Smallest sale|Unmarked sum|Inline fields/ })).toHaveCount(0);
  await choose('Saved measure', 'Net sales');
  await choose('Rows', 'channel');
  await choose('Columns', 'region');
  await choose('Analytics view', 'KPI');
  await expect(page.locator('.ui-confirmation')).toContainText('pivot axes and totals');
  await page.locator('.ui-confirmation').getByText('Cancel').click();
  await expect(combo('Analytics view')).toHaveValue('Pivot table');
  await press('Swap rows and columns');
  await expect(combo('Rows')).toHaveValue(/region/);
  await expect(combo('Columns')).toHaveValue(/channel/);
  await page.getByLabel('Row totals', { exact: true }).uncheck();
  await page.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
  await choose('Add drill-through columns', 'id');
  await page.getByRole('tab', { name: 'View & fields' }).press('Enter');
  await capture('author');
  await press('Apply & run');
  await expect(card.locator('[data-scope=grand]')).toHaveText('3720');
  assert.deepEqual(dashboard.tiles[0], { id: dashboard.tiles[0].id, title: 'Sales by channel', kind: 'pivot', dimensions,
    measure: { id: 'revenue', modelRevision: 1 }, measures: [], detailFields: [field('id')], limit: 100,
    reportFilters: [], selections: {}, pivot: { ...totals, rowTotals: false } });
  await page.reload();
  await expect(card.locator('.pivot-table')).toBeVisible();
  await press('Edit Sales by channel');
  await expect(combo('Saved measure')).toHaveValue('Net sales');
  await expect(page.getByLabel('Row totals', { exact: true })).not.toBeChecked();
  await page.getByLabel('Row totals', { exact: true }).check();
  const runs = queries.length;
  await press('Apply & run');
  await expect(card.locator('[data-scope=row]')).toHaveCount(3);
  assert.equal(queries.length, runs + 1);
  assert.deepEqual(dashboard.tiles[0].pivot, totals);
  console.log('Author save, reopen, swap, totals update and fresh query passed');

  mode = 'partial';
  await press('Edit Sales by channel');
  await choose('Saved measure', 'Average sale');
  await expect(editor).toContainText('all filtered records in its group');
  await press('Apply & run');
  await expect(card).toContainText('Partial preview');
  assert.deepEqual(dashboard.tiles[0].measure, { id: 'avg', modelRevision: 1 });
  await card.press('Enter');
  await expect(at('r0-right')).toHaveText('20');
  await expect(at('bottom-c0')).toHaveText('15');
  await expect(at('r1-c1')).toHaveAccessibleName('Not loaded');
  await expect(at('bottom-c1')).toHaveText('72');
  await expect(at('r1-right')).toHaveText('62');
  await expect(at('bottom-right')).toHaveAccessibleName('Grand total 34');
  await at('r0-c0').press('Control+End');
  await capture('average');
  await press('Close expanded tile');
  mode = 'complete';
  model.revision = 2;
  await page.reload();
  await page.locator('#update-dashboard-model').press('Enter');
  await press('Repair tiles');
  await expect(editor).toContainText('Saved with model v1');
  await expect(editor).toContainText('Review “Average sale”');
  await choose('Saved measure', 'Unique buyers');
  await page.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
  await expect(editor).toContainText('COUNT DISTINCT');
  await choose('Add drill-through columns', 'buyer');
  await press('Stage changes');
  await page.locator('.dashboard-repair').getByRole('button', { name: 'Update to v2' }).press('Enter');
  await expect(card.locator('.pivot-table')).toBeVisible();
  assert.deepEqual(dashboard.tiles[0].measure, { id: 'buyers', modelRevision: 2 });
  assert.deepEqual(dashboard.tiles[0].dimensions, dimensions);
  assert.deepEqual(dashboard.tiles[0].pivot, totals);
  await card.press('Enter');
  await expect(dialog.locator('.pivot-summary')).toContainText('COUNT DISTINCT');
  await expect(at('r0-right')).toHaveText('2');
  await expect(at('bottom-c0')).toHaveText('2');
  await expect(at('bottom-right')).toHaveAccessibleName('Grand total 3');
  await at('r0-c0').press('Control+End');
  await capture('distinct');
  await press('Close expanded tile');
  permissions.edit = false;
  await page.reload();
  await expect(card).toContainText('Unique buyers');
  await card.press('Enter');
  await at('bottom-right').press('Enter');
  await expect(dialog.locator('.drill-body tr[data-result-index] td:last-child')).toHaveText(['A', 'A', 'B', 'A', 'B', 'C']);
  await expect(dialog.locator('.drill-pane')).toContainText('repeated rows may differ');
  await capture('distinct-drill');
  await press('Close expanded tile');
  console.log('Uneven averages, stale pin repair, shared distinct values and raw contributors passed');

  permissions.edit = true;
  await page.reload();
  await press('Edit Sales by channel');
  await choose('Saved measure', 'Net sales');
  await page.getByRole('tab', { name: 'Drill-through columns' }).press('Enter');
  await press('Remove Drill-through columns 2');
  await press('Apply & run');
  await expect(card).toContainText('Net sales');
  await card.press('Enter');
  await expect(grid.locator('thead tr')).toHaveCount(2);
  assert.ok(await grid.evaluate(table => [...table.querySelectorAll('td[headers]')].every(cell =>
    cell.headers.split(' ').every(id => table.contains(document.getElementById(id))))));
  await expect(at('r0-c2')).toHaveText('0');
  await expect(at('r0-c0')).toHaveAccessibleName('Region North Channel Online 1250');
  await expect(at('r0-c3')).toHaveAccessibleName('No records');
  await expect(at('r1-c3')).toHaveText('NULL');
  await expect(at('bottom-right')).toContainText('3720');
  await at('r0-c0').press('ArrowRight');
  await expect(at('r0-c1')).toBeFocused();
  await page.keyboard.press('Control+End');
  await expect(at('bottom-right')).toBeFocused();
  assert.ok(await dialog.locator('.pivot-viewport').evaluate(node => node.scrollLeft > 0));
  await page.keyboard.press('Control+Home');
  await expect(at('r0-c0')).toBeFocused();

  const cached = async () => {
    const event = page.waitForEvent('download');
    await press('Cached CSV');
    return readFile(await (await event).path(), 'utf8');
  };
  assert.ok((await cached()).includes('"North","Partner","0","1970"'));
  const selection = (pivotScope, ...dimensions) => ({ expectedRevision: dashboard.revision, selections: {},
    selection: { pivotScope, dimensions, measureIndex: 0 } });
  const region = { table: 'sales', column: 'region', value: null }, channel = { table: 'sales', column: 'channel', value: 'Online' };
  const checkDownload = async (name, body) => {
    const count = downloads.length;
    await press(name);
    await expect.poll(() => downloads.length).toBe(count + 1);
    assert.deepEqual(downloads.at(-1), body);
  };
  await checkDownload('Download full results', { expectedRevision: dashboard.revision, selections: {}, selection: null });
  for (const [target, scope, body] of [
    ['r2-c0', 'Cell', selection('cell', region, channel)], ['r2-right', 'Row total', selection('row', region)],
    ['bottom-c0', 'Column total', selection('column', channel)], ['bottom-right', 'Grand total', selection('grand')],
  ]) {
    await at(target).press('Enter');
    await expect(dialog.locator('.drill-body table')).toContainText('18');
    await expect(dialog.locator('#drill-scope')).toContainText(scope);
    assert.deepEqual(queries.at(-1), body);
    await press('Show detail SQL');
    await expect(page.locator('.sql-dialog')).toContainText('SELECT id');
    assert.deepEqual(plans.at(-1), body);
    await press('Close SQL');
    if (scope === 'Row total') {
      assert.equal(await cached(), '"Order ID"\r\n"18"');
      await capture('contributors');
    }
    await checkDownload('Download selected records', body);
    await press('Close details');
    await expect(at(target)).toBeFocused();
  }
  console.log('Keyboard, full and cached CSV, four matching plan/run/export selection bodies passed');
  await press('Close expanded tile');
  permissions.edit = false;
  await page.reload();
  await expect(card.locator('.pivot-table')).toBeVisible();
  await card.press('Enter');
  await expect(button('Cached CSV')).toHaveCount(0);
  await expect(button('Show tile SQL')).toHaveCount(0);
  await expect(dialog).not.toContainText('revenue');
  await capture('viewer');
  await at('r0-c0').press('Control+End');
  await expect(at('bottom-right')).toBeFocused();
  await expect(dialog.locator('.pivot-more')).toBeVisible();
  await expect(at('bottom-right')).toHaveAccessibleName('Grand total 3720');
  assert.equal(await at('bottom-right').evaluate(button => {
    const range = document.createRange();
    range.selectNodeContents(button.firstChild.lastChild);
    return range.getClientRects().length;
  }), 1);
  if (process.argv[2]) await writeFile(process.argv[2] + '/totals-390.png', await page.screenshot());
  mode = 'wrongScope';
  await at('r0-c0').press('Enter');
  await expect(dialog.locator('.drill-body')).toContainText('do not match this pivot selection');
  await expect(button('Download selected records')).toHaveCount(0);
  await press('Close details');
  mode = 'partial';
  await dialog.getByRole('button', { name: 'Refresh dashboard' }).press('Enter');
  await expect(card).toContainText('Partial preview');
  await card.press('Enter');
  await expect(at('r1-c0')).toHaveAccessibleName('Not loaded');
  await expect(at('bottom-c0')).toHaveText('2100');
  await capture('partial');
  await at('bottom-right').press('Enter');
  await expect(dialog.locator('.drill-body table')).toContainText('18');
  assert.deepEqual(queries.at(-1), selection('grand'));
  await checkDownload('Download selected records', selection('grand'));
  await press('Close expanded tile');
  permissions.drill = permissions.export = false;
  await page.reload();
  await expect(card).toContainText('Partial preview');
  await card.press('Enter');
  await expect(grid.getByRole('button')).toHaveCount(0);
  await expect(dialog.locator('.viewer-footer:visible')).toHaveCount(0);
  await at('r0-c0').press('ArrowDown');
  await expect(at('r1-c0')).toBeFocused();
  await press('Close expanded tile');
  mode = 'oversize';
  await press('Refresh dashboard');
  await expect(card).toContainText('Filter this pivot to at most 100 rows, 32 columns and 1000 cells.');
  await expect(card.locator('table')).toHaveCount(0);
  await card.press('Enter');
  await expect(dialog).toContainText('Filter this pivot to at most 100 rows, 32 columns and 1000 cells.');
  await expect(grid).toHaveCount(0);
  await press('Close expanded tile');
  mode = 'empty';
  await press('Retry dashboard');
  await expect(card).toContainText('No matching rows');
  console.log('Viewer controls, scope mismatch, partial totals, grant restrictions, oversized error and empty retry passed');
  mode = 'wide';
  await press('Refresh dashboard');
  await expect(card).toContainText('30 rows × 32 columns');
  await card.press('Enter');
  await at('r0-c0').press('Control+End');
  await expect(at('bottom-right')).toBeFocused();
  assert.ok(await grid.evaluate(table => {
    const viewport = table.parentElement, bounds = viewport.getBoundingClientRect();
    const head = table.tHead.getBoundingClientRect(), total = table.tFoot.querySelector('th').getBoundingClientRect();
    return viewport.scrollTop > 0 && viewport.scrollLeft > 0 && Math.abs(head.top - bounds.top) <= 2
      && Math.abs(total.left - bounds.left) <= 2;
  }));
  await capture('wide');
  console.log('All 32 columns with pinned headers and two-axis scrolling passed');

  mode = 'complete';
  permissions.edit = permissions.export = permissions.drill = true;
  measure.dimensions = [...dimensions, field('city'), field('device')];
  catalog.tables[0].columns.push({ name: 'city', family: 'text' }, { name: 'device', family: 'text' });
  await page.reload();
  await press('Edit Sales by channel');
  await choose('Row detail', 'city');
  const checked = name => editor.getByRole('checkbox', { name, exact: true });
  await checked('Row totals').uncheck();
  await press('Apply & run');
  await expect(card.locator('[data-scope=rowSubtotal]')).toHaveText('10');
  await expect(card.locator('[data-scope=rowSubtotalTotal], [data-scope=columnSubtotal]')).toHaveCount(0);
  await expect(card.locator('[data-scope=grand]')).toHaveText('10');
  assert.deepEqual(dashboard.tiles[0].pivot, { ...options, rowTotals: false, columnLevels: 1, columnSubtotals: false });
  await press('Edit Sales by channel');
  await checked('Row totals').check();
  await checked('Row subtotals').uncheck();
  await press('Swap rows and columns');
  await expect(combo('Column detail')).toHaveValue(/city/);
  await expect(checked('Column subtotals')).not.toBeChecked();
  await expect(checked('Row subtotals')).toHaveCount(0);
  await press('Swap rows and columns');
  await press('Remove row detail');
  await expect(checked('Row subtotals')).toHaveCount(0);
  await choose('Row detail', 'city');
  await press('Move row detail first');
  await expect(combo('Rows')).toHaveValue(/city/);
  await press('Move row detail first');
  await combo('Column detail').click();
  await expect(page.getByRole('option', { name: /city|channel|region|amount/ })).toHaveCount(0);
  await choose('Column detail', 'device');
  await checked('Column subtotals').uncheck();
  await capture('levels-editor');
  await press('Apply & run');
  await expect(card.locator('[data-scope=rowSubtotal]')).toHaveCount(6);
  await expect(card.locator('[data-scope=groupSubtotal]')).toHaveCount(0);
  assert.deepEqual(dashboard.tiles[0].dimensions, ['region', 'city', 'channel', 'device'].map(field));
  assert.deepEqual(dashboard.tiles[0].pivot, { ...options, columnSubtotals: false });

  model.revision++;
  measure.dimensions[2] = field('town');
  catalog.tables[0].columns.push({ name: 'town', family: 'text' });
  await page.reload();
  await page.locator('#update-dashboard-model').press('Enter');
  await press('Repair tiles');
  await expect(combo('Row detail')).toBeDisabled();
  await choose('Saved measure', 'Net sales');
  await expect(editor).toContainText(/Replace unavailable field.*city/);
  await expect(checked('Column subtotals')).not.toBeChecked();
  await choose('Row detail', 'town');
  await checked('Column subtotals').check();
  await press('Stage changes');
  await page.locator('.dashboard-repair').getByRole('button', { name: 'Update to v3' }).press('Enter');
  await expect(card.locator('[data-scope=groupSubtotal]')).toHaveCount(4);
  assert.deepEqual(dashboard.tiles[0].dimensions, ['region', 'town', 'channel', 'device'].map(field));
  assert.deepEqual(dashboard.tiles[0].pivot, options);
  console.log('Nested editor, independent subtotals, reordering, swap, replacement and model repair passed');

  await card.press('Enter');
  await expect(grid.locator('thead tr')).toHaveCount(3);
  await expect(grid.locator('th[scope=rowgroup]').first()).toHaveAttribute('rowspan', '3');
  await expect(grid.locator('th[scope=colgroup]').first()).toHaveAttribute('colspan', '3');
  assert.ok(await grid.evaluate(table => [...table.querySelectorAll('td[headers]')].every(cell =>
    cell.headers.split(' ').every(id => table.querySelector('th#' + id)))));
  await expect(at('r0-c0')).toHaveAccessibleName('Region North City NULL Channel Online Device NULL 10');
  await expect(at('rg0s-cg0s')).toHaveAccessibleName('Region North Subtotal Channel Online Subtotal 19');
  await expect(at('rg1s-cg0s')).toHaveText('NULL');
  await expect(at('rg0s-cg1s')).toHaveAccessibleName('No records');
  await at('r0-c0').press('ArrowDown');
  await expect(at('r2-c0')).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(at('rg0s-c0')).toBeFocused();
  await capture('levels');
  const csv = await cached();
  assert.ok(csv.includes('"rowChild","columnChild","rowSubtotal","columnSubtotal","groupSubtotal"'));
  assert.ok(csv.includes('"rowSubtotalTotalIsNull","columnSubtotalTotalIsNull"'));
  const north = { ...region, value: 'North' }, town = { ...region, column: 'town' }, device = { ...region, column: 'device' };
  for (const [target, scope, chips, ...dimensions] of [
    ['r0-c0', 'cell', 'Cell', north, town, channel, device],
    ['r0-right', 'row', 'Row total', north, town], ['bottom-c0', 'column', 'Column total', channel, device],
    ['rg0s-c0', 'rowSubtotal', 'Row subtotal', north, channel, device],
    ['r0-cg0s', 'columnSubtotal', 'Column subtotal', north, town, channel],
    ['rg0s-cg0s', 'groupSubtotal', 'Group subtotal', north, channel],
    ['rg0s-right', 'rowSubtotalTotal', 'Row group total', north],
    ['bottom-cg0s', 'columnSubtotalTotal', 'Column group total', channel],
  ]) {
    const body = selection(scope, ...dimensions);
    await at(target).press('Enter');
    await expect(dialog.locator('.drill-body table')).toContainText('18');
    await expect(dialog.locator('#drill-scope')).toContainText(chips);
    assert.deepEqual(await dialog.locator('#drill-scope span').allTextContents(), dimensions.map(d =>
      ({ region: 'Region', town: 'City', channel: 'Channel', device: 'Device' })[d.column]
        + (d.value === null ? ' is NULL' : ' = ' + JSON.stringify(d.value))));
    assert.deepEqual(queries.at(-1), body);
    await press('Show detail SQL');
    await expect(page.locator('.sql-dialog')).toContainText('SELECT id');
    assert.deepEqual(plans.at(-1), body);
    await press('Close SQL');
    await checkDownload('Download selected records', body);
    await press('Close details');
    await expect(at(target)).toBeFocused();
  }
  console.log('Nested NULL children, grouped drill chips, SQL, cached CSV and scoped fresh exports passed');
  permissions.edit = false;
  mode = 'partial';
  await page.reload();
  await expect(card).toContainText('Partial preview');
  await card.press('Enter');
  await expect(at('r2-c2')).toHaveAccessibleName('Not loaded');
  await expect(at('rg0s-c2')).toHaveText('5');
  await expect(at('rg0s-cg0s')).toHaveText('19');
  await capture('levels-partial');
  await at('rg0s-cg0s').press('Enter');
  await expect(dialog.locator('.drill-body table')).toContainText('18');
  await capture('levels-detail');
  await checkDownload('Download selected records', selection('groupSubtotal', north, channel));
  await press('Close expanded tile');
  mode = 'wide';
  await press('Refresh dashboard');
  await expect(card).toContainText('30 rows × 32 columns');
  await card.press('Enter');
  await at('r0-c0').press('Control+End');
  await expect(at('bottom-right')).toBeFocused();
  await page.keyboard.press('ArrowUp');
  await page.keyboard.press('ArrowLeft');
  await expect(at('rg5s-cg7s')).toBeFocused();
  await capture('levels-wide');
  assert.ok(await grid.evaluate(table => {
    const bounds = table.parentElement.getBoundingClientRect(), head = table.tHead.getBoundingClientRect();
    const parent = table.querySelector('tbody:last-of-type th[scope=rowgroup]').getBoundingClientRect();
    const inner = table.querySelector('tbody:last-of-type .pivot-inner').getBoundingClientRect();
    const cell = document.activeElement.getBoundingClientRect();
    return Math.abs(head.top - bounds.top) <= 2 && Math.abs(parent.left - bounds.left) <= 2
      && Math.abs(inner.left - parent.right) <= 2 && cell.left >= inner.right - 1 && cell.top >= head.bottom - 1;
  }));
  await page.keyboard.press('Control+Home');
  await expect(at('r0-c0')).toBeFocused();
  console.log('Partial group totals, shared-view export, pinned multilevel headers and keyboard scrolling passed');
});
