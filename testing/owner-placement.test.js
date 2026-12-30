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

import { canBatchProposals } from '../src/schemii/schemii/web/assets/assistant-timeline.js';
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
  const catalogs = Array(2).fill({ actionType:'app_action', details:{ operation:'working_catalog', args:{} } });
  assert.equal(canBatchProposals(catalogs), true);
  await requestJson('/api/v1/auth/me', { fetcher });
  assert.equal(canBatchProposals(catalogs), false);
  assert.equal(canBatchProposals(Array(2).fill({ actionType:'data_read', details:{sql:'select 1'} })), true);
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
    ['/api/v1/schemer/dashboards/models/current/impact','dashboard.impact','current'],
    ['/api/v1/schemii/ai/chats/c/messages','assistant.schemii.messages','c','source'],
    ['/api/v1/schemii/ai/chats/c/messages','assistant.schemii.review','c','source'],
    ['/api/v1/schemii/ai/chats/c/proposals/p/executions','assistant.schemii.execute','c','p'],
    ['/api/v1/schemii/ai/chats/c/continue','assistant.schemii.continue','c'],
    ['/api/v1/schemoo/ai/chats/c/messages','assistant.schemoo.messages','c'],
    ['/api/v1/schemer/ai/chats/c/approval','assistant.schemer.approval','c','pending'],
    ['/api/v1/schemer/ai/chats/c/explain','assistant.schemer.explain','c'],
    ['/api/v1/schemer/ai/chats/c','assistant.schemer.open','c',null,'GET'],
    ['/api/v1/schemoo/ai/chats/c','assistant.schemoo.open','c',null,'GET'],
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
    const data = { text:'private', pendingId:'pending', workingSource:{connectionId:'source', review:purpose.endsWith('.review') ? {digest:'private'} : null},
      modelId:'m', tiles:[{}], selection:{}, connectionId:'source', generation:3, snapshotId:'archive',
      snapshot:{dashboardId:'private',rows:[['private']]},approval:'private',requestId:'private' };
    await assert.rejects(requestJson(url, { fetcher,method,body:data }),/reconnect/);
    assert.deepEqual(calls.at(-2)[2], { purpose,resource,...(item?{item}:{}) });
  }
  await requestJson('/api/v1/schemer/dashboards/s', { fetcher,method:'PUT',body:{tiles:[]} });
  assert.equal(calls.at(-1)[1], 'PUT');
  const progress = 'after=17&view=snapshot&revision=3&streamId=stream&offset=24&executingProposalId=prop_' + 'a'.repeat(32);
  for (const read of ['activity', 'proposals', 'operations', 'transient-responses']) {
    const query = read === 'activity' ? progress : undefined;
    const path = '/api/v1/schemii/ai/chats/c/' + read + (query ? '?' + query : '');
    await requestJson(path, { fetcher:async (url, options) => {
      if (url.endsWith('/placements')) {
        assert.deepEqual(JSON.parse(options.body), { purpose:'assistant.schemii.' + read, resource:'c' });
        return Response.json({ reservation:'b'.repeat(32) });
      }
      assert.ok(url.endsWith('/dispatch'));
      assert.equal(options.headers['Query-Page'], query);
      return Response.json({});
    } });
  }
  const copy = 'schemii/workspaces/ws/console/sessions/raw/copy';
  const ticket = 'cpy_' + 'a'.repeat(32);
  for (const [method, path, purpose, resource, item] of [
    ['GET','schemii/snapshot-workspaces/sw/reads/r?offset=5&limit=2','read.page','r','sw'],
    ['POST','schemii/workspaces/ws/console/sessions/raw/cancel','session.stop','raw','ws'],
    ['PUT',copy + '/uploads/' + ticket,'session.put','raw','ws:' + ticket],
    ['POST',copy + '/download','session.stream','raw','ws'],
    ['GET',copy + '/downloads/' + ticket,'session.save','raw','ws:' + ticket],
    ['GET',copy + '/downloads/' + ticket + '/status','session.receipt','raw','ws:' + ticket],
    ['GET','common/query-executions/q/results/r?cursor=secret','common.page','q','r'],
    ['GET','schemii/workspaces/ws/console/executions/q/results/r/export.csv','execution.export','q','ws:r'],
    ['DELETE','schemii/snapshot-workspaces/sw/reads/r','read.close','r','sw'],
  ]) {
    const calls = [];
    await requestJson('/api/v1/' + path, { method, fetcher: async (url, options) => {
      calls.push({ url, ...options });
      return Response.json({ reservation: 'b'.repeat(32) });
    } });
    assert.equal(calls.length, 2);
    assert.deepEqual(JSON.parse(calls[0].body), { purpose: 'retained.' + purpose, resource, item });
    assert.equal(calls[1].method, 'POST');
    assert.equal(calls[1].url.endsWith(method === 'PUT' ? '/dispatch/upload' : '/dispatch'), true);
    assert.equal(calls[1].headers['Query-Page'], path.split('?')[1]);
  }
  const invalid = '/api/v1/' + copy + '/uploads/' + ticket + '/status';
  await requestJson(invalid, { method:'PUT', fetcher });
  assert.equal(calls.at(-1)[0], invalid);
  let count=0;
  await assert.rejects(requestJson('/api/v1/schemer/dashboards/closed/context', { fetcher: async () => {
    count++;
    return Response.json({ error:{code:'route_denied'} }, {status:403});
  }}), error=>error.code==='route_denied');
  assert.equal(count,1);
});

