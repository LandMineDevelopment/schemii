import { canAuthor, currentAccount } from '#common/accounts-session.js';
import { element } from '#common/dom.js';
import { requestJson } from '#common/http.js';
import { getSavedModel } from '#model/model-api.js';
import { fieldLabel, resolveField } from '#model/model-columns.js';
import { exposedFields } from '#model/model-state.js';
import { disposeSelects, modelSelect } from '#model/select.js';
import { dimensionLimit, fieldKey, newTile, savedMeasure } from './dashboard-state.js';

const denied = 'Starting a tile requires author access to both Schemoo and Schemer.';
const unavailable = 'A selected field is unavailable. Review the grouping in Explore and start again.';

export function checkAuthor(account, ownerId) {
  if (!ownerId || account.user?.id !== ownerId || !canAuthor(account, 'schemoo') || !canAuthor(account)) {
    throw Object.assign(new Error(denied), { status: 403 });
  }
}

// Resolve against the saved model for review, and again against the authorized
// dashboard context. Neither the URL nor the review supplies a tile document.
export function metricTile(link, model, catalog) {
  if (model?.id !== link.modelId) throw new Error('This tile belongs to a different model.');
  if (model.revision !== link.measure.modelRevision) {
    throw new Error(`Explore used model v${link.measure.modelRevision}. The saved model is now v${model.revision}. Reopen the model and select the measure again.`);
  }
  const measure = savedMeasure(link, model);
  if (!measure) throw new Error('This saved measure is hidden or unavailable. Choose another in Explore.');
  if (link.groups.length > dimensionLimit(measure)) throw new Error(unavailable);
  const dimensions = link.groups.map(index => {
    const field = measure.dimensions[index];
    if (!field) throw new Error(unavailable);
    return { table: field.table, column: field.column, aggregate: 'none' };
  });
  if (catalog) {
    const exposed = new Set(exposedFields(model.definition, catalog).map(fieldKey));
    const inputs = (measure.components || [measure]).map(item => item.input);
    for (const field of [...inputs, ...dimensions]) {
      if (!exposed.has(fieldKey(field)) || !resolveField(model.definition, catalog, field).column) throw new Error(unavailable);
    }
  }
  return { ...newTile(), title: measure.label, kind: dimensions.length ? 'aggregate' : 'kpi',
    dimensions, measure: { ...link.measure } };
}

export function modelLink(id) {
  return element('a', { className: 'ui-button compact', text: 'Open saved model ↗', attrs: {
    href: `/schemoo?model=${encodeURIComponent(id)}`, target: '_blank', rel: 'noopener',
    'aria-label': 'Open saved model in Schemoo (new tab)',
  } });
}

export function reviewMetric(link, account, signal) {
  const ownerId = account.user?.id;
  checkAuthor(account, ownerId);
  const title = 'Use in dashboard';
  const dialog = element('dialog', { className: 'ui-dialog dashboard-dialog', attrs: { 'aria-label': title } });
  const status = element('p', { text: 'Checking the saved model…', attrs: { role: 'status' } });
  const body = element('div', { className: 'dialog-form' }, [status]);
  const cancel = element('button', { type: 'button', className: 'ui-button', text: 'Cancel' });
  const actions = element('footer', { className: 'ui-dialog__actions' }, [cancel]);
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: title })]), body, actions);

  return new Promise(resolve => {
    const loading = new AbortController();
    let choice;
    function close() { dialog.close(); }
    cancel.onclick = close;
    signal.addEventListener('abort', close, { once: true });
    dialog.onclose = () => {
      signal.removeEventListener('abort', close);
      loading.abort();
      disposeSelects(dialog);
      dialog.remove();
      resolve(choice);
    };
    function showError(error) {
      if (!dialog.open) return;
      disposeSelects(body);
      body.inert = false;
      status.textContent = error.status === 404
        ? 'The model is unavailable or your access changed. Return to Explore.' : error.message;
      body.replaceChildren(status);
      actions.replaceChildren(cancel);
      if (error.retryable || error.status === 0 || error.status >= 500) {
        const retry = element('button', { type: 'button', className: 'ui-button', text: 'Retry' });
        retry.onclick = () => { actions.replaceChildren(cancel); void load(); };
        actions.append(retry);
      } else if (!error.status) actions.append(modelLink(link.modelId));
      cancel.focus();
    }
    async function load() {
      status.textContent = 'Checking the saved model…';
      try {
        const [model, { dashboards }] = await Promise.all([
          getSavedModel(link.modelId, loading.signal),
          requestJson(`/api/v1/schemoo/models/${link.modelId}/dependencies`, { signal: loading.signal }),
        ]);
        if (!dialog.open) return;
        const tile = metricTile(link, model);
        const groups = tile.dimensions.map(field => fieldLabel(model.definition, { tables: [] }, field));
        const summary = element('div', { className: 'stack' }, [
          element('strong', { text: `${model.name} · v${model.revision}` }),
          element('h2', { text: tile.title }),
          element('p', { text: groups.length ? `Group by · ${groups.join(', ')}` : 'KPI · One value across all matching rows' }),
        ]);
        summary.style.overflowWrap = 'anywhere';
        body.replaceChildren(summary, element('p', { className: 'hint',
          text: 'Explore filters stay in Schemoo. Dashboard and required measure filters apply. Review the tile before saving.' }));
        const create = element('button', { type: 'button', className: 'ui-button', text: 'New dashboard' });
        const start = element('button', { type: 'button', className: 'ui-button primary', text: 'Start tile' });
        // Dependencies are owner-scoped. The normal library also contains shared reports.
        let selected = dashboards.length === 1 ? dashboards[0].id : null;
        if (dashboards.length) {
          const names = dashboards.map(item => item.name);
          const choices = dashboards.map(({ id, name }) => [id,
            names.indexOf(name) === names.lastIndexOf(name) ? name : `${name} · ${id}`]);
          body.append(element('label', { className: 'stack' }, ['Your dashboard',
            modelSelect('Your dashboard', choices, selected, id => { selected = id; start.disabled = false; })]));
          start.disabled = !selected;
          actions.append(create, start);
        } else {
          body.append(element('p', { className: 'hint', text: 'You have no dashboards for this model yet.' }));
          create.classList.add('primary');
          actions.append(create);
        }
        async function proceed(dashboardId) {
          body.inert = true;
          create.disabled = start.disabled = true;
          status.textContent = 'Checking author access…';
          actions.prepend(status);
          try {
            checkAuthor(await currentAccount(), ownerId);
            if (!dialog.open) return;
            choice = { link, ownerId, dashboardId, modelName: model.name };
            close();
          } catch (error) { showError(error); }
        }
        create.onclick = () => proceed(null);
        start.onclick = () => proceed(selected);
      } catch (error) { showError(error); }
    }
    document.body.append(dialog);
    dialog.showModal();
    void load();
  });
}
