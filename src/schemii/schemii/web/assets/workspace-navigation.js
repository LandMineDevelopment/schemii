import { createLatestRequestController } from "./request-coordinator.js";

const LAYERS = new Set(["tables", "views", "sql"]);
const VIEW_KINDS = new Set(["view", "materialized_view"]);
const DOCK_STATES = new Set(["expanded", "minimized", "dismissed"]);
const WORKSPACE_ID = /^ws_[0-9a-f]{32}$/;
const MAX_IDENTIFIER_LENGTH = 256;
export const MAX_LINKED_SQL_LENGTH = 64 * 1024;
const MAX_CAMERA_COORDINATE = 1_000_000;
const MIN_ZOOM = 0.25;
const MAX_ZOOM = 1.7;
const STORAGE_PREFIX = "schemii.workspace-view.v1.";

function identifier(value) {
  return typeof value === "string" && value.length > 0 && value.length <= MAX_IDENTIFIER_LENGTH
    ? value
    : null;
}

function finiteInRange(value, minimum, maximum) {
  return Number.isFinite(value) && value >= minimum && value <= maximum ? value : null;
}

function validatedPreferences(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const x = finiteInRange(raw.camera?.x, -MAX_CAMERA_COORDINATE, MAX_CAMERA_COORDINATE);
  const y = finiteInRange(raw.camera?.y, -MAX_CAMERA_COORDINATE, MAX_CAMERA_COORDINATE);
  const zoom = finiteInRange(raw.camera?.zoom, MIN_ZOOM, MAX_ZOOM);
  const camera = x === null || y === null || zoom === null ? null : { x, y, zoom };
  const { width, height } = raw.camera || {};
  if (camera && Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0) {
    Object.assign(camera, { width, height });
  }
  const inspector = DOCK_STATES.has(raw.inspector) ? raw.inspector : null;
  return {
    ...(camera ? { camera } : {}),
    ...(inspector ? { inspector } : {}),
  };
}

export function readWorkspaceNavigation(urlValue) {
  const url = new URL(urlValue, "https://schemii.invalid/");
  const requestedWorkspace = url.searchParams.get("workspace");
  const workspaceId = requestedWorkspace && WORKSPACE_ID.test(requestedWorkspace)
    ? requestedWorkspace
    : null;
  const requestedLayer = url.searchParams.get("layer");
  const layer = LAYERS.has(requestedLayer) ? requestedLayer : "tables";
  const tableId = workspaceId && layer === "tables"
    ? identifier(url.searchParams.get("tableId"))
    : null;
  const table = workspaceId && layer === "tables"
    ? identifier(url.searchParams.get("table"))
    : null;
  const viewId = workspaceId && layer === "views"
    ? identifier(url.searchParams.get("viewId"))
    : null;
  const requestedViewKind = url.searchParams.get("viewKind");
  const viewKind = workspaceId && layer === "views" && VIEW_KINDS.has(requestedViewKind)
    ? requestedViewKind
    : null;
  const view = workspaceId && layer === "views"
    ? identifier(url.searchParams.get("view"))
    : null;
  return { workspaceId, layer, tableId, table, viewId, view, viewKind };
}

export function workspaceNavigationHref(urlValue, navigation) {
  const url = new URL(urlValue, "https://schemii.invalid/");
  // An ignored fragment (e.g. an invalid workspace) must never become a
  // valid SQL link when we write a different workspace or layer into the URL.
  removeSqlFragment(url);
  for (const name of ["workspace", "layer", "tableId", "table", "viewId", "view", "viewKind"]) {
    url.searchParams.delete(name);
  }
  if (navigation?.workspaceId && WORKSPACE_ID.test(navigation.workspaceId)) {
    const layer = LAYERS.has(navigation.layer) ? navigation.layer : "tables";
    url.searchParams.set("workspace", navigation.workspaceId);
    if (layer !== "tables") url.searchParams.set("layer", layer);
    if (layer === "tables") {
      const tableId = identifier(navigation.tableId);
      const table = identifier(navigation.table);
      if (tableId) url.searchParams.set("tableId", tableId);
      if (table) url.searchParams.set("table", table);
    }
    if (layer === "views") {
      const viewId = identifier(navigation.viewId);
      const view = identifier(navigation.view);
      const viewKind = VIEW_KINDS.has(navigation.viewKind) ? navigation.viewKind : null;
      if (viewId) url.searchParams.set("viewId", viewId);
      if (view) url.searchParams.set("view", view);
      if (viewKind) url.searchParams.set("viewKind", viewKind);
    }
  }
  return `${url.pathname}${url.search}${url.hash}`;
}

