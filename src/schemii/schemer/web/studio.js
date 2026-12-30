import { createDashboardLibrary } from './dashboard-library.js';
import { bindDashboardEditor } from './dashboard-editor.js';
import { createDashboardViewer } from './dashboard-viewer.js';
import { summaryOf } from './dashboard-refresh.js';
import { freshTilePrompt } from './explain-snapshot.js';
import { lostAccess } from './result-cache.js';
import { element } from '#common/dom.js';
import { currentAccount, canAccessProduct, canAuthor } from '#common/accounts-session.js';
import { initializeUi } from '#common/ui.js';
import { installProductNavigation } from '#common/product-navigation.js';
import { createProductAssistant } from '#common/model-assistant.js';
import { parseTileLink } from '#model/dashboard-link.js';
import { reviewMetric } from './metric-handoff.js';

const $ = id => document.getElementById(id), API = '/api/v1/schemer/dashboards';
const session = new AbortController();
const message = text => { $('notice').textContent = text; };
let library = [], libraryRequest, author = false, modelAuthor = false, editor;

const sessionActions = { API, signal: session.signal, message, revoke };
const viewer = createDashboardViewer({
  ...sessionActions, renderAccess, changed, cleared,
  access: () => ({ author, modelAuthor }),
  bindEditor(report) {
    editor = bindDashboardEditor({ ...sessionActions, report, created, removed, canOpenModel: () => modelAuthor });
    return editor;
  },
});
const { openDashboard, clearView, retryMessage } = viewer;

function renderAccess() {
  const { permissions } = viewer;
  $('quick-start-button').dataset.quickStartAudience = author && modelAuthor ? 'author' : 'viewer';
  for (const id of ['create-dashboard', 'welcome-create']) $(id).hidden = !author || !modelAuthor;
  for (const id of ['rename-dashboard', 'duplicate-dashboard', 'delete-dashboard', 'add-tile', 'manage-dashboard-filters', 'update-dashboard-model', 'review-dashboard-model']) $(id).hidden = !permissions.edit;
  document.querySelector('.model-link').hidden = !modelAuthor;
  $('review-dashboard-model').target = '_blank';
  $('review-dashboard-model').rel = 'noopener';
  if (!author) {
    $('empty-dashboard').querySelector('small').textContent = 'YOUR REPORT LIBRARY';
    $('empty-dashboard').querySelector('h1').textContent = 'Reports shared with you';
    $('empty-dashboard').querySelector('p').textContent = 'Your administrator can assign reports through your roles. Shared dashboards will appear here when access is granted.';
  }
}

