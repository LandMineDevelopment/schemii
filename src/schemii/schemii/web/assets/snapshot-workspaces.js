import { element, formatTimestamp, replace } from "#common/dom.js";
import { snapshotApi } from "./api.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { createSnapshotDiagram } from "./snapshot-diagram.js";
import { bindSnapshotDesign, createSnapshotDesign } from "./snapshot-design.js";
import { bindSnapshotReads } from "./snapshot-reads.js";
import { createIconButton } from "./ui.js";

const comparisonLabels = new Map([
  ["current", "Saved schema matches the current snapshot."],
  ["changed", "Schema changed. Inspect the profile again to save a separate diagram."],
  ["retired", "Generation retired. The saved diagram is preserved."],
  ["unavailable", "Current snapshot unavailable. Showing the saved diagram."],
]);

const revision = value => Number.isSafeInteger(value) && value > 0;
const generation = value => typeof value === "string" && /^[1-9]\d*$/.test(value);
const identifier = value => typeof value === "string" && /^[a-zA-Z0-9_-]+$/.test(value);

function granted(workspace) {
  return workspace?.access === "granted" && identifier(workspace.id) && revision(workspace.revision)
    && identifier(workspace.connectionId) && revision(workspace.connectionRevision)
    && generation(workspace.generation) && typeof workspace.fingerprint === "string" && workspace.fingerprint.length > 0;
}

function matches(saved, selected) {
  return granted(saved) && saved.id === selected.id && saved.fingerprint === selected.fingerprint
    && saved.connectionId === selected.connectionId && saved.connectionRevision === selected.connectionRevision
    && saved.generation === selected.generation;
}

function hasLiveProfile(index, saved) {
  return index.enabled && index.profiles.some(profile => profile.id === saved.connectionId
    && profile.revision === saved.connectionRevision && profile.generation === saved.generation);
}

export function canReadSnapshot(state) {
  return state.enabled && state.live && granted(state.view?.workspace) && !state.designOpen && !state.busy && !state.blocked
    && (state.comparison === null || state.comparison === "current");
}

function validView(view) {
  return granted(view?.workspace) && view.catalog?.version === 1 && view.catalog.namespace === "main"
    && view.catalog.fingerprint === view.workspace.fingerprint && Array.isArray(view.catalog.objects)
    && Array.isArray(view.tables);
}

function inventory(index) {
  const enabled = index.enabled === true;
  const profiles = enabled ? index.profiles.filter(profile => identifier(profile.id)
    && generation(profile.generation) && revision(profile.revision)) : [];
  const workspaces = [];
  for (const workspace of index.workspaces) {
    if (granted(workspace)) workspaces.push(workspace);
    else if (workspace.access === "revoked" && identifier(workspace.id) && revision(workspace.revision)) {
      workspaces.push({ id: workspace.id, revision: workspace.revision, access: "revoked" });
    }
  }
  return { enabled, profiles, workspaces };
}

const initialState = () => ({
  enabled: false, live: false, profiles: [], workspaces: [], view: null, comparison: null,
  busy: null, dirty: false, conflict: false, notice: "", blocked: false,
  designOpen: false, design: null, layoutConflict: false,
});