function removeSqlFragment(url) {
  if (!url.hash) return null;
  const parameters = new URLSearchParams(url.hash.slice(1));
  if (!parameters.has("sql")) return null;
  const value = parameters.get("sql");
  parameters.delete("sql");
  url.hash = parameters.toString();
  return value;
}

export function extractLinkedSqlDraft(urlValue) {
  const url = new URL(urlValue, "https://schemii.invalid/");
  const { workspaceId, layer } = readWorkspaceNavigation(url);
  const value = workspaceId && layer === "sql" ? removeSqlFragment(url) : null;
  if (value === null) return { sql: null, href: null };
  return {
    workspaceId,
    sql: value.trim() && value.length <= MAX_LINKED_SQL_LENGTH ? value : null,
    href: `${url.pathname}${url.search}${url.hash}`,
  };
}

export function takeLinkedSqlDraft(browser = window) {
  const link = extractLinkedSqlDraft(browser.location.href);
  if (link.href) browser.history.replaceState(browser.history.state, "", link.href);
  return link;
}

export function readWorkspacePreferences(storage, workspaceId) {
  if (!storage || !WORKSPACE_ID.test(workspaceId || "")) return {};
  try {
    const raw = JSON.parse(storage.getItem(`${STORAGE_PREFIX}${workspaceId}`) || "null");
    return validatedPreferences(raw);
  } catch {
    return {};
  }
}

export function updateWorkspacePreferences(storage, workspaceId, patch) {
  if (!storage || !WORKSPACE_ID.test(workspaceId || "")) return false;
  const current = readWorkspacePreferences(storage, workspaceId);
  const validPatch = validatedPreferences(patch);
  const next = {
    ...current,
    ...validPatch,
  };
  try {
    storage.setItem(`${STORAGE_PREFIX}${workspaceId}`, JSON.stringify(next));
    return true;
  } catch {
    return false;
  }
}


/** Preserve the current entry when a protected Back/Forward traversal is cancelled. */
export function createWorkspaceNavigationHistory(history) {
  const indexKey = "schemiiNavigationIndex";
  const readIndex = value => Number.isSafeInteger(value?.[indexKey]) ? value[indexKey] : null;
  let currentIndex = readIndex(history.state) ?? 0;
  let restoringIndex = null;
  let pendingTraversal = null;
  let generation = 0;
  const write = (mode, href) => {
    if (mode === "push") {
      currentIndex = (pendingTraversal?.targetIndex ?? currentIndex) + 1;
      pendingTraversal = null;
      generation++;
    }
    const index = pendingTraversal?.targetIndex ?? currentIndex;
    const existing = history.state && typeof history.state === "object" ? history.state : {};
    history[mode === "push" ? "pushState" : "replaceState"]({ ...existing, [indexKey]: index }, "", href);
  };
  write("replace", undefined);
  return {
    write,
    beginTraversal(eventState) {
      const targetIndex = readIndex(eventState);
      if (restoringIndex !== null && targetIndex === restoringIndex) {
        currentIndex = restoringIndex;
        restoringIndex = null;
        return null;
      }
      const traversal = { generation: ++generation, originIndex: currentIndex, targetIndex };
      pendingTraversal = traversal;
      return traversal;
    },
    commitTraversal(traversal) {
      if (traversal.generation !== generation) return;
      currentIndex = traversal.targetIndex ?? currentIndex;
      pendingTraversal = null;
    },
    cancelTraversal(traversal, currentHref) {
      if (traversal.generation !== generation) return;
      pendingTraversal = null;
      currentIndex = traversal.originIndex;
      if (traversal.targetIndex !== null && traversal.targetIndex !== currentIndex) {
        restoringIndex = currentIndex;
        history.go(currentIndex - traversal.targetIndex);
      } else write("replace", currentHref);
    },
  };
}


/** Own asynchronous URL restoration separately from synchronous selection updates. */
export function createWorkspaceNavigationController() {
  const requests = createLatestRequestController();
  let restoration = null;
  return {
    cancel() {
      restoration = null;
      requests.cancel();
    },
    get restoring() { return Boolean(restoration?.isCurrent()); },
    begin({ restore = false } = {}) {
      const request = requests.begin();
      restoration = restore ? request : null;
      return Object.freeze({
        ...request,
        finish() {
          if (restoration === request) restoration = null;
          request.finish();
        },
      });
    },
  };
}

export function workspaceStorage() {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}
