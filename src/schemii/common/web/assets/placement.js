// One same-origin dispatch for a complete report, preview or inspection.
// A selector has only the public IDs needed before accepting a live body.
let enabled = false;
export function usesOwnerRouting() { return enabled; }
export function observeRouting(response) {
  if (response.headers?.get?.('X-Schemii-Placement') === '1') enabled = true;
}

function retained(key, method) {
  const match = /^(?:schemii\/(?:workspaces\/([^/]+)\/console\/(sessions|transactions|executions)|snapshot-workspaces\/([^/]+)\/reads)|common\/query-executions)\/([^/]+)(.*)$/.exec(key);
  if (!match) return;
  const [, workspace, family, diagram, resource, tail] = match;
  const kind = diagram ? 'read' : ({ sessions: 'session', transactions: 'transaction', executions: 'execution' })[family] || 'common';
  const item = id => [workspace || diagram, id].filter(Boolean).join(':') || undefined;
  const action = (name, id) => ({ purpose: `retained.${kind}.${name}`, resource, item: item(id) });
  const route = method + ' ' + tail;
  if (kind === 'read') {
    const code = { 'GET ': 'page', 'POST /run': 'run', 'DELETE ': 'close', 'GET /export.csv': 'export' }[route];
    if (code) return action(code);
  } else if (kind === 'session') {
    const code = {
      'GET ': 'view', 'DELETE ': 'close', 'GET /activity': 'activity', 'POST /cancel': 'stop',
      'POST /executions': 'run', 'POST /explain': 'plan', 'POST /copy/uploads': 'upload',
      'POST /copy/downloads': 'download', 'POST /copy/download': 'stream',
    }[route];
    if (code) return action(code);
    const command = /^GET \/executions\/([^/]+)$/.exec(route);
    if (command) return action('status', command[1]);
    const upload = /^PUT \/copy\/uploads\/([^/]+)$/.exec(route);
    if (upload) return action('put', upload[1]);
    const download = /^GET \/copy\/downloads\/([^/]+)(\/status)?$/.exec(route);
    if (download) return action(download[2] ? 'receipt' : 'save', download[1]);
  } else if (kind === 'transaction') {
    const code = { 'POST /executions': 'run', 'POST /commit': 'commit', 'POST /rollback': 'rollback' }[route];
    if (code) return action(code);
  } else if (method === 'GET') {
    if (!tail) return action('view');
    if (kind === 'common' && tail === '/activity') return action('activity');
    const result = /^\/results\/([^/]+)(\/export\.csv)?$/.exec(tail);
    if (result) return action(result[2] ? 'export' : 'page', result[1]);
  }
}