export function createSnapshotSession(api, render, download) {
  const requests = createLatestRequestController();
  let state = initialState();
  let verifyOnFinish = false;
  let ended = false;

  function update(patch) {
    state = { ...state, ...patch };
    render(state);
  }

  function reset(notice = "") {
    requests.cancel();
    verifyOnFinish = false;
    update({ ...initialState(), notice });
  }

  function denied() {
    reset("Access to this diagram could not be confirmed. Reload snapshots to see your available workspaces.");
  }

  async function run(busy, request, accept, fail) {
    const operation = requests.begin();
    update({ busy, notice: "" });
    try {
      const result = await request({ signal: operation.signal });
      if (operation.isCurrent()) accept(result);
    } catch (error) {
      if (!operation.isCurrent()) return;
      if ([401, 403, 404, 410].includes(error.status)) {
        if (busy === "list") reset();
        else denied();
      } else if (fail) fail(error);
      else if (busy === "verify") {
        update({ blocked: true, notice: "Could not check access. Reload to try again." });
      } else if (busy === "save") {
        if (error.status === 409 && error.code === "workspace_limit_reached") {
          update({ notice: "Saved position limit reached. Free space in another workspace or ask an administrator to raise the limit, then try again." });
          return;
        }
        const conflict = error.code === "invalid_response" || error.status === 409 || !error.status || error.status >= 500;
        update({ conflict, notice: conflict ? "" : "Layout could not be saved. Your changes are still here." });
      } else if (busy === "compare") {
        update({ comparison: "unavailable", notice: "Could not compare. Showing the saved diagram." });
      } else {
        reset(busy === "list" ? "Snapshots unavailable. Reload to try again."
          : "Could not confirm the operation. Reload snapshots to check the saved workspaces.");
      }
    } finally {
      operation.finish();
      if (operation.isCurrent() && verifyOnFinish) {
        verifyOnFinish = false;
        update({ busy: null });
        await verify();
      } else if (operation.isCurrent()) update({ busy: null });
    }
  }

  const design = createSnapshotDesign({
    api, state: () => state, update, run, denied, download,
    validReload: (view, saved) => validView(view) && matches(view.workspace, saved),
  });

  function openDesign() {
    if (!state.view || state.designOpen || state.busy || state.blocked) return;
    update({ designOpen: true, notice: "" });
    if (!state.design) return design.load();
  }

  function closeDesign() {
    if (!state.designOpen || state.busy === "designSave") return;
    if (state.busy === "designLoad" || state.busy === "designExport") {
      requests.cancel();
      update({ busy: null });
    }
    update({ designOpen: false, notice: "" });
    if (verifyOnFinish && !state.busy) {
      verifyOnFinish = false;
      return verify();
    }
  }

  function refresh() {
    if (ended) return;
    reset();
    return run("list", api.list, result => update(inventory(result)));
  }

  function open(item) {
    if (state.busy || state.view || state.blocked) return;
    const inspect = state.enabled && state.profiles.includes(item);
    if (!inspect && (!state.workspaces.includes(item) || !granted(item))) return;
    const request = inspect ? options => api.inspect({
      connectionId: item.id, expectedConnectionRevision: item.revision, generation: item.generation,
    }, options) : options => api.open(item.id, options);
    return run(inspect ? "inspect" : "open", request, view => {
      if (!validView(view)) return denied();
      const saved = view.workspace;
      const sameTarget = inspect
        ? saved.connectionId === item.id && saved.connectionRevision === item.revision && saved.generation === item.generation
        : matches(saved, item);
      if (!sameTarget) return denied();
      update({ view, live: hasLiveProfile(state, saved), profiles: [], workspaces: [] });
    });
  }

  // Recheck the owner-specific grant when the document returns to the
  // foreground. Never replace locally moved cards with a newer server layout.
  function verify() {
    if (state.busy) {
      // A response started before this return cannot prove the new grant.
      // Finish an in-flight write once, then check access before revealing it.
      verifyOnFinish = true;
      update({ blocked: true });
      return;
    }
    const saved = state.view?.workspace;
    if (!saved) return refresh();
    return run("verify", api.list, result => {
      const index = inventory(result);
      const fresh = index.workspaces.find(entry => entry.id === saved.id);
      if (!matches(fresh, saved)) return denied();
      const conflict = state.conflict || fresh.revision !== saved.revision;
      update({ enabled: index.enabled, live: hasLiveProfile(index, saved), blocked: false, conflict,
        comparison: state.comparison === "current" ? null : state.comparison });
    });
  }

  function compare() {
    const saved = state.view?.workspace;
    if (!saved || !state.enabled || state.busy || state.blocked || state.designOpen) return;
    return run("compare", options => api.compare(saved.id, options), result => {
      if (result.savedFingerprint !== saved.fingerprint || !comparisonLabels.has(result.state)) return denied();
      update({ comparison: result.state });
    });
  }

  function save(positions) {
    const view = state.view;
    if (!view || state.busy || !state.dirty || state.conflict || state.blocked || state.designOpen) return;
    const tables = positions.map(({ name, x, y }) => ({ name, x, y }));
    const body = { expectedRevision: view.workspace.revision, tables };
    if (tables.length > 10000 || new Blob([JSON.stringify(body)]).size > 4 * 1024 * 1024) {
      update({ notice: "Layout exceeds the 10,000-card or 4 MiB save limit. Your positions are still here." });
      return;
    }
    return run("save", options => api.saveLayout(view.workspace.id, body, options), result => {
      if (!validView(result) || !matches(result.workspace, view.workspace)) return denied();
      if (result.workspace.revision !== view.workspace.revision + 1) return update({ conflict: true });
      update({ view: { ...view, workspace: result.workspace, tables: result.tables }, dirty: false, notice: "Layout saved." });
    });
  }

  function remove(item) {
    if (state.busy || state.blocked || !state.workspaces.includes(item)) return;
    return run("remove", options => api.remove(item.id, item.revision, options), refresh);
  }

  return {
    refresh, open, verify, compare, save, remove, design, openDesign, closeDesign, close: () => reset(),
    end() {
      ended = true;
      reset();
    },
    get ended() { return ended; },
    invalidateRead(reason) {
      if (ended) return;
      if (reason === "verify") return verify();
      update({ comparison: reason });
    },
    get state() { return state; },
    move() {
      if (state.view && !state.designOpen && !state.dirty && !state.blocked && state.busy !== "save") update({ dirty: true, notice: "" });
    },
  };
}

