import { ApiError, DEFAULT_REQUEST_TIMEOUT_MS, requestJson } from "#common/http.js";
import { QueryControl, transferRequest } from "#common/query-control.js";
import { validDiagramProfile } from "./workspace-state.js";

const API_ROOT = "/api/v1";
const SNAPSHOT_ROOT = `${API_ROOT}/schemii/snapshot-workspaces`;
const CONSOLE_REQUEST_TIMEOUT_MS = 900_000;

const WORKING_ROOT = `${API_ROOT}/schemii/working-copies`;
function workingRequest(action, { id, revision, actorId }, body, signal) {
  return requestJson(`${WORKING_ROOT}/${encodeURIComponent(id)}/${action}`, {
    method: "POST", body: { actorId, revision, ...body }, signal,
  });
}

export const workingApi = Object.freeze({
  catalog: (copy, signal) => workingRequest("catalog", copy, {}, signal),
  browse: (copy, body, signal) => workingRequest("browse", copy, body, signal),
  row: (copy, body, signal) => workingRequest("row", copy, body, signal),
  save: (copy, body, signal) => workingRequest("save", copy, body, signal),
  status: (copy, operationId, signal) => workingRequest("status", copy, { operationId }, signal),
});

function reviewRequest(id, action, body, signal) {
  return requestJson(`${API_ROOT}/schemii/working-reviews/${encodeURIComponent(id)}/${action}`, { method: "POST", body, signal });
}

export const workingReviewApi = Object.freeze({
  preview: (id, body, signal) => requestJson(`${SNAPSHOT_ROOT}/${encodeURIComponent(id)}/working/review`, {
    method: "POST", body, signal,
  }),
  apply: (id, body, signal) => reviewRequest(id, "apply", body, signal),
  status(id, { actorId, workspaceId, attempt }, signal) {
    const [chatId, proposalId] = attempt?.split("/") ?? [];
    const approval = attempt ? { chatId, proposalId, workspaceId } : undefined;
    return reviewRequest(id, "status", { actorId, approval }, signal);
  },
});

const snapshotDesignRoot = id => `${SNAPSHOT_ROOT}/${encodeURIComponent(id)}/design`;

// Personal SQLite designs share the saved diagram's revision and access checks.
export const snapshotApi = Object.freeze({
  async list(options, sources = discoverConnections(options).catch(() => null)) {
    // Saved diagrams have their own grants and remain usable when live discovery fails.
    const [{ workspaces }, discovery] = await Promise.all([
      requestJson(`${SNAPSHOT_ROOT}?savedOnly=true`, options), sources,
    ]);
    return { workspaces, actorId: discovery?.actorId, profiles: discovery?.diagrams ?? [], discoveryFailed: !discovery };
  },
  inspect: (body, options) => requestJson(SNAPSHOT_ROOT, { ...options, method: "POST", body }),
  open: (id, options) => requestJson(`${SNAPSHOT_ROOT}/${encodeURIComponent(id)}`, options),
  compare: (id, options) => requestJson(`${SNAPSHOT_ROOT}/${encodeURIComponent(id)}/comparison`, options),
  saveLayout: (id, body, options) => requestJson(`${SNAPSHOT_ROOT}/${encodeURIComponent(id)}/layout`, { ...options, method: "PUT", body }),
  design: (id, options) => requestJson(snapshotDesignRoot(id), options),
  review: (id, revision, options) => requestJson(`${snapshotDesignRoot(id)}/review?expectedRevision=${revision}`, options),
  saveDesign: (id, body, options) => requestJson(snapshotDesignRoot(id), { ...options, method: "PUT", body }),
  async exportDesign(id, revision, format, { signal }) {
    if (format !== "json" && format !== "sql") throw new TypeError("Unknown design format");
    const type = `application/${format}`;
    const path = `${snapshotDesignRoot(id)}/export.${format}?expectedRevision=${encodeURIComponent(revision)}`;
    const response = await fetch(path, {
      credentials: "same-origin", cache: "no-store", headers: { Accept: type },
      signal: AbortSignal.any([signal, AbortSignal.timeout(DEFAULT_REQUEST_TIMEOUT_MS)]),
    });
    const media = response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
    const disposition = response.headers.get("Content-Disposition") || "";
    if (response.status !== 200 || media !== type || !/^attachment(?:;|$)/i.test(disposition)) {
      const body = !response.ok && media === "application/json" ? await response.json().catch(() => null) : null;
      throw new ApiError("Could not download the design", {
        status: response.status, code: body?.error?.code, details: body?.error?.details,
      });
    }
    return response.blob();
  },
  remove: (id, revision, options) => requestJson(`${SNAPSHOT_ROOT}/${encodeURIComponent(id)}?expectedRevision=${encodeURIComponent(revision)}`, { ...options, method: "DELETE" }),
});

