import { browserIdentifier, restoreQueries, tabName } from "./console-tabs.js";

function storedValue(key) {
  try {
    return globalThis.sessionStorage?.getItem(key) || null;
  } catch {
    return null;
  }
}

function storeValue(key, value) {
  try {
    const storage = globalThis.sessionStorage;
    if (!storage) return false;
    if (value === null) storage.removeItem(key);
    else storage.setItem(key, value);
    return true;
  } catch {
    // Browser storage is a convenience; transaction authority remains server-side.
    return false;
  }
}

function consoleStorageKey(workspaceId, kind) {
  return `schemii.sql.${kind}.${workspaceId}`;
}

export function consoleIdForWorkspace(workspaceId, { renew = false } = {}) {
  if (!workspaceId) return browserIdentifier("con", 16);
  const key = consoleStorageKey(workspaceId, "console-id");
  const stored = renew ? null : storedValue(key);
  if (/^con_[0-9a-f]{32}$/.test(stored || "")) return stored;
  const identifier = browserIdentifier("con", 16);
  if (!storeValue(key, identifier) && renew) storeValue(key, null);
  return identifier;
}

export function rawSessionId(workspaceId) {
  return storedValue(consoleStorageKey(workspaceId, "raw-session-id"));
}

export function storeRawSessionId(workspaceId, id) {
  storeValue(consoleStorageKey(workspaceId, "raw-session-id"), id);
}

function serializeDrafts(items, activeId) {
  return items?.length ? JSON.stringify({
    activeQueryId: activeId,
    queries: items.map(({ id, name, sql }) => ({ id, name, sql })),
  }) : null;
}

// A PostgreSQL workspace has a fixed target. Its revision can change on
// rename, so use its ID for both pending and open tabs across reloads.
function restoredDrafts(stored) {
  if (!stored) return null;
  const restored = restoreQueries(stored, "");
  // An explicitly cleared tab is valid. Ignore only a generated placeholder.
  return restored.starterHydrationPending ? null : restored;
}

export function createDraftStore(showToast) {
  const unsavedDrafts = new Map();
  const pendingQueryIds = new Set();
  const unsaved = id => unsavedDrafts.has(consoleStorageKey(id, "queries"));

  // Only keep an in-memory copy when session storage is unavailable or full.
  // As in session storage, never retain result or transaction handles here.
  function readDrafts(key) {
    return unsavedDrafts.has(key) ? unsavedDrafts.get(key) : storedValue(key);
  }

  function writeDrafts(key, items, activeId) {
    const value = serializeDrafts(items, activeId);
    const stored = storeValue(key, value);
    if (stored) unsavedDrafts.delete(key);
    else {
      if (value && !unsavedDrafts.size) {
        showToast("Browser storage is full or unavailable. Recent tab changes may be lost on reload. Copy important SQL first.", { error: true });
      }
      unsavedDrafts.set(key, value);
    }
    return stored;
  }

  function save(workspaceId, queries, activeQueryId) {
    const key = consoleStorageKey(workspaceId, "queries");
    const stored = writeDrafts(key, queries, activeQueryId);
    if (pendingQueryIds.size) {
      const pendingKey = consoleStorageKey(workspaceId, "pending");
      const before = stored ? null : storedValue(pendingKey);
      if (!stored) syncExistingDrafts(key, queries, activeQueryId);
      const remaining = stored ? [] : queries.filter(query => pendingQueryIds.has(query.id));
      if (!remaining.length) pendingQueryIds.clear();
      if (!writeDrafts(pendingKey, remaining, activeQueryId) && remaining.length) {
        storePendingSubset(pendingKey, remaining, restoredDrafts(before), activeQueryId);
      }
      // A smaller pending copy can free enough space for the entire workspace,
      // including edits that no longer fit in the pending copy. Retry once.
      if (before && (storedValue(pendingKey)?.length ?? 0) < before.length) {
        if (writeDrafts(key, queries, activeQueryId)) {
          pendingQueryIds.clear();
          if (remaining.length) writeDrafts(pendingKey, [], activeQueryId);
        } else if (remaining.length) syncExistingDrafts(key, queries, activeQueryId);
      }
    }
  }

  function syncExistingDrafts(key, queries, activeQueryId) {
    // The same quota failure can hide edits to tabs that already fit before
    // the link arrived. Update just those tabs, keeping the full set in memory.
    const stored = storedValue(key);
    const previous = restoredDrafts(stored);
    if (!previous) return;
    const ids = new Set(previous.queries.map(query => query.id));
    const existing = queries.filter(query => ids.has(query.id));
    const current = serializeDrafts(existing, ids.has(activeQueryId) ? activeQueryId : previous.activeQueryId);
    if (current !== stored) storeValue(key, current);
  }

  function storePendingSubset(key, remaining, previous, activeQueryId) {
    // Protect surviving drafts that already fit. Give their growing edits
    // priority over new links. The complete set stays in unsavedDrafts.
    const prior = new Map(previous?.queries.map(query => [query.id, query]));
    const retained = [], growing = [], added = [];
    for (const [index, { id, name, sql }] of remaining.entries()) {
      const old = prior.get(id);
      const draft = { id, name: old?.name ?? name, sql };
      const item = { ...draft, index, size: JSON.stringify(draft).length };
      if (!old) added.push(item);
      else if (sql === old.sql || JSON.stringify(sql).length <= JSON.stringify(old.sql).length) retained.push(item);
      else growing.push(item);
    }

    // Only a storage write can tell us what fits. Try smaller records first
    // with logarithmically many writes, serializing each subset in tab order.
    function save(items) {
      items.sort((left, right) => left.index - right.index);
      return storeValue(key, serializeDrafts(items, activeQueryId));
    }
    let saved = false;
    for (const candidates of [growing, added]) {
      candidates.sort((left, right) => left.size - right.size);
      let low = 0, high = candidates.length;
      while (low < high) {
        const count = Math.ceil((low + high) / 2);
        if (save(retained.concat(candidates.slice(0, count)))) {
          low = count;
          saved = true;
        } else high = count - 1;
      }
      retained.push(...candidates.slice(0, low));
    }
    if (!saved) save(retained);
  }

  function queueQuery(destination, query) {
    const key = consoleStorageKey(destination, "pending");
    const pending = restoredDrafts(readDrafts(key))?.queries ?? [];
    writeDrafts(key, [...pending, query], query.id);
  }

  function load(id) {
    const current = restoreQueries(readDrafts(consoleStorageKey(id, "queries")), storedValue(consoleStorageKey(id, "draft")) ?? "");
    pendingQueryIds.clear();
    const incoming = restoredDrafts(readDrafts(consoleStorageKey(id, "pending")));
    if (!incoming) return current;
    // Never replace newer edits with a pending entry left behind by a quota failure.
    if (current.starterHydrationPending) current.queries = [];
    current.starterHydrationPending = false;
    for (const query of incoming.queries) {
      pendingQueryIds.add(query.id);
      if (current.queries.some(item => item.id === query.id)) continue;
      query.name = tabName(current.queries, query.name);
      current.queries.push(query);
      if (query.id === incoming.activeQueryId) current.activeQueryId = query.id;
    }
    return current;
  }

  return { save, load, unsaved, queueQuery, markPending: id => pendingQueryIds.add(id) };
}