const progress = {
  list: "Loading snapshots…", inspect: "Inspecting the granted generation…", open: "Opening the saved diagram…",
  compare: "Checking the current snapshot…", save: "Saving layout…", remove: "Deleting the saved diagram…",
  verify: "Checking access…",
  designLoad: "Loading design…", designSave: "Validating and saving design…", designExport: "Preparing download…",
};

export function snapshotStatus(state) {
  if (state.busy) return progress[state.busy];
  if (state.blocked || (!state.view && state.notice)) return state.notice;
  if (!state.view && !state.enabled && !state.workspaces.length) return "No snapshots available.";
  if (!state.view) return state.enabled
    ? "Open a saved diagram or inspect a profile to start a personal design."
    : "SQLite is unavailable. You can still open your saved diagrams.";
  const warnings = state.view.catalog.warnings?.length;
  const status = comparisonLabels.get(state.comparison) || (!state.live
    ? comparisonLabels.get("unavailable") : "Saved diagram · Current schema not checked.");
  return [
    state.notice, status, warnings ? `${warnings} coverage ${warnings === 1 ? "warning" : "warnings"} in details.` : "",
    state.conflict ? "Workspace changed or save unconfirmed. Reopen the diagram or reload in Design." : "",
    state.dirty ? "Unsaved layout." : "",
  ].filter(Boolean).join(" ");
}

function renderList(list, state, session, askConfirmation) {
  replace(list);
  for (const [label, entries] of [["Saved diagrams", state.workspaces], ["Available profiles", state.profiles]]) {
    if (!entries.length) continue;
    list.append(element("h3", { className: "ui-eyebrow", text: label }));
    for (const entry of entries) {
      const revoked = entry.access === "revoked";
      const saved = state.workspaces === entries;
      const card = element("article", { className: "manager-card" });
      const copy = element("div");
      const actions = element("div", { className: "manager-actions ui-action-group end wrap" });
      const title = revoked ? "Access revoked" : entry.name;
      copy.append(element("strong", { text: title }), element("small", {
        text: revoked ? `Saved diagram · ${entry.id}`
          : [`Generation ${entry.generation}`, saved ? formatTimestamp(entry.updatedAt) : "main",
            saved ? entry.fingerprint.slice(0, 12) : ""].filter(Boolean).join(" · "),
      }));
      if (!revoked) {
        const command = saved ? "Open" : "Inspect";
        const open = element("button", { type: "button", className: "ui-button compact", text: command,
          attrs: { "aria-label": `${command} ${title}, generation ${entry.generation}` } });
        open.addEventListener("click", () => session.open(entry));
        actions.append(open);
      }
      if (saved) {
        const remove = createIconButton({ icon: "delete", className: "compact danger",
          label: revoked ? `Delete revoked diagram ${entry.id}` : `Delete saved diagram ${title}`, tooltip: null });
        remove.addEventListener("click", () => askConfirmation({
          title: "Delete saved diagram?",
          message: `This removes your saved catalog, layout and personal design for ${entry.id}. The managed snapshot stays intact.`,
          label: "Delete diagram", callback: () => session.remove(entry),
        }));
        actions.append(remove);
      }
      card.append(copy, actions);
      list.append(card);
    }
  }
  if (!state.busy && !list.childElementCount && !state.notice) {
    list.append(element("p", { text: "No saved diagrams or granted profiles are available." }));
  }
}