const readsRoot = id => `${SNAPSHOT_ROOT}/${encodeURIComponent(id)}/reads`;
const readPath = (id, readId) => `${readsRoot(id)}/${encodeURIComponent(readId)}`;
export const SNAPSHOT_PAGE_SIZE = 50;

const readControl = new WeakMap();
async function withRead(signal, run) {
  const control = new QueryControl();
  readControl.set(signal, control);
  const detach = control.listen(signal);
  try { return await run(control); }
  catch (error) {
    if (error.code === "request_timeout" || error.name === "TimeoutError") void control.stop();
    throw error;
  } finally { detach(); }
}

export const snapshotReadApi = Object.freeze({
  stop: signal => readControl.get(signal)?.stop(),
  reserve: (id, operation, fingerprint, signal) => withRead(signal, control => requestJson(readsRoot(id), {
    method: "POST", body: { operation, fingerprint }, signal, control,
  })),
  run: (id, readId, body, signal) => withRead(signal, control => requestJson(`${readPath(id, readId)}/run`, { method: "POST", body, signal, control })),
  page: (id, readId, offset, signal) => withRead(signal, control => requestJson(
    `${readPath(id, readId)}?offset=${offset}&limit=${SNAPSHOT_PAGE_SIZE}`, { signal, control },
  )),
  async csv(id, readId, signal) {
    return withRead(signal, async control => {
      const { url, method, headers } = await transferRequest(`${readPath(id, readId)}/export.csv`, "GET", control, signal);
      const response = await fetch(url, {
        method, credentials: "same-origin", cache: "no-store", headers: { ...headers, Accept: "text/csv" },
        signal: AbortSignal.any([signal, AbortSignal.timeout(DEFAULT_REQUEST_TIMEOUT_MS)]),
      });
      const type = response.headers.get("Content-Type") || "";
      if (response.status !== 200 || !response.body || !/^text\/csv(?:;|$)/i.test(type)) {
        const error = !response.ok && type.startsWith("application/json")
          ? await response.json().catch(() => null) : null;
        throw new ApiError("Could not export snapshot rows", { status: response.status, code: error?.error?.code });
      }
      const chunks = [];
      let size = 0;
      for await (const chunk of response.body) {
        size += chunk.byteLength;
        if (size > 4 * 1024 * 1024) throw new ApiError("CSV exceeds the export limit", { status: 422 });
        chunks.push(chunk);
      }
      if (!size) throw new ApiError("Empty CSV response");
      return new Blob(chunks, { type });
    });
  },
  // Retirement releases the handle. Only a control receipt proves Stop.
  retire: (id, readId) => requestJson(readPath(id, readId), { method: "DELETE", keepalive: true }),
});

const consoleRequest = (path, options = {}) => (
  requestJson(path, { timeoutMs: CONSOLE_REQUEST_TIMEOUT_MS, ...options })
);

function publicConnection(value) {
  return {
    id: value.id,
    ownership: value.ownership,
    ownerId: value.ownerId,
    revision: value.revision,
    name: value.name,
    host: value.host,
    port: value.port,
    database: value.database,
    username: value.username,
    sslMode: value.sslMode,
    connectTimeout: value.connectTimeout,
    credentialStored: value.credentialStored,
    createdAt: value.createdAt,
    updatedAt: value.updatedAt,
  };
}

