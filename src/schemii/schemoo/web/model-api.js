import { requestJson } from "#common/http.js";
import { readExecution } from "#common/query-execution.js";
import { changedParts, splitDraft } from "./model-state.js";

const API = "/api/v1/schemoo";
const TIMEOUT = 900_000;
const consoleId = `con_${crypto.randomUUID().replaceAll("-", "")}`;
const modelPath = id => `${API}/models/${encodeURIComponent(id)}`;

export async function fetchModel(id) {
  const model = await requestJson(modelPath(id));
  const search = new URLSearchParams({ connection_id: model.connectionId, namespace: model.namespace });
  const catalog = await requestJson(`${API}/catalog?${search}`, { timeoutMs: TIMEOUT });
  return { model, catalog };
}

export function validateModel(model, draft) {
  const { definition, explore } = splitDraft(draft);
  return requestJson(`${modelPath(model.id)}/validate`, {
    method: "POST", body: { expectedRevision: model.revision, definition, explore }, timeoutMs: TIMEOUT,
  });
}

// Capture all three revisions before the first write. A definition response
// must never authorize overwriting another tab's layout or preview.
export async function persistModel({ model, draft, catalog, name, initialLayout, onSaved }) {
  const parts = splitDraft(draft);
  const changes = changedParts(model, draft, name, initialLayout);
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
    onSaved(next);
  }
  if (changes.definition || model.catalogFingerprint !== catalog.fingerprint) {
    await write("", "revision", { name, definition: parts.definition, catalogFingerprint: catalog.fingerprint });
  }
  if (changes.layout) await write("/layout", "layoutRevision", { layout: parts.layout });
  if (changes.explore) await write("/explore", "exploreRevision", { explore: parts.explore });
}

export async function executePreview({ model, draft, name }, analyze, options) {
  if (changedParts(model, draft, name).definition) {
    throw new Error("Save model changes before running. Preview executes the saved server model.");
  }
  const action = analyze === null ? "executions" : "explain";
  const response = await requestJson(`${modelPath(model.id)}/${action}`, {
    method: "POST", timeoutMs: TIMEOUT,
    body: { expectedRevision: model.revision, explore: splitDraft(draft).explore, consoleId, ...(analyze === null ? {} : { analyze }) },
  });
  options.onReceipt();
  return readExecution(response, options);
}

export async function domainOptions({ model, draft, name }, context) {
  const authoring = !!context.draft;
  if (!authoring && changedParts(model, draft, name).definition) throw new Error("Save model changes before browsing its configured values.");
  const domain = context.domain || context.input?.domain;
  const target = authoring ? "domain-values" : "parameter-values";
  const binding = authoring ? { definition: splitDraft(context.draft).definition, domain } : { scopeId: context.scope.id, alternativeId: context.alternative.id, parameterId: context.input.id };
  const response = await requestJson(`${modelPath(model.id)}/${target}`, { method: "POST", body: { expectedRevision: model.revision, ...binding, search: context.search, consoleId } });
  const result = await readExecution(response);
  const hasLabel = domain?.labelColumn && domain.labelColumn !== domain.column;
  return result.rows.filter(row => row[0] !== null).map(row => ({ value: row[0], label: String(hasLabel ? row[1] ?? row[0] : row[0]), description: hasLabel ? String(row[0]) : "" }));
}