export function bindSnapshotWorkspaces({ openDialog, askConfirmation }) {
  const get = id => document.getElementById(`snapshot-${id}`);
  const manager = document.getElementById("workspaces-dialog");
  const entry = document.getElementById("open-snapshots");
  const dialog = get("dialog");
  const list = get("list");
  const query = get("query");
  let diagram = null;
  let clearConfirmation = null;
  let origin = null;
  const session = createSnapshotSession(snapshotApi, render);
  const design = bindSnapshotDesign(session, confirmSnapshot);
  const reads = bindSnapshotReads({
    workspace: () => dialog.open && origin && !document.hidden && canReadSnapshot(session.state)
      ? session.state.view.workspace : null,
    invalidate: session.invalidateRead,
  });

  function confirmSnapshot(options) {
    function clear() {
      if (clearConfirmation !== clear) return;
      clearConfirmation = null;
      document.getElementById("confirm-message").textContent = "";
    }
    askConfirmation({
      ...options, onCancel: clear,
      callback() {
        if (clearConfirmation !== clear) return;
        clear();
        return options.callback();
      },
    });
    clearConfirmation = clear;
  }

  function render(state) {
    const { view, busy, blocked } = state;
    const visible = view && !blocked && busy !== "verify";
    const designing = Boolean(state.designOpen && visible && !document.hidden);
    const drafts = state.design?.drafts.size;
    if (!view && clearConfirmation) {
      clearConfirmation();
      document.getElementById("confirm-dialog").close();
    }
    const live = canReadSnapshot(state);
    const previous = origin;
    if (!view || (visible && !live && origin && (origin !== query || !reads.hasDraft))) {
      origin = null;
      reads.close(!view);
    } else if (origin && !visible) reads.pause();
    const data = Boolean(origin && visible);
    const resuming = data && get("data").hidden && get("data-title").textContent;
    const available = state.profiles.length || state.workspaces.length;
    entry.hidden = session.ended || (!dialog.open && !available && !state.notice);
    dialog.classList.toggle("has-diagram", Boolean(view));
    get("title").textContent = visible ? view.workspace.name : "Snapshots";
    get("generation").textContent = visible ? ` · Generation ${view.workspace.generation}` : "";
    get("status").textContent = snapshotStatus(state);
    get("reload").hidden = Boolean(view) && !blocked;
    get("reload").disabled = Boolean(busy);
    get("back").hidden = !view;
    get("back").title = data || state.designOpen ? "Back to diagram" : "Back to snapshots";
    get("back").setAttribute("aria-label", get("back").title);
    get("back").disabled = get("close").disabled = busy === "save" || busy === "designSave" || busy === "remove";
    get("toolbar").hidden = data || designing;
    get("open-design").hidden = !visible || data || state.designOpen;
    get("open-design").disabled = Boolean(busy);
    get("design-label").textContent = drafts ? "Design draft" : "Design";
    query.hidden = !visible || (!live && !reads.hasDraft);
    query.disabled = Boolean(busy);
    get("query-label").textContent = reads.hasDraft ? "Query draft" : "Query";
    get("compare").hidden = !visible || !state.enabled;
    get("compare").disabled = Boolean(busy);
    get("save").hidden = !visible;
    get("save").disabled = Boolean(busy) || !state.dirty || state.conflict;
    get("diagram").hidden = !visible || data || state.designOpen;
    get("data").hidden = !data;
    design.render(state, designing);
    list.hidden = Boolean(view);
    list.inert = Boolean(busy);
    if (dialog.open && !session.ended && !view && !blocked) renderList(list, state, session, confirmSnapshot);
    else replace(list);
    if (visible && !diagram) diagram = createSnapshotDiagram(session.move, showData);
    if (!view || (visible && !state.designOpen)) diagram?.show(view);
    diagram?.setLive(live);
    diagram?.setSaving(busy === "save");
    if (data) reads.resume(live ? "" : `Live reads unavailable. ${snapshotStatus(state)}`);
    if (resuming) get("data-title").focus();
    if (previous && !origin) (visible ? get("canvas") : get("reload")).focus();
  }

  function showData(opener, table = null) {
    const state = session.state;
    if (!dialog.open || document.hidden || origin || state.designOpen || !state.view || state.busy || state.blocked) return;
    if (!canReadSnapshot(state) && (table || !reads.hasDraft)) return;
    origin = opener;
    render(state);
    reads.open(table);
  }

  function returnToDiagram() {
    if (session.state.designOpen) {
      if (get("back").disabled) return;
      session.closeDesign();
      (get("open-design").hidden ? get("reload") : get("open-design")).focus();
      return;
    }
    const target = origin;
    origin = null;
    reads.close();
    render(session.state);
    (target.hidden ? get("canvas") : target).focus();
  }

  function leave(action) {
    if (get("close").disabled) return;
    const layout = session.state.dirty;
    const definitions = session.state.design?.drafts.size;
    const parts = [layout && "layout", reads.hasDraft && "query", definitions && "design"].filter(Boolean);
    if (!parts.length) return action();
    const draft = new Intl.ListFormat("en").format(parts);
    confirmSnapshot({
      title: `Discard unsaved ${draft}?`,
      message: [layout && "Your unsaved card positions will be lost.", reads.hasDraft && "Your SQLite query will be cleared.",
        definitions && "Your unsaved definitions will be lost.", "Saved work stays intact."].filter(Boolean).join(" "),
      label: `Discard ${draft}`, cancelLabel: "Keep editing", callback: action,
    });
  }

  function close() {
    leave(() => {
      session.close();
      dialog.close();
    });
  }

  function dismiss() {
    if (get("data").hidden && !session.state.designOpen) close();
    else returnToDiagram();
  }

  function endSession() {
    if (session.ended) return;
    // An unrelated draft can veto the page reload. Purge synchronously,
    // before the native close event or any late response can refresh the list.
    session.end();
    if (dialog.open) dialog.close();
  }

  window.addEventListener("schemii:sessionchange", endSession);
  window.addEventListener("schemii:logout", endSession);
  entry.addEventListener("click", () => {
    if (dialog.open || session.ended) return;
    openDialog(dialog);
    session.refresh();
  });
  get("reload").addEventListener("click", session.verify);
  get("open-design").addEventListener("click", () => {
    if (dialog.open && !document.hidden && !origin) session.openDesign();
  });
  query.addEventListener("click", () => showData(query));
  get("back").addEventListener("click", () => {
    if (get("data").hidden && !session.state.designOpen) leave(session.refresh);
    else returnToDiagram();
  });
  get("close").addEventListener("click", close);
  get("compare").addEventListener("click", session.compare);
  get("save").addEventListener("click", () => {
    if (diagram) session.save(diagram.positions());
  });
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    dismiss();
  });
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    session.close();
    if (manager.open && !document.hidden) session.refresh();
  });
  manager.addEventListener("close", () => {
    if (!manager.open && !dialog.open) session.close();
  });
  document.addEventListener("visibilitychange", () => {
    if (!dialog.open) return;
    if (document.hidden) {
      reads.pause();
      if (session.state.designOpen) render(session.state);
    }
    else session.verify();
  });
  window.addEventListener("pagehide", () => {
    if (dialog.open) dialog.close();
    session.close();
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted && manager.open && !dialog.open) session.refresh();
  });
  return {
    refresh() { if (!dialog.open) return session.refresh(); },
    close: dismiss,
    get isOpen() { return dialog.open; },
    get hasDraft() { return session.state.dirty || reads.hasDraft || Boolean(session.state.design?.drafts.size); },
  };
}