const assistant = createProductAssistant({
  trigger: $('ai-assistant-button'), getSubjectId: () => viewer.dashboard?.id || null,
  api: '/api/v1/schemer/ai', productLabel: 'Schemer', subjectLabel: 'dashboard',
  subjectKey: 'dashboardId', subjectQueryKey: 'dashboard_id', revisionKey: 'dashboardRevision',
  title: 'Dashboard assistant', emptyTitle: 'Explore this dashboard',
  emptyDescription: 'Choose “Explain displayed result” to share a sample without rerunning a tile. Use chat for a fresh query or a dashboard change.',
  examplePrompts: ['Explain this dashboard and its tiles.', 'Run a fresh query and explain the current results.', 'Suggest a useful new tile for this dashboard.'],
  explanation: {
    action: 'execute_tile', choices: () => viewer.displayedResults(), freshLabel: 'Refresh and ask',
    empty: 'No completed results are available. Apply any pending filters or refresh the dashboard, then try again.',
    denied(error) {
      if (error.status === 401 || lostAccess({ code: error.code })) revoke(error);
    },
  },
  resultOperations: ['execute_tile', 'drill_tile', 'parameter_values'],
  resultPrompt: ({ payload }) => payload.operation === 'parameter_values'
    ? `Look up current values for exposed filter ${payload.action?.args?.scopeId || 'this filter'} and explain the choices. The values may have changed since the earlier lookup.`
    : freshTilePrompt(payload.action?.args?.tileId),
  permissionScopeNote: 'Your dashboard access determines which actions appear here. Assistant settings cannot grant author, export, or drill rights.',
  getAvailableActions: actions => actions.filter(action => (viewer.permissions.edit || !action.mutates) && (viewer.permissions.export || !action.requiresExport) && (viewer.permissions.drill || !action.requiresDrill)).map(action => action.id),
  onSubjectChanged: async id => {
    if (id !== viewer.dashboard?.id) return;
    const origin = viewer.dashboard;
    const result = await readLibrary();
    if (!result) return 'The dashboard library could not be refreshed.';
    if (viewer.dashboard !== origin || session.signal.aborted) return;
    if (viewer.dirty || viewer.saving) return 'The saved dashboard changed. Your current filter choices are preserved. Apply or discard them before reloading.';
    if (library.some(item => item.id === id)) {
      await openDashboard(id);
      return 'Dashboard refreshed with the assistant’s saved changes.';
    }
    clearView();
    if (library.length) await openDashboard(library[0].id);
    else { $('empty-dashboard').hidden = false; history.replaceState(null, '', '/schemer'); }
    return 'The saved dashboard was deleted. Choose another dashboard to continue.';
  },
});

function cleared() {
  const trigger = $('ai-assistant-button');
  if (trigger.getAttribute('aria-expanded') === 'true') trigger.click();
  trigger.disabled = true;
  void assistant.subjectChanged();
  document.querySelector('.model-ai-messages')?.replaceChildren();
}
function changed(next, opened = false) {
  if (opened) {
    $('ai-assistant-button').disabled = false;
    void assistant.subjectChanged();
  }
  const index = library.findIndex(item => item.id === next.id);
  if (index !== -1) library[index] = summaryOf(next);
  else if (opened) library.push(summaryOf(next));
  renderLibrary();
}
function created(saved, onOpen) {
  if (libraryRequest) void readLibrary();
  library.push(summaryOf(saved));
  renderLibrary(saved.id);
  return openDashboard(saved.id, false, { savedName: saved.name, onOpen });
}
async function removed(item) {
  clearView();
  library = library.filter(d => d.id !== item.id);
  renderLibrary();
  if (library.length) await openDashboard(library[0].id);
  else { $('empty-dashboard').hidden = false; history.replaceState(null, '', '/schemer'); }
}

const updateLibrary = createDashboardLibrary($('dashboard-list'), id => {
  if (!viewer.saving && viewer.checkLeave()) void openDashboard(id);
}, session.signal);
function renderLibrary(selected = viewer.dashboard?.id) {
  updateLibrary(library, selected, author, viewer.busy);
}
function revoke(error, id = viewer.dashboard?.id) {
  const expired = error.status === 401 || ['session_expired', 'authentication_required'].includes(error.code);
  // A list read started before a denial cannot reintroduce the old name.
  if (libraryRequest) libraryRequest.revokedId = id;
  if (expired) {
    libraryRequest?.abort();
    $('library-notice').replaceChildren();
  }
  clearView();
  library = expired ? [] : library.filter(item => item.id !== id);
  if (expired) { author = modelAuthor = false; session.abort(); }
  renderAccess(); renderLibrary();
  $('empty-dashboard').hidden = true;
  if (expired) {
    message('Your session expired. Sign in again to view reports.');
    $('notice').append(element('a', { className: 'ui-button', text: 'Sign in', attrs: { href: '/login' } }));
  } else if (id && ['report_source_mismatch', 'report_connection_changed', 'model_source_changed'].includes(error.code)) {
    retryMessage('Report access or its data source changed. Reload to continue.', () => openDashboard(id));
  } else if (error.code === 'report_access_ambiguous') message(error.message);
  else retryMessage('This dashboard is unavailable. Ask your administrator to check your access.', () => {
    message('');
    void readLibrary(true);
  }, $('notice'), 'Refresh library');
}