export async function discoverConnections(options) {
  const { actorId, connections } = await requestJson(`${API_ROOT}/connections/discovery?product=schemii`, options);
  const servers = [], diagrams = [], working = [];
  for (const { profile, database, namespace, mode, available, actions, generation, canReview, canCheckOutcome } of connections) {
    if (typeof profile?.id !== "string" || !database || !Array.isArray(actions)) continue;
    const { id, name, revision, backend } = profile;
    const permits = action => available === true && actions.includes(action);
    if (mode === "server" && backend === "postgresql" && id.startsWith("pg_") && profile.database === database) {
      servers.push({ ...publicConnection(profile), canTest: permits("test_connection"),
        canInspect: permits("inspect_catalog") && permits("list_namespaces") });
      continue;
    }
    const file = { id, name, revision, backend, database, namespace, mode, generation };
    if (!validDiagramProfile(file)) continue;
    // Legacy profiles carry the stable database under their original wire names.
    if ([profile.database, profile.snapshotId, profile.writableId, profile.resourceId]
      .some(reference => reference !== undefined && reference !== database)) continue;
    const writable = mode === "read_write";
    if (permits("inspect_catalog")) diagrams.push({ ...file, canReview: writable && canReview === true,
      canPlan: writable && canReview === true && permits("migration_review"),
      canRebuild: writable && canReview === true && permits("migration_review") && permits("migration_apply"),
      canAskAboutSchema: writable && permits("ai_read"),
      canImport: writable && permits("bulk_import"),
      canQuery: !writable && permits("console_read"), canBrowse: !writable && permits("browse_rows"),
      canExplain: !writable && permits("console_read") && permits("explain"),
      canExport: !writable && permits("csv_export") });
    if (writable && typeof actorId === "string" && actorId) {
      const canBrowse = permits("inspect_catalog") && permits("browse_rows");
      if (canBrowse || canCheckOutcome === true) working.push({ ...file, actorId, canBrowse,
        allowRowUpdates: canBrowse && permits("update_row"), canCheckOutcome: canCheckOutcome === true });
    }
  }
  return { actorId, servers, diagrams, working };
}