function selector(path, method, body) {
  if (!path.startsWith('/api/v1/')) return;
  const { pathname, searchParams } = new URL(path, 'https://schemii.invalid');
  const key = pathname.slice('/api/v1/'.length);
  const intent = (purpose, resource, item) => ({ purpose, resource, item });
  const pinned = retained(key, method);
  if (pinned) return pinned;
  if (!['GET', 'POST', 'PUT', 'PATCH'].includes(method)) return;
  const reserve = /^schemii\/snapshot-workspaces\/([^/]+)\/reads$/.exec(key);
  if (reserve && method === 'POST') return intent('diagram.' + body?.operation, reserve[1]);
  const model = /^schemoo\/models\/([^/]+)(?:\/(layout|explore))?$/.exec(key);
  if (method === 'PATCH') {
    if (model && !model[2]) return intent('model.patch', model[1]);
    return;
  }
  if (method === 'PUT') {
    if (model) return intent('model.' + (model[2] || 'replace'), model[1]);
    const edit = /^schemer\/dashboards\/([^/]+)$/.exec(key);
    if (edit && body?.tiles?.length) return intent('dashboard.update', body.modelId, edit[1]);
    return;
  }
  if (method === 'POST' && key === 'schemer/dashboards' && body?.tiles?.length) {
    return intent('dashboard.create', body.modelId);
  }
  const read = method === 'GET';
  const pending = read && /^schemii\/ai\/chats\/([^/]+)\/(activity|proposals|operations|transient-responses)$/.exec(key);
  if (pending) return intent('assistant.schemii.' + pending[2], pending[1]);
  const chat = /^(schemii|schemoo|schemer)\/ai\/chats\/([^/]+)(?:\/(messages|continue|approval|explain|proposals\/([^/]+)\/executions))?$/.exec(key);
  if (chat) {
    const [, product, id, action, proposal] = chat;
    if (read !== !action) return;
    if (product === 'schemii') {
      if (proposal) return intent('assistant.schemii.execute', id, proposal);
      if (action === 'continue') return intent('assistant.schemii.continue', id);
      if (action === 'messages' && body?.workingSource) {
        const purpose = body.workingSource.review ? 'assistant.schemii.review' : 'assistant.schemii.messages';
        return intent(purpose, id, body.workingSource.connectionId);
      }
      return;
    }
    if (read) return intent('assistant.' + product + '.open', id);
    if (product === 'schemer' && action === 'explain') return intent('assistant.schemer.explain', id);
    if (action === 'messages') return intent('assistant.' + product + '.messages', id);
    if (action === 'approval') return intent('assistant.' + product + '.approval', id, body?.pendingId);
    return;
  }
  if (read && key === 'schemoo/catalog') {
    return intent('model.catalog', searchParams.get('connection_id'), searchParams.get('namespace'));
  }
  const measures = read && /^schemoo\/models\/([^/]+)\/measures(\/manifest)?$/.exec(key);
  if (measures) {
    const revision = searchParams.getAll('expected_revision').at(-1);
    return intent(measures[2] ? 'model.manifest' : 'model.measures', measures[1], revision);
  }
  const diagram = /^schemii\/snapshot-workspaces\/([^/]+)\/comparison$/.exec(key);
  if (read && diagram) return intent('diagram.compare', diagram[1]);
  const report = /^schemer\/dashboards\/([^/]+)\/(?:tiles\/([^/]+)\/)?(context|plan|parameter-values|executions(?:\/stream)?|export)$/.exec(key);
  if (report) {
    const [, dashboard, tile, action] = report;
    const code = action.startsWith('executions') ? 'run' : action === 'parameter-values' ? 'values' : action;
    if (read !== (code === 'context')) return;
    const drill = tile && body?.selection != null ? '.drill' : '';
    return intent(`${tile ? 'tile' : 'dashboard'}.${code}${drill}`, dashboard, tile && decodeURIComponent(tile));
  }
  if (read) return;
  const impact = /^schemer\/dashboards\/models\/([^/]+)\/impact$/.exec(key);
  if (impact) return intent('dashboard.impact', impact[1]);
  const query = { 'schemer/plan': 'plan', 'schemer/query': 'run', 'schemer/query/stream': 'stream', 'schemer/query/export': 'export' }[key];
  if (query) return intent('query.' + query, body?.modelId);
  const preview = /^schemoo\/models\/([^/]+)\/(plan|validate|executions|explain|parameter-values|domain-values|duplicate)$/.exec(key);
  if (preview) return intent('model.' + preview[2], preview[1]);
  if (key === 'schemoo/models') return intent('model.create', body?.connectionId);
  if (key === 'schemii/snapshot-workspaces') return intent('diagram.open', body?.connectionId);
  const test = /^admin\/schemii-connections\/([^/]+)\/test$/.exec(key);
  if (test) return intent('admin.test', test[1]);
  if (key === 'common/verify-grant') return intent('admin.grant', body?.id);
  if (key === 'admin/schemii-working-copies') return intent('admin.register', body?.writableId);
  if (key === 'admin/schemii-snapshots') {
    return intent('admin.register', body?.snapshotId || body?.resourceId, `${body?.backend || ''}:${body?.generation}`);
  }
}

export async function placement(path, method, body, reserve) {
  if (!enabled || path === '/api/v1/common/placements') return;
  const selection = selector(path, method, body);
  if (!selection) return;
  const receipt = await reserve(selection);
  if (receipt === null) return; // An ordinary balanced target.
  if (typeof receipt?.reservation !== 'string' || !/^[a-f0-9]{32}$/.test(receipt.reservation)) {
    throw new Error('No valid owner was selected. Refresh to reconnect.');
  }
  const upload = selection.purpose === 'retained.session.put' ? '/upload' : '';
  return `/api/v1/common/operations/${receipt.reservation}/dispatch${upload}`;
}
