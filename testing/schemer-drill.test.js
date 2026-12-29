import assert from 'node:assert/strict';
import test from 'node:test';
import { sameQuery, verifyReportContext } from '../src/schemii/schemer/web/dashboard-refresh.js';
import { markSelection, tileErrors } from '../src/schemii/schemer/web/dashboard-state.js';
import { DashboardStreams } from '../src/schemii/schemer/web/dashboard-streams.js';

function checkKpi() {
  const fields = Array.from({ length: 65 }, (_, i) => ({ table: 'customers', column: i ? 'c' + i : 'spend' }));
  const tile = { kind: 'kpi', title: 'Spend', dimensions: [], measures: [{ ...fields[0], aggregate: 'sum' }], detailFields: [] };
  const grouped = { ...tile, measures: [{ table: 'summary', column: 'amount', aggregate: 'none' }] };
  assert.match(tileErrors(grouped).join(' '), /aggregation report/);
  assert.deepEqual(tileErrors(tile), []);
  assert.deepEqual(tileErrors({ ...tile, detailFields: undefined }), []);
  const table = { ...tile, kind: 'aggregate', measures: fields.slice(0, 64).map(field => ({ ...field, aggregate: 'sum' })) };
  assert.deepEqual(tileErrors({ ...table, detailFields: fields.slice(0, 2) }), []);
  assert.deepEqual(tileErrors({ ...table, measures: [...table.measures.slice(0, 63), { ...fields[0], aggregate: 'avg' }], detailFields: fields.slice(-1) }), []);
  assert.match(tileErrors({ ...table, detailFields: fields.slice(-1) }).join(' '), /64 distinct/);
  assert.equal(sameQuery(tile, { ...tile, kind: 'aggregate' }), false);
}

test('viewer validates KPI and drill eligibility, rechecks access and recovers after restoration', async t => {
  checkKpi();
  const measures = ['sum', 'avg'].map(aggregate => ({ table: 'o', column: 'amount', aggregate }));
  const tile = { id: 'orders', dimensions: [{ table: 'o', column: 'region' }], measures, detailFields: [] };
  const dashboard = { id: 'report', ownerId: 'author', revision: 3, modelId: 'sales', modelRevision: 2, tiles: [tile] };
  const model = { id: 'sales', revision: 2, definition: { scopes: [] }, bindingKey: 'a'.repeat(64) };
  const permissions = { edit: false, drill: true, export: false };
  const body = { expectedRevision: 3, selections: { period: { values: { year: 2025 } } } };
  const view = { dashboard, model, permissions, catalog: {}, url: '/report', body };
  const requests = [], denied = [];
  let live = structuredClone(view);
  const streams = new DashboardStreams({
    verify: original => verifyReportContext(original, live),
    denied: error => denied.push(error.code),
    changed() {}, running() {},
  });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const payload = JSON.parse(options.body);
    if (url.endsWith('/query-controls')) return Response.json({ id: 'ctl_' + '1'.repeat(32) });
    assert.ok(options.headers['Query-Control']);
    requests.push([url, payload]);
    if (live.forbidden) return Response.json({ code: 'report_action_forbidden' }, { status: 403 });
    const row = payload.selection ? ['west'] : ['west', 100, 50];
    return new Response([
      { type: 'start', tiles: [{ tileId: tile.id }] },
      { type: 'rows', tileId: tile.id, columns: row.map(() => ({})), rows: [row] },
      { type: 'complete', tileId: tile.id }, { type: 'end' },
    ].map(frame => JSON.stringify(frame)).join('\n'));
  });
  await streams.all(view);
  const selection = markSelection(tile, streams.main.get(tile.id).rows[0], 1);
  assert.deepEqual(selection, { dimensions: [{ table: 'o', column: 'region', value: 'west' }], measureIndex: 1 });
  const first = streams.drill(tile, selection);
  assert.deepEqual((await first.loadMore()).rows, [['west']]);
  assert.deepEqual(requests[1], ['/report/tiles/orders/executions/stream', { ...body, selection }]);
  streams.hideDrill(first);
  assert.equal(first.rows.length, 0);

  const readOnly = { ...view, permissions: { ...permissions, drill: false } };
  for (live of [
    readOnly,
    { ...view, model: { ...model, bindingKey: 'b'.repeat(64) } },
    { ...view, model: { ...model, bindingKey: undefined } },
    { ...view, dashboard: { ...dashboard, revision: 4 } },
    { ...view, forbidden: true },
  ]) {
    const result = await streams.drill(tile, selection).loadMore();
    assert.equal(denied.pop(), live.forbidden ? 'report_action_forbidden' : 'report_source_mismatch');
    assert.deepEqual(result.rows, []);
    assert.equal(requests.length, live.forbidden ? 3 : 2);
  }
  live = structuredClone(view);
  assert.deepEqual((await streams.drill(tile, selection).loadMore()).rows, [['west']]);
  live = structuredClone(readOnly);
  await streams.all(readOnly);
  await streams.run(readOnly, tile);
  assert.equal(streams.main.get(tile.id).complete, true);
  assert.equal((await streams.drill(tile, selection).loadMore()).failure.code, 'report_source_mismatch');
  assert.equal(requests.length, 6);
  streams.stop();
  assert.equal(streams.budget.rows, 0);
});