function endSession() {
  session.abort(); libraryRequest?.abort();
  $('library-notice').replaceChildren();
  clearView(); library = []; author = modelAuthor = false;
  $('dashboard-list').replaceChildren(); message(''); renderAccess();
}
window.addEventListener('schemii:sessionchange', endSession, { signal: session.signal });
window.addEventListener('schemii:logout', endSession, { signal: session.signal });
// accounts-session reloads persisted pages on restore. Retire the report
// before it can paint with the previous session's grants.
window.addEventListener('pagehide', endSession, { signal: session.signal });
initializeUi(); installProductNavigation($('product-navigation'), { activeProduct: 'schemer' });
async function readLibrary(selectFirst = false) {
  libraryRequest?.abort();
  const controller = libraryRequest = new AbortController(), host = $('library-notice');
  host.textContent = 'Loading dashboards…';
  try {
    const result = await viewer.reportRead(API + '?summary=true', { signal: controller.signal });
    if (controller.signal.aborted || session.signal.aborted) return;
    host.replaceChildren();
    library = result.dashboards.filter(item => item.id !== controller.revokedId);
    renderLibrary(viewer.dashboard?.id ?? viewer.opening);
    if (!selectFirst || viewer.dashboard || viewer.opening) return result;
    if (library.length) void openDashboard(library[0].id);
    else $('empty-dashboard').hidden = false;
    return result;
  } catch (error) {
    if (controller.signal.aborted || session.signal.aborted) return;
    if (error.status === 401) { revoke(error); return; }
    retryMessage(error.busy ? 'Dashboard library is busy.' : 'Could not load dashboards.', () => readLibrary(selectFirst), host);
  } finally { if (libraryRequest === controller) libraryRequest = null; }
}
async function startFromExplore(account, hash) {
  // Consume this request once. A reload or a library navigation must never
  // replay it or pick the first dashboard as a fallback.
  const ambiguous = location.search;
  history.replaceState(null, '', '/schemer');
  void readLibrary();
  let choice;
  try {
    const link = parseTileLink(ambiguous ? '' : hash);
    choice = await reviewMetric(link, account, session.signal);
  } catch (error) { message(error.message); return; }
  if (session.signal.aborted) return;
  if (!choice) return message('Tile setup canceled. Your Explore draft stays in Schemoo.');
  if (viewer.dashboard || viewer.opening || viewer.dirty || viewer.saving || document.querySelector('dialog[open]')) {
    return message('Finish your current changes, then start again from Explore.');
  }
  if (!choice.dashboardId) return editor.createWithMetric(choice);
  await openDashboard(choice.dashboardId, false, { onOpen: () => editor.startMetric(choice) });
}

// Following a fragment in an already open tab must not replace its draft.
window.addEventListener('hashchange', () => {
  if (!location.hash.startsWith('#tile')) return;
  history.replaceState(null, '', location.pathname + location.search);
  message('Open the tile link in a new tab to keep your current dashboard changes.');
}, { signal: session.signal });

async function initialize() {
  try {
    const account = await currentAccount();
    if (session.signal.aborted) return;
    author = canAuthor(account); modelAuthor = canAccessProduct(account, 'schemoo'); renderAccess();
    if (location.hash.startsWith('#tile')) {
      await startFromExplore(account, location.hash);
      return;
    }
    const selected = new URLSearchParams(location.search).get('dashboard');
    // A deep link is authoritative. Its paired read need not wait for the list.
    if (selected) void openDashboard(selected);
    await readLibrary(!selected);
  } catch (error) {
    if (session.signal.aborted) return;
    if (lostAccess(error)) revoke(error);
    else retryMessage(error.message, () => location.reload(), $('notice'), 'Reload page');
  }
}
void initialize();
