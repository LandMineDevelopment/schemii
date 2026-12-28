// One same-origin dispatch for a complete report, preview or inspection.
// A selector has only the public IDs needed before accepting a live body.
let enabled = false;
export function observeRouting(response) {
  if (response.headers?.get?.('X-Schemii-Placement') === '1') enabled = true;
}

function selector(path, method, body) {
  if (!path.startsWith('/api/v1/') || !['GET', 'POST', 'PUT', 'PATCH'].includes(method)) return;
  const { pathname, searchParams } = new URL(path, 'https://schemii.invalid');
  const key = pathname.slice('/api/v1/'.length);
  const intent = (purpose, resource, item) => ({ purpose, resource, item });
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
  if (read && key === 'schemoo/catalog') {
    return intent('model.catalog', searchParams.get('connection_id'), searchParams.get('namespace'));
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
  return `/api/v1/common/operations/${receipt.reservation}/dispatch`;
}