export const api = Object.freeze({
  async listRawSessions(workspaceId, options) {
    const root = `${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions`;
    const list = await requestJson(root, options);
    if (!list.sessionIds) return list;
    const rows = await Promise.all(list.sessionIds.map(async id => {
      try { return await requestJson(`${root}/${encodeURIComponent(id)}`, options); }
      catch (error) {
        if (options?.signal?.aborted || !(error instanceof ApiError) || [401, 403].includes(error.status)) throw error;
        return null;
      }
    }));
    const sessions = rows.filter(Boolean);
    return { sessions, unavailable: rows.length - sessions.length };
  },
  createRawSession: (workspaceId, body) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions`, { method: "POST", body }),
  getRawSession: (workspaceId, id, options) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(id)}`, options),
  closeRawSession: (workspaceId, id) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }),
  runRawSql: (workspaceId, id, sql, commitMode = "manual", expectedRevision, control) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(id)}/executions`, { method: "POST", control, body: { sql, commitMode, expectedRevision } }),
  explainRawSql: (workspaceId, id, sql, analyze, commitMode = "manual", control) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(id)}/explain`, { method: "POST", control, body: { sql, analyze, commitMode } }),
  getRawExecution: (workspaceId, sessionId, id, options) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(sessionId)}/executions/${encodeURIComponent(id)}`, options),
  getRawActivity: (workspaceId, id, options) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(id)}/activity`, { ...options, timeoutMs: 10000 }),
  cancelRawSession: (workspaceId, id, executionId) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(id)}/cancel`, { method: "POST", body: { executionId } }),
  session: options => requestJson(`${API_ROOT}/session`, options),
  readiness: options => requestJson(`${API_ROOT}/readiness`, options),
  discoverConnections,
  async createConnection(body, options = {}) {
    return publicConnection(await requestJson(`${API_ROOT}/connections`, { ...options, method: "POST", body }));
  },
  async updateConnection(id, body, options = {}) {
    return publicConnection(await requestJson(`${API_ROOT}/connections/${encodeURIComponent(id)}`, { ...options, method: "PATCH", body }));
  },
  testConnection: (id, options = {}) => requestJson(`${API_ROOT}/connections/${encodeURIComponent(id)}/test?product=schemii`, { ...options, method: "POST" }),
  listConnectionNamespaces: (id, options = {}) => requestJson(`${API_ROOT}/connections/${encodeURIComponent(id)}/namespaces?product=schemii`, options),
  getConnectionDeletionImpact: (id, options) => requestJson(`${API_ROOT}/connections/${encodeURIComponent(id)}/deletion-impact`, options),
  deleteConnection: (id, expectedRevision, options = {}) => requestJson(`${API_ROOT}/connections/${encodeURIComponent(id)}?expectedRevision=${encodeURIComponent(expectedRevision)}`, { ...options, method: "DELETE" }),
  async listWorkspaces(options) {
    const response = await requestJson(`${API_ROOT}/schemii/workspaces`, options);
    return response.workspaces;
  },
  createWorkspace: (body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces`, { ...options, method: "POST", body }),
  openPostgresWorkspace: (body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/postgres`, { ...options, method: "POST", body }),
  getWorkspace: (id, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}`, options),
  renameWorkspace: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}`, { ...options, method: "PATCH", body }),
  deleteWorkspace: (id, expectedRevision, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}?expectedRevision=${encodeURIComponent(expectedRevision)}`, { ...options, method: "DELETE" }),
  listRelations(workspaceId, { cursor = null, pageSize = 100, search = "", ...options } = {}) {
    const query = new URLSearchParams({ pageSize: String(pageSize) });
    if (cursor) query.set("cursor", cursor);
    if (search) query.set("search", search);
    return requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/relations?${query}`, options);
  },
  getRelation: (workspaceId, relationRef, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/relations/${encodeURIComponent(relationRef)}`, options),
  getRelationLineage: (workspaceId, relationRef, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/relations/${encodeURIComponent(relationRef)}/lineage`, options),
  getRelationRows(workspaceId, relationRef, { cursor = null, pageSize = 100, ...options } = {}) {
    const query = new URLSearchParams({ pageSize: String(pageSize) });
    if (cursor) query.set("cursor", cursor);
    return requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/relations/${encodeURIComponent(relationRef)}/rows?${query}`, options);
  },
  getDesign: (id, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design`, options),
  getDesignSnapshot: (id, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/snapshot`, options),
  getDesignHistory: (id, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/history`, options),
  undoDesign: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/undo`, { ...options, method: "POST", body }),
  redoDesign: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/redo`, { ...options, method: "POST", body }),
  previewDesignBaselineReset: (id, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/baseline-reset`, options),
  resetDesignToBaseline: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/baseline-reset`, { ...options, method: "POST", body }),
  getDesignDeletionImpact: (id, objectId, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/deletion-impact/${encodeURIComponent(objectId)}`, options),
  replaceDesign: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design`, { ...options, method: "PUT", body }),
  analyzeDesignType: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/type-analysis`, { ...options, method: "POST", body }),
  analyzeDesignRoutine: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/routine-analysis`, { ...options, method: "POST", body }),
  analyzeDesignTrigger: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/trigger-analysis`, { ...options, method: "POST", body }),
  analyzeDesignView: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/view-analysis`, { ...options, method: "POST", body }),
  getDesignLayout: (id, options) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/layout`, options),
  replaceDesignLayout: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/layout`, { ...options, method: "PUT", body }),
  exportDesign: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/exports`, { ...options, method: "POST", body }),
  analyzeColumnType: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/design/column-type-analysis`, { ...options, method: "POST", body }),
  createMigrationPlan: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(id)}/migration-plans`, { ...options, method: "POST", body }),
  getMigrationPlan: (id, options) => requestJson(`${API_ROOT}/schemii/migration-plans/${encodeURIComponent(id)}`, options),
  resolveMigrationDrift: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/migration-plans/${encodeURIComponent(id)}/drift-resolutions`, { ...options, method: "POST", body }),
  createMigrationExecution: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/migration-plans/${encodeURIComponent(id)}/executions`, { ...options, method: "POST", body }),
  getMigrationExecution: (id, options) => requestJson(`${API_ROOT}/schemii/migration-executions/${encodeURIComponent(id)}`, options),
  reconcileMigrationExecution: (id, body, options = {}) => requestJson(`${API_ROOT}/schemii/migration-executions/${encodeURIComponent(id)}/reconciliation`, { ...options, method: "POST", body }),
  async listMigrationExecutions(workspaceId, { limit = 100, ...options } = {}) {
    const response = await requestJson(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/migration-executions?limit=${encodeURIComponent(limit)}`, options);
    return response.executions;
  },
  getConsoleSettings: options => consoleRequest(`${API_ROOT}/schemii/console/settings`, options),
  updateConsoleSettings: body => consoleRequest(`${API_ROOT}/schemii/console/settings`, { method: "PUT", body }),
  async listConsoleHistory(workspaceId, { limit = 10, ...options } = {}) {
    const response = await consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/history?limit=${encodeURIComponent(limit)}`, options);
    return response.queries;
  },
  async listConsoleSavedQueries(workspaceId, options) {
    const response = await consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/saved-queries`, options);
    return response.queries;
  },
  createConsoleSavedQuery: (workspaceId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/saved-queries`, { ...options, method: "POST", body }),
  updateConsoleSavedQuery: (workspaceId, queryId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/saved-queries/${encodeURIComponent(queryId)}`, { ...options, method: "PATCH", body }),
  deleteConsoleSavedQuery: (workspaceId, queryId, expectedRevision, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/saved-queries/${encodeURIComponent(queryId)}?expectedRevision=${encodeURIComponent(expectedRevision)}`, { ...options, method: "DELETE" }),
  explainConsoleQuery: (workspaceId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/explain`, { ...options, method: "POST", body }),
  getConsoleActivity: (executionId, options) => consoleRequest(`${API_ROOT}/common/query-executions/${encodeURIComponent(executionId)}/activity`, { ...options, timeoutMs: 10000 }),
  createConsoleExecution: (workspaceId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/executions`, { ...options, method: "POST", body }),
  getConsoleExecution: (workspaceId, executionId, options) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/executions/${encodeURIComponent(executionId)}`, options),
  cancelConsoleExecution: (workspaceId, executionId, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/executions/${encodeURIComponent(executionId)}`, { ...options, method: "DELETE" }),
  getConsoleResultPage(workspaceId, executionId, resultId, { cursor = null, ...options } = {}) {
    const query = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
    return consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/executions/${encodeURIComponent(executionId)}/results/${encodeURIComponent(resultId)}${query}`, options);
  },
  closeConsoleResult: (workspaceId, executionId, resultId, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/executions/${encodeURIComponent(executionId)}/results/${encodeURIComponent(resultId)}`, { ...options, method: "DELETE" }),
  consoleResultExportUrl: (workspaceId, executionId, resultId) => `${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/executions/${encodeURIComponent(executionId)}/results/${encodeURIComponent(resultId)}/export.csv`,
  createConsoleTransaction: (workspaceId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/transactions`, { ...options, method: "POST", body }),
  getConsoleTransaction: (workspaceId, transactionId, options) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/transactions/${encodeURIComponent(transactionId)}`, options),
  createConsoleTransactionExecution: (workspaceId, transactionId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/transactions/${encodeURIComponent(transactionId)}/executions`, { ...options, method: "POST", body }),
  commitConsoleTransaction: (workspaceId, transactionId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/transactions/${encodeURIComponent(transactionId)}/commit`, { ...options, method: "POST", body }),
  rollbackConsoleTransaction: (workspaceId, transactionId, body, options = {}) => consoleRequest(`${API_ROOT}/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/transactions/${encodeURIComponent(transactionId)}/rollback`, { ...options, method: "POST", body }),
});
