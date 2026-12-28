import { element, replace } from "#common/dom.js";
import { createIconButton, decorateIconControl } from "#common/ui.js";

export function browserIdentifier(prefix, size = 12) {
  const bytes = new Uint8Array(size);
  globalThis.crypto.getRandomValues(bytes);
  return `${prefix}_${Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("")}`;
}

export function createQuery(name, sql = "", id = browserIdentifier("qry")) {
  return { id, name, sql, resultTabs: [], activeResultTabId: null };
}

// Only editor content survives a reload. Result handles belong to a live execution.
export function restoreQueries(serialized, fallbackDraft) {
  let stored;
  try { stored = JSON.parse(serialized); } catch { /* Discard incomplete browser state. */ }
  const queries = [];
  const ids = new Set();
  if (Array.isArray(stored?.queries)) {
    for (const item of stored.queries) {
      if (typeof item?.sql !== "string") continue;
      const id = typeof item.id === "string" && item.id && !ids.has(item.id) ? item.id : undefined;
      const query = createQuery(String(item.name || "Query").slice(0, 80), item.sql, id);
      queries.push(query);
      ids.add(query.id);
    }
  }
  const starterHydrationPending = !queries.length && !fallbackDraft.trim();
  if (!queries.length) queries.push(createQuery("Query 1", fallbackDraft));
  const activeQueryId = ids.has(stored?.activeQueryId) ? stored.activeQueryId : queries[0].id;
  return { queries, activeQueryId, starterHydrationPending };
}

export function tabName(items, requested, exclude = null, result = false) {
  const base = requested.trim().slice(0, 80) || (result ? "Result" : "Query");
  const occupied = new Set(items.filter(item => item !== exclude).map(item => (item.label ?? item.name).toLocaleLowerCase()));
  let name = base;
  for (let i = 2; occupied.has(name.toLocaleLowerCase()); i++) {
    const suffix = result ? ` (${i})` : ` ${i}`;
    name = base.slice(0, 80 - suffix.length) + suffix;
  }
  return name;
}

export function selectedTab(query) {
  return query?.resultTabs.find(tab => tab.id === query.activeResultTabId) ?? null;
}

/** Keep existing tab buttons mounted across selection and pin changes. */
export function createTabStrip(root, { result = false, select, close, rename }) {
  if (!root) return () => {};
  const kind = result ? "result" : "query";
  const label = tab => result ? tab.label : tab.name;
  let tabs = [];
  let entries = new Map();

  function beginRename(tab, item) {
    const input = element("input", { attrs: { "aria-label": result ? "Result name" : "Query name", maxlength: "80" } });
    input.value = label(tab);
    const finish = (cancel, focus) => {
      input.onblur = null;
      entries.delete(tab);
      if (!cancel) rename(tab, input.value);
      render(tabs, selectedId);
      if (focus) entries.get(tab)?.button.focus();
    };
    input.onkeydown = event => {
      if (!["Enter", "Escape"].includes(event.key)) return;
      event.preventDefault();
      finish(event.key === "Escape", true);
    };
    input.onblur = () => finish(false, false);
    item.replaceChildren(input);
    input.focus();
    input.select();
  }

  function makeEntry(tab) {
    const item = element("div");
    const name = label(tab);
    const button = element("button", { type: "button", attrs: { role: "tab", title: "Double-click or press F2 to rename" } }, [
      element("span", { text: name }), result ? element("small", { text: tab.meta }) : null,
    ]);
    const edit = createIconButton({ icon: "edit", label: `Rename ${name}`, tooltip: `Rename ${kind}`, className: "sql-tab-action" });
    const remove = createIconButton({ icon: "close", label: `Close ${name}`, tooltip: `Close ${kind}`, className: "sql-tab-action" });
    button.addEventListener("click", () => select(tab));
    button.addEventListener("dblclick", () => beginRename(tab, item));
    button.addEventListener("keydown", event => {
      if (event.key === "F2") {
        event.preventDefault();
        beginRename(tab, item);
        return;
      }
      const index = tabs.indexOf(tab);
      const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1 }[event.key];
      if (next == null) return;
      event.preventDefault();
      const target = tabs[(next + tabs.length) % tabs.length];
      select(target);
      entries.get(target)?.button.focus();
    });
    edit.addEventListener("click", () => beginRename(tab, item));
    remove.addEventListener("click", async () => {
      if (await close(tab) === false) return;
      entries.get(tabs.find(entry => entry.id === selectedId))?.button.focus();
    });
    item.append(button, edit);
    if (result) {
      const pin = element("button", { type: "button" });
      const updatePin = () => {
        const action = tab.pinned ? "Unpin" : "Pin";
        decorateIconControl(pin, { icon: tab.pinned ? "pin-filled" : "pin", label: `${action} ${name}`, tooltip: `${action} result`, className: "sql-tab-action" });
        pin.setAttribute("aria-pressed", String(tab.pinned));
      };
      updatePin();
      pin.addEventListener("click", () => { tab.pinned = !tab.pinned; updatePin(); });
      item.append(pin);
    }
    item.append(remove);
    return { item, button, name, meta: tab.meta };
  }

  let selectedId = null;
  function render(items, activeId) {
    const previous = entries;
    const changed = activeId !== selectedId;
    selectedId = activeId;
    tabs = items;
    entries = new Map();
    for (const tab of items) {
      let entry = previous.get(tab);
      if (!entry || entry.name !== label(tab) || entry.meta !== tab.meta) entry = makeEntry(tab);
      const active = tab.id === activeId;
      if (entry.active !== active) {
        entry.active = active;
        entry.item.className = `sql-${kind}-tab${active ? " active" : ""}`;
        entry.button.setAttribute("aria-selected", String(active));
        entry.button.tabIndex = active ? 0 : -1;
      }
      entries.set(tab, entry);
    }
    if (previous.size !== entries.size || items.some(tab => entries.get(tab) !== previous.get(tab))) {
      replace(root, ...Array.from(entries.values(), entry => entry.item));
    }
    if (changed) {
      const selected = items.find(tab => tab.id === activeId);
      entries.get(selected)?.item.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    }
  }
  return render;
}

export function failureTab(tabs, { status, errorStatementIndex, errorMessage }, info) {
  const cancelled = status === "cancelled";
  const uncertain = status === "uncertain" || status === "partial_committed";
  const location = Number.isInteger(errorStatementIndex) ? `Statement ${errorStatementIndex + 1}` : "Query";
  return {
    id: browserIdentifier("rtab"), kind: "error", info, cancelled,
    label: tabName(tabs, location, null, true),
    meta: cancelled ? "Cancelled" : uncertain ? "Review outcome" : status === "not_started" ? "Could not start" : "Failed",
    mark: uncertain ? "CHECK TRANSACTION" : location.toUpperCase(),
    title: uncertain ? "Verify the outcome before retrying" : cancelled ? "Execution cancelled"
      : errorMessage || "The query did not produce a retained result.",
    message: cancelled || uncertain ? errorMessage || "" : "",
  };
}
