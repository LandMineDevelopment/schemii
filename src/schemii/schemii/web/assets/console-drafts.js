import { confirmAction } from "#common/confirmation.js";
import { createQuery, createTabStrip, tabName } from "./console-tabs.js";
import { createDraftStore } from "./console-storage.js";

export function createConsoleDrafts({
  draft, queryTabs, signal, showToast, getRequestedWorkspaceId, workspace, locked, reviewing, getGeneration,
  releaseResultTabs, onSelection, updateControls,
}) {
  // The inspector owns a transient editor. It never seeds the main console.
  const store = queryTabs ? createDraftStore(showToast) : null;
  let workspaceId = null;
  let queries = [];
  let activeQueryId = null;
  let starterHydrationPending = false;
  let unassignedQueries = [];
  let unassignedActiveId = null;

  function activeQuery() {
    return queries.find(item => item.id === activeQueryId) || null;
  }

  function nextQueryName() {
    let number = 1;
    const occupied = new Set(queries.map(item => item.name.toLocaleLowerCase()));
    while (occupied.has(`query ${number}`)) number += 1;
    return `Query ${number}`;
  }

  // Input updates the in-memory tab immediately. Bound the write delay even
  // during continuous typing and flush before leaving this workspace/page.
  let draftTimer = null;
  function flushDraft() {
    if (draftTimer !== null) persistQueries();
  }
  if (store) {
    globalThis.addEventListener?.("pagehide", event => {
      flushDraft();
      if (!workspaceId && !event.persisted) leaveUnassignedEditor();
    }, { signal });
    document.addEventListener?.("visibilitychange", () => { if (document.hidden) flushDraft(); }, { signal });
  }

  function persistQueries() {
    if (draftTimer !== null) clearTimeout(draftTimer);
    draftTimer = null;
    if (!workspaceId || !store) return;
    starterHydrationPending = false;
    const wasUnsaved = store.unsaved(workspaceId);
    store.save(workspaceId, queries, activeQueryId);
    if (wasUnsaved !== store.unsaved(workspaceId)) updateControls();
  }

  function receiveLinkedDraft(link) {
    if (signal.aborted) return;
    if (!queryTabs || !link?.workspaceId || !link.sql?.trim()) return;
    const query = createQuery("Linked query", link.sql);
    store.queueQuery(link.workspaceId, query);
    if (workspace()?.id !== link.workspaceId) return;
    store.markPending(query.id);
    captureDraft();
    query.name = tabName(queries, query.name);
    queries.push(query);
    if (locked() || reviewing()) {
      persistQueries();
      renderQueryTabs();
    } else activateQuery(query, { open: true });
  }

  // Keep work typed during startup separate from the incoming link. An edit
  // without a requested destination belongs to the no-workspace editor.
  function leaveUnassignedEditor() {
    unassignedQueries = [];
    unassignedActiveId = activeQueryId;
    for (const query of queries) {
      if (!query.sql.trim()) continue;
      if (query.requestedWorkspaceId) store.queueQuery(query.requestedWorkspaceId, query);
      else unassignedQueries.push(query);
    }
  }

  function switchWorkspace(nextId) {
    flushDraft();
    for (const query of queries) void releaseResultTabs(workspaceId, query.resultTabs);
    if (!workspaceId && store) leaveUnassignedEditor();
    workspaceId = nextId;
    if (!store) {
      queries = nextId ? [createQuery("Query", draft.value)] : [];
      activeQueryId = queries[0]?.id || null;
      return;
    }
    if (nextId) {
      ({ queries, activeQueryId, starterHydrationPending } = store.load(nextId));
    } else {
      starterHydrationPending = false;
      queries = unassignedQueries;
      activeQueryId = queries.find(query => query.id === unassignedActiveId)?.id ?? queries[0]?.id ?? null;
    }
    draft.value = activeQuery()?.sql ?? "";
    // Never promote a temporary starter to a stored draft while loading.
    if (!starterHydrationPending) persistQueries();
    renderQueryTabs();
  }

  function hydrateStarterQueries(savedQueryItems) {
    if (!starterHydrationPending) return;
    starterHydrationPending = false;
    const current = activeQuery();
    if (
      queries.length !== 1
      || !current
      || current.sql.trim()
      || current.resultTabs.length
      || draft.value.trim()
    ) return;
    const starters = savedQueryItems
      .filter(item => item.starter)
      .sort((left, right) => left.name.localeCompare(right.name));
    if (!starters.length) return persistQueries();
    queries = starters.map(item => createQuery(item.name, item.sql));
    activeQueryId = queries[0].id;
    draft.value = queries[0].sql;
    persistQueries();
    renderQueryTabs();
    onSelection();
  }

  function captureDraft() {
    let query = activeQuery();
    if (!workspaceId && queryTabs && !query && draft.value.trim()) {
      query = createQuery(nextQueryName());
      queries.push(query);
      activeQueryId = query.id;
      renderQueryTabs();
    }
    if (query) {
      if (!workspaceId && queryTabs && !query.sql.trim()) {
        query.requestedWorkspaceId = getRequestedWorkspaceId();
      }
      query.sql = draft.value;
      query.selection = [draft.selectionStart, draft.selectionEnd, draft.selectionDirection];
      query.scrollTop = draft.scrollTop;
      query.scrollLeft = draft.scrollLeft;
    }
  }

  const queryStrip = createTabStrip(queryTabs, {
    select: query => switchQuery(query.id),
    close: closeQuery,
    rename(query, value) {
      query.name = tabName(queries, value, query);
      persistQueries();
    },
  });

  function renderQueryTabs() {
    queryStrip(queries, activeQueryId);
  }

  function activateQuery(query, { open = false } = {}) {
    activeQueryId = query.id;
    draft.value = query.sql;
    if (query.selection) {
      draft.setSelectionRange(...query.selection);
      draft.scrollTop = query.scrollTop;
      draft.scrollLeft = query.scrollLeft;
    }
    persistQueries();
    renderQueryTabs();
    onSelection({ reveal: true, open });
    if (open) draft.focus();
  }

  function switchQuery(queryId) {
    if (queryId === activeQueryId || locked()) return;
    captureDraft();
    activateQuery(queries.find(item => item.id === queryId));
  }

  function addQuery() {
    if (signal.aborted) return;
    if (locked()) return;
    captureDraft();
    const query = createQuery(nextQueryName());
    queries.push(query);
    activateQuery(query, { open: true });
  }

  function closeQuery(query) {
    if (locked() || !queries.includes(query)) return false;
    return reviewDraft(query, "Close", () => {
      const index = queries.indexOf(query);
      queries.splice(index, 1);
      void releaseResultTabs(workspaceId, query.resultTabs);
      if (!queries.length) queries.push(createQuery("Query 1"));
      if (activeQueryId === query.id) activateQuery(queries[Math.min(index, queries.length - 1)]);
      else { persistQueries(); renderQueryTabs(); }
    });
  }

  function openStoredQuery(item) {
    if (!activeQuery() || locked()) return;
    captureDraft();
    const existing = queries.find(query => query.sql === item.sql);
    const query = existing || createQuery(tabName(queries, item.name), item.sql);
    if (!existing) queries.push(query);
    activateQuery(query, { open: true });
  }

  function reviewDraft(query, action, discard) {
    const reviewed = getGeneration();
    const text = () => query === activeQuery() ? draft.value : query?.sql;
    const sql = text();
    if (!sql.trim()) { discard(); return true; }
    return confirmAction({
      signal,
      title: `${action} ${query ? `“${query.name}”` : "this query"}?`,
      message: "Any unsaved SQL in this draft will be lost.",
      details: "Saved queries and recent history will stay unchanged.",
      confirmLabel: `${action} query`, busyLabel: "Discarding…",
      onConfirm() {
        if (getGeneration() !== reviewed || locked() || text() !== sql ||
            (query && !queries.includes(query)) || (action === "Clear" && query !== activeQuery())) {
          throw new Error("The draft changed. Review it again before discarding.");
        }
        discard();
      },
    });
  }

  function clearDraft() {
    if (signal.aborted) return;
    if (!draft.value) {
      if (starterHydrationPending) persistQueries();
      return false;
    }
    if (locked()) return null;
    return reviewDraft(activeQuery(), "Clear", () => setDraft(""));
  }

  function setDraft(value) {
    if (signal.aborted) return;
    draft.value = value;
    captureDraft();
    persistQueries();
    updateControls();
  }

  function reset(value) {
    for (const query of queries) void releaseResultTabs(workspaceId, query.resultTabs);
    queries = [createQuery("Query 1", value)];
    activeQueryId = queries[0].id;
    setDraft(value);
    renderQueryTabs();
  }

  function edit() {
    starterHydrationPending = false;
    if (!store || !workspaceId) captureDraft();
    else {
      activeQuery().sql = draft.value;
      draftTimer ??= setTimeout(flushDraft, 250);
    }
  }

  return {
    activeQuery, switchWorkspace, reset, addQuery, clearDraft, setDraft, edit,
    destroy() {
      flushDraft();
      for (const query of queries) void releaseResultTabs(workspaceId, query.resultTabs);
      queries = [];
      activeQueryId = null;
      renderQueryTabs();
    },
    receiveLinkedDraft, hydrateStarterQueries, openStoredQuery,
    unsaved: () => store?.unsaved(workspaceId),
  };
}
