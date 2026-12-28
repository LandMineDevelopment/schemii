import test from 'node:test';
import assert from 'node:assert/strict';
import { QueryControl } from '#common/query-control.js';
import { requestJson } from '#common/http.js';
import { accountGrantChecks, needsGrantCheck } from '#common/admin-data.js';

test('activating an account rechecks the files retained in a reduced direct grant', () => {
  const grant = { owner_id:'owner', connection_id:'profile', allow_authoring:true };
  const retained = { connections:[grant], dashboards:[], capabilities:[] };
  const user = { disabled:true, is_admin:false, direct_access:{ ...retained, connections:[{...grant,allow_ai:true}] } };
  const role = { id:'other', connections:[], dashboards:[], capabilities:[] };
  assert.deepEqual(accountGrantChecks(user, {direct_access:retained}), []);
  for (const patch of [{disabled:false}, {is_admin:true}, {role_ids:[role.id],expected_roles:[role]}]) {
    const additions = patch.expected_roles || [];
    assert.deepEqual(accountGrantChecks(user, patch), additions);
    assert.deepEqual(accountGrantChecks(user, {...patch,direct_access:retained}), [...additions, retained]);
  }
});

test('removing rights and unchanged memberships do not require a mounted source', () => {
  const grant = { owner_id: 'owner', connection_id: 'profile', allow_authoring: true };
  const role = {name:'Reports',user_ids:['a','b'],connections:[grant],capabilities:[],dashboards:[]};
  assert.equal(needsGrantCheck(role,{...role,user_ids:['b','a']}),false);
  assert.equal(needsGrantCheck(role,{...role,user_ids:['a']}),false);
  assert.equal(needsGrantCheck(role,{...role,connections:[{...grant,allow_authoring:false}]}),false);
  assert.equal(needsGrantCheck(role,{...role,user_ids:['b','c']}),true);
  assert.equal(needsGrantCheck(role,{...role,name:'New'}),true);
  assert.equal(needsGrantCheck(role,{...role,connections:[{...grant,allow_ai:true}]}),true);
});

import { readResultStream } from '../src/schemii/schemer/web/result-cache.js';

test('reserve one whole stream before sending data and never resend after owner loss', async () => {
  const calls = [], report = '/api/v1/schemer/dashboards/sales/executions/stream';
  const body = { expectedRevision: 2, selections: { orders: { values: { region: 'north' } } } };
  const fetcher = async (url, options) => {
    calls.push([url, options.method, options.body && JSON.parse(options.body)]);
    if (url.endsWith('/query-controls')) return Response.json({ id: 'ctl_' + '1'.repeat(32) });
    if (url.endsWith('/placements')) return Response.json({ reservation: 'a'.repeat(32) });
    if (url.endsWith('/dispatch')) return Response.json({ error: { code: 'owner_unavailable' } }, {status:503});
    return Response.json({}, { headers: { 'X-Schemii-Placement': '1' } });
  };
  await requestJson('/api/v1/auth/me', { fetcher });
  const control = new QueryControl((url, options) => requestJson(url, { ...options, fetcher }));
  await assert.rejects(readResultStream(report, body, () => {}, null, control, fetcher), /reconnect/);
  assert.deepEqual(calls.slice(1), [
    ['/api/v1/common/query-controls', 'POST', { path: report, method: 'POST' }],
    ['/api/v1/common/placements', 'POST', { purpose:'dashboard.run',resource:'sales' }],
    [`/api/v1/common/operations/${'a'.repeat(32)}/dispatch`, 'POST',body],
  ]);
  for (const [url,purpose,resource,item,method='POST'] of [
    ['/api/v1/schemer/dashboards','dashboard.create','m'],
    ['/api/v1/schemer/dashboards/s','dashboard.update','m','s','PUT'],
    ['/api/v1/schemoo/models/m/explain','model.explain','m'],
    ['/api/v1/schemoo/models/m','model.replace','m',null,'PUT'],
    ['/api/v1/schemoo/models/m','model.patch','m',null,'PATCH'],
    ['/api/v1/schemoo/models/m/layout','model.layout','m',null,'PUT'],
    ['/api/v1/schemoo/models/m/explore','model.explore','m',null,'PUT'],
    ['/api/v1/schemoo/models/m/duplicate','model.duplicate','m'],
    ['/api/v1/schemer/dashboards/s/context?includeDashboard=true','dashboard.context','s',null,'GET'],
    ['/api/v1/schemer/dashboards/s/tiles/t/export','tile.export.drill','s','t'],
    ['/api/v1/schemer/dashboards/s/tiles/orders.by-day%20%C3%A9%25/plan','tile.plan.drill','s','orders.by-day é%'],
    ['/api/v1/admin/schemii-snapshots','admin.register','archive',':3'],
    ['/api/v1/schemii/snapshot-workspaces','diagram.open','source'],
  ]) {
    const data = { modelId:'m', tiles:[{}], selection:{}, connectionId:'source', generation:3, snapshotId:'archive' };
    await assert.rejects(requestJson(url, { fetcher,method,body:data }),/reconnect/);
    assert.deepEqual(calls.at(-2)[2], { purpose,resource,...(item?{item}:{}) });
  }
  await requestJson('/api/v1/schemer/dashboards/s', { fetcher,method:'PUT',body:{tiles:[]} });
  assert.equal(calls.at(-1)[1], 'PUT');
  let count=0;
  await assert.rejects(requestJson('/api/v1/schemer/dashboards/closed/context', { fetcher: async () => {
    count++;
    return Response.json({ error:{code:'route_denied'} }, {status:403});
  }}), error=>error.code==='route_denied');
  assert.equal(count,1);
});

test('a retained tile can still request a fresh export after a title-only save', async t => {
  const { DashboardStreams } = await import('../src/schemii/schemer/web/dashboard-streams.js');
  const tile = { id:'orders.by-day é%', title:'Orders', limit:20 };
  const dashboard = { id:'sales', tiles:[tile], revision:1 };
  const view = { dashboard, body:{expectedRevision:1}, permissions:{edit:true,export:true},
    url:'/api/v1/schemer/dashboards/sales' };
  const streams = new DashboardStreams({running(){},changed(){}});
  streams.view = view;
  const cache = streams.create(tile, null);
  cache.complete = true;
  streams.main.set(tile.id, cache);
  streams.saved(dashboard, {...view, dashboard:{...dashboard,name:'Renamed',revision:2},body:{expectedRevision:2}});
  const fetch = t.mock.method(globalThis, 'fetch', async path => path.endsWith('/placements')
    ? Response.json({error:{code:'owner_unavailable'}},{status:503})
    : Response.json({},{headers:{'X-Schemii-Placement':'1'}}));
  await requestJson('/api/v1/auth/me');
  const control = new QueryControl(async (_, { body }) => {
    assert.deepEqual(body, { method:'POST', path:view.url + '/tiles/orders.by-day%20%C3%A9%25/export' });
    return { id:'ctl_' + '2'.repeat(32) };
  });
  await assert.rejects(cache.download(control), /reconnect/);
  assert.deepEqual(JSON.parse(fetch.mock.calls.at(-1).arguments[1].body),
    {purpose:'tile.export',resource:'sales',item:tile.id});
  streams.view.permissions = { edit:true, export:false };
  const denied = new QueryControl();
  await cache.download(denied);
  assert.equal(denied.booking, undefined);
  streams.stop();
});
