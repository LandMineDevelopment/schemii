import { requestJson } from "#common/http.js";
import { matchesCatalog, sourceLabel } from "./model-source.js";
import { MAX_PLAN_NODES } from "#common/query-plan.js";
import { queryJson } from "#common/query-control.js";
import { readExecution } from "#common/query-execution.js";
import { previewOutputs } from "./preview-state.js";
import { draftDefinition, draftLayout, draftExplore, sameDocument } from "./model-state.js";

const API = "/api/v1/schemoo";
const TIMEOUT = 900_000;
const newConsoleId = () => `con_${crypto.randomUUID().replaceAll("-", "")}`;
const consoleId = newConsoleId();
const modelPath = id => `${API}/models/${encodeURIComponent(id)}`;

export const getSavedModel = (id, signal) => requestJson(modelPath(id), { signal });

export function modelImpact({ id, revision }, definition, signal) {
  return requestJson(`/api/v1/schemer/dashboards/models/${encodeURIComponent(id)}/impact`, {
    method: "POST", signal, body: { expectedRevision: revision, definition },
  });
}

function fetchCatalog({ connectionId, namespace }, signal) {
  const search = new URLSearchParams({ connection_id: connectionId, namespace });
  return requestJson(`${API}/catalog?${search}`, { timeoutMs: TIMEOUT, signal });
}

function previewAccess(description, catalog) {
  const actions = description?.actions;
  const canExplain = matchesCatalog(description, catalog) && Array.isArray(actions) && actions.includes("model_read") && actions.includes("explain");
  return { canExplain, canAnalyze: canExplain && description.canAnalyze === true };
}

// Library opens already have the product description. Deep links and reloads
// need a fresh one. The saved model never stores permissions.
export async function fetchModel(id, { source, created, inspected, signal, description } = {}) {
  const fresh = created?.id === id && created.definition ? created : null;
  const hint = fresh || (source?.id === id && source.connectionId && source.namespace ? source : null);
  // Only the create POST verifies the inspection token and fingerprint together.
  // Copies, later opens and reloads must always inspect the current source.
  const verified = fresh && inspected?.sourceToken && fresh.catalogFingerprint
    && inspected.fingerprint === fresh.catalogFingerprint && inspected.namespace === fresh.namespace
    && inspected.database === fresh.database && inspected.connectionId === fresh.connectionId
    && matchesCatalog(description, inspected);
  const [model, pending, discovery] = await Promise.all([
    fresh || getSavedModel(id, signal),
    verified ? inspected : hint && fetchCatalog(hint, signal),
    description === undefined && requestJson("/api/v1/connections/discovery?product=schemoo", { signal })
      .catch(error => {
        if (signal?.aborted || error.status === 401) throw error;
        return null;
      }),
  ]);
  const matches = hint && hint.connectionId === model.connectionId && hint.namespace === model.namespace;
  const catalog = matches ? pending : await fetchCatalog(model, signal);
  const choice = description ?? discovery?.connections?.find(item => item.profile.id === model.connectionId);
  const sourceInfo = matchesCatalog(choice, catalog) ? choice : null;
  const sourceName = sourceLabel(sourceInfo, catalog);
  const notice = sourceInfo && sourceInfo.mode !== "server"
    ? `${sourceName} · Model saves never change the file.`
    : catalog.notice + (discovery === null ? " Plan access unavailable. Reload to check again." : "");
  return { model, catalog: { ...catalog, sourceName, notice, previewAccess: previewAccess(choice, catalog) } };
}

export function validateModel(model, draft, signal) {
  return requestJson(`${modelPath(model.id)}/validate`, {
    method: "POST", signal, timeoutMs: TIMEOUT,
    body: { expectedRevision: model.revision, ...(draft.measure ? {} : { definition: draftDefinition(draft) }), explore: draftExplore(draft) },
  });
}

// Capture all three revisions before the first write. A definition response
// must never authorize overwriting another tab's layout or preview.
export async function persistModel({ model, draft, catalog, name, changes, onSaved }) {
  const legacyRefresh = model.definition.sourceContract?.scope !== "model" && model.catalogFingerprint !== catalog.fingerprint;
  const definition = changes.definition || legacyRefresh ? draftDefinition(draft) : null;
  const layout = changes.layout && draftLayout(draft);
  const explore = changes.explore && draftExplore(draft, model.explore);
  const expected = { revision: model.revision, layoutRevision: model.layoutRevision, exploreRevision: model.exploreRevision };
  async function write(suffix, revision, payload) {
    const next = await requestJson(modelPath(model.id) + suffix, {
      method: "PUT", body: { expectedRevision: expected[revision], ...payload },
    });
    for (const key of Object.keys(expected)) {
      if (key !== revision && next[key] !== expected[key]) {
        const error = new Error("Another tab changed this model while saving. Some requested changes may already be saved. Reload to review the current model.");
        error.status = 409;
        throw error;
      }
    }
    expected[revision] = next[revision];
    onSaved(next, revision);
  }
  if (definition) {
    await write("", "revision", { name, definition, catalogFingerprint: catalog.fingerprint });
  }
  if (layout) await write("/layout", "layoutRevision", { layout });
  // A definition save advances the measure revision. Retain the old choices
  // locally until the author explicitly selects the current definition.
  if (explore?.measure && (expected.revision !== model.revision || previewOutputs(draft, model).issue)) return explore;
  if (explore) await write("/explore", "exploreRevision", { explore });
}

export async function executePreview({ model, draft, name }, analyze, options) {
  if (name !== model.name || !sameDocument(draftDefinition(draft), model.definition)) {
    throw new Error("Save model changes before running. Preview executes the saved server model.");
  }
  const { issue } = previewOutputs(draft, model);
  if (issue) throw new Error(issue);
  const action = analyze === null ? "executions" : "explain";
  const response = await queryJson(`${modelPath(model.id)}/${action}`, {
    method: "POST", signal: options.signal, timeoutMs: TIMEOUT,
    body: { expectedRevision: model.revision, explore: draftExplore(draft), consoleId, ...(analyze === null ? {} : { analyze }) },
  });
  options.onReceipt();
  return readExecution(response, analyze === null ? options : { ...options, maximumRows: MAX_PLAN_NODES });
}

// The shared selector aborts this task on input, close, hide and destruction.
// Always consume the POST receipt: aborting it could orphan a reserved query.
export function domainOptions(state, context) {
  const controller = new AbortController();
  const task = loadDomain(state, context, controller.signal);
  task.abort = () => controller.abort();
  return task;
}

async function loadDomain({ model, draft, name }, context, signal) {
  const authoring = !!context.draft;
  if (!authoring && (name !== model.name || !sameDocument(draftDefinition(draft), model.definition))) throw new Error("Save model changes before browsing its configured values.");
  const domain = context.domain || context.input?.domain;
  const target = authoring ? "domain-values" : "parameter-values";
  const binding = authoring ? { definition: draftDefinition(context.draft), domain } : { scopeId: context.scope.id, alternativeId: context.alternative.id, parameterId: context.input.id };
  const response = await queryJson(`${modelPath(model.id)}/${target}`, { method: "POST", signal, body: { expectedRevision: model.revision, ...binding, search: context.search, consoleId: newConsoleId() } });
  const result = await readExecution(response, { signal });
  if (result.cleanupWarning) throw new Error(result.cleanupWarning);
  const hasLabel = domain?.labelColumn && domain.labelColumn !== domain.column;
  return result.rows.filter(row => row[0] !== null).map(row => ({ value: row[0], label: String(hasLabel ? row[1] ?? row[0] : row[0]), description: hasLabel ? String(row[0]) : "" }));
}