test('measure reads reserve only the model and revision before owner dispatch', async () => {
  await requestJson('/api/v1/auth/me', {
    fetcher: async () => Response.json({}, { headers: { 'X-Schemii-Placement': '1' } }),
  });
  const base = '/api/v1/schemoo/models/m/';
  const reservation = 'c'.repeat(32);
  const execution = { measure: { id:'sold', modelRevision:7 } };
  for (const [suffix, purpose, item, body] of [
    ['measures', 'model.measures'],
    ['measures?expected_revision=7', 'model.measures', '7'],
    ['measures/manifest?expected_revision=7', 'model.manifest', '7'],
    ['executions', 'model.executions', undefined, execution],
  ]) {
    const path = base + suffix, method = body ? 'POST' : 'GET';
    for (const placed of [true, false]) {
      const calls = [];
      await requestJson(path, { method, body, fetcher: async (url, options) => {
        calls.push([url, options.method, options.body && JSON.parse(options.body)]);
        if (url.endsWith('/placements')) {
          return placed ? Response.json({ reservation }) : new Response(null, { status:204 });
        }
        assert.equal(options.headers['Query-Page'], undefined);
        return Response.json({});
      } });
      assert.deepEqual(calls, [
        ['/api/v1/common/placements', 'POST', { purpose, resource:'m', ...(item ? { item } : {}) }],
        placed ? [`/api/v1/common/operations/${reservation}/dispatch`, 'POST', body] : [path, method, body],
      ]);
    }
  }
  const attempts = [];
  await assert.rejects(requestJson(base + 'measures/manifest', { fetcher: async (url, options) => {
    attempts.push([url, JSON.parse(options.body)]);
    return Response.json({ error: { code:'invalid_revision' } }, { status:422 });
  } }), error => error.code === 'invalid_revision');
  assert.deepEqual(attempts, [['/api/v1/common/placements', { purpose:'model.manifest', resource:'m' }]]);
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

import { createSnapshotReader } from '../src/schemii/schemii/web/assets/snapshot-reads.js';
test('a file Stop waits for the exact control, never an abort or handle retirement', async () => {
  let settle, read, last, observed;
  const saved = { id: 'sw', fingerprint: 'original' };
  const api = {
    reserve: (id, op, fingerprint, signal) => new Promise((resolve, reject) => {
      read = signal;
      signal.addEventListener('abort', () => reject(new Error('browser aborted')));
    }),
    stop: signal => new Promise(resolve => { observed = signal; settle = resolve; }),
  };
  const reader = createSnapshotReader(api, {
    workspace: () => saved, render: state => { last = state; }, invalidate: assert.fail,
  });
  const work = reader.run({ operation: 'query', sql: 'select 1' });
  const pending = reader.stop();
  await work;
  assert.ok(read.aborted && read === observed);
  assert.match(last.notice, /Waiting for confirmation/);
  settle('unconfirmed');
  await pending;
  assert.match(last.notice, /could not be confirmed/);
});
