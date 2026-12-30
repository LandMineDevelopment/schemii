import { element, formatTimestamp, replace } from "#common/dom.js";
import { snapshotApi } from "./api.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { diagramInventory, grantedDiagram, linkedProfile, matchesDiagram, validDiagram, validDiagramProfile } from "./workspace-state.js";
import { bindWorkingReview, reviewWorkingDesign } from "./snapshot-review.js";
import { bindWorkingChanges, workspaceReview } from "./working-changes.js";
import { createSnapshotDiagram } from "./snapshot-diagram.js";
import { bindSnapshotDesign, createSnapshotDesign } from "./snapshot-design.js";
import { bindSnapshotReads } from "./snapshot-reads.js";
import { createIconButton, createIconElement } from "#common/ui.js";
import { sourceCaption, sourceDescriptions } from "./workspace-sources.js";

const comparisonLabels = new Map([
  ["current", "Saved schema matches the current source."],
  ["changed", "Schema changed. Inspect the profile again to save a separate diagram."],
  ["retired", "Source retired. The saved diagram is preserved."],
  ["unavailable", "Source unavailable. Showing the saved diagram. Reload to reconnect."],
]);

export function snapshotReadGranted({ live, view }, action = "canQuery") {
  return live?.mode === "read_only" && live[action] === true && grantedDiagram(view?.workspace);
}

export function canReadSnapshot(state, action) {
  return snapshotReadGranted(state, action) && !state.designOpen && !state.busy && !state.blocked
    && (state.comparison === null || state.comparison === "current");
}

const initialState = () => ({
  actorId: null, live: null, review: null, profiles: [], workspaces: [], view: null, comparison: null,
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
    state.pendingReview = workspaceReview(state.actorId, state.view?.workspace);
    if (patch.busy || state.comparison !== "current" || !state.designOpen || state.design?.drafts.size) state.review = null;
    render(state);
  }

  function reset(notice = "") {
    requests.cancel();
    verifyOnFinish = false;
    update({ ...initialState(), notice });
  }

  const denied = () => reset("Access to this diagram could not be confirmed. Reload diagrams to see your available workspaces.");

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
        update({ comparison: "unavailable" });
      } else {
        reset(busy === "list" ? "Diagrams unavailable. Reload to try again."
          : "Could not confirm the operation. Reload diagrams to check the saved workspaces.");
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
    validReload: (view, saved) => validDiagram(view) && view.canDesign && matchesDiagram(view.workspace, saved),
  });

  function openDesign() {
    if (state.view?.canDesign !== true || state.designOpen || state.busy || state.blocked) return;
    update({ designOpen: true, notice: "" });
    if (!state.design) return design.load();
  }

  function closeDesign() {
    if (!state.designOpen || state.busy === "designSave") return;
    if (["designLoad", "designExport", "designReview"].includes(state.busy)) {
      requests.cancel();
      update({ busy: null });
    }
    update({ designOpen: false, notice: "" });
    if (verifyOnFinish && !state.busy) {
      verifyOnFinish = false;
      return verify();
    }
  }

  function refresh(sources) {
    if (ended) return;
    reset();
    return run("list", options => api.list(options, sources), result => update(diagramInventory(result)));
  }

  function open(item) {
    if (!item || state.busy || state.blocked || (state.view && item !== state.live)) return;
    const previous = state.view?.workspace.id;
    if (previous) update({ ...initialState(), profiles: [item], actorId: state.actorId });
    const inspect = state.profiles.includes(item);
    if (!inspect && (!state.workspaces.includes(item) || !grantedDiagram(item))) return;
    const request = inspect ? options => api.inspect({
      connectionId: item.id, expectedConnectionRevision: item.revision, generation: item.generation,
    }, options) : options => api.open(item.id, options);
    return run(inspect ? "inspect" : "open", request, view => {
      if (!validDiagram(view)) return denied();
      const saved = view.workspace;
      const live = linkedProfile(state, saved);
      if (inspect ? live !== item || saved.id === previous : !matchesDiagram(saved, item)) return denied();
      update({ view, live, profiles: [], workspaces: [] });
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
      const index = diagramInventory(result);
      const fresh = index.workspaces.find(entry => entry.id === saved.id);
      if (!matchesDiagram(fresh, saved)) return denied();
      const conflict = state.conflict || fresh.revision !== saved.revision;
      update({ actorId: index.actorId, live: linkedProfile(index, saved), blocked: false, conflict,
        comparison: state.comparison === "current" ? null : state.comparison });
    });
  }

  function compare() {
    const saved = state.view?.workspace;
    if (!saved || !state.live || state.busy || state.blocked || state.designOpen) return;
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
      if (!validDiagram(result) || !matchesDiagram(result.workspace, view.workspace)) return denied();
      if (result.workspace.revision !== view.workspace.revision + 1) return update({ conflict: true });
      update({ view: { ...result, catalog: view.catalog }, dirty: false, notice: "Layout saved." });
    });
  }

  function remove(item) {
    if (state.busy || state.blocked || !state.workspaces.includes(item)) return;
    if (workspaceReview(state.actorId, item)) return update({});
    return run("remove", options => api.remove(item.id, item.revision, options), () => refresh());
  }

  return {
    refresh, open, verify, compare, save, remove, design, openDesign, closeDesign, close: () => reset(),
    inspect(profile) {
      if (ended || state.view || (state.busy && state.busy !== "list")) return;
      if (!profile?.canInspect || !validDiagramProfile(profile)) return;
      // Direct selection supersedes any pending saved-diagram inventory.
      reset();
      update({ actorId: profile.actorId, profiles: [profile] });
      return open(profile);
    },
    end() { ended = true; reset(); },
    refreshReviews() { if (!ended) update({}); },
    review: () => reviewWorkingDesign({ state, run, update, api, denied }),
    get ended() { return ended; },
    invalidateRead(reason, notice = "") {
      if (ended) return;
      if (reason === "verify") return verify();
      update({ comparison: reason, notice });
    },
    get state() { return state; },
    move() {
      if (state.view && !state.designOpen && !state.dirty && !state.blocked && state.busy !== "save") update({ dirty: true, notice: "" });
    },
  };
}

const progress = {
  list: "Loading diagrams…", inspect: "Inspecting the current source…", open: "Opening the saved diagram…",
  compare: "Checking the current source…", save: "Saving layout…", remove: "Deleting the saved diagram…",
  verify: "Checking access…", designReview: "Reviewing changes…",
  designLoad: "Loading design…", designSave: "Validating and saving design…", designExport: "Preparing download…",
};

export function snapshotStatus(state) {
  if (state.busy) return progress[state.busy];
  if (state.blocked || (!state.view && state.notice)) return state.notice;
  if (!state.view) return "Return to Workspaces to choose a source or open a saved diagram.";
  const warnings = state.view.catalog.warnings?.length;
  const status = comparisonLabels.get(state.comparison) || (!state.live
    ? comparisonLabels.get("unavailable") : "Saved diagram · Current schema not checked.");
  return [
    state.pendingReview?.warning, state.notice, status, warnings ? `${warnings} coverage ${warnings === 1 ? "warning" : "warnings"} in Details.` : "",
    state.conflict && (state.view.canDesign ? "Workspace changed or save unconfirmed. Reopen the diagram or reload in Design."
      : "Workspace changed or save unconfirmed. Reopen the diagram to check your layout."),
    state.dirty ? "Unsaved layout." : "",
  ].filter(Boolean).join(" ");
}

export function savedDiagramRows(state, open, remove, confirm) {
  const labels = sourceDescriptions(state.workspaces.filter(grantedDiagram));
  return state.workspaces.map(entry => {
    const revoked = entry.access === "revoked";
    const label = labels.get(entry.id);
    const title = revoked ? "Access revoked" : label.name;
    const source = revoked ? entry.id : `${label.engine} · ${label.source} · ${entry.fingerprint.slice(0, 12)}`;
    const summary = element("div", { className: "workspace-summary" }, [
      element("strong", { text: title }), element("span", { text: source }),
      element("small", { text: revoked ? "Saved diagram" : `Saved diagram · ${formatTimestamp(entry.updatedAt)}` }),
    ]);
    const actions = element("div", { className: "workspace-actions" });
    const target = `${title}, ${source}`;
    if (!revoked) {
      const button = element("button", { type: "button", className: "ui-button compact", text: "Open",
        attrs: { "aria-label": `Open saved diagram ${target}`, "aria-haspopup": "dialog" } });
      button.addEventListener("click", () => open(entry));
      actions.append(button);
    }
    const discard = createIconButton({ icon: "delete", className: "compact danger",
      label: revoked ? `Delete revoked diagram ${entry.id}` : `Delete saved diagram ${target}`, tooltip: "Delete diagram" });
    const pending = workspaceReview(state.actorId, entry);
    discard.disabled = Boolean(pending);
    if (pending) summary.append(element("small", { text: pending.reviewId && !revoked
      ? "Pending change · Open the diagram and choose Check outcome." : pending.warning }));
    discard.addEventListener("click", () => confirm({
      title: revoked ? "Delete revoked diagram?" : "Delete saved diagram?",
      message: `${target}. This removes your saved catalog, layout and personal design. The source database stays intact.`,
      label: "Delete diagram", callback: () => remove(entry),
    }));
    actions.append(discard);
    const icon = createIconElement("database");
    icon.classList.add("ui-leading-icon");
    const card = element("article", { className: "workspace-row connected" }, [icon, summary, actions]);
    return { id: entry.id, card, text: `${target} Saved diagram` };
  });
}

export function bindSnapshotWorkspaces({ openDialog, askConfirmation, workingAssistant, onInventory }) {
  const get = id => document.getElementById(`snapshot-${id}`);
  const manager = document.getElementById("workspaces-dialog");
  const dialog = get("dialog");
  const query = get("query");
  let diagram = null;
  let clearConfirmation = null;
  let origin = null;
  const session = createSnapshotSession(snapshotApi, render);
  const design = bindSnapshotDesign(session, confirmSnapshot);
  const review = bindWorkingReview(session);
  const changes = bindWorkingChanges(session, { openDialog, confirm: confirmSnapshot, leave, workingAssistant });
  const reads = bindSnapshotReads({
    workspace: () => dialog.open && origin && !document.hidden && canReadSnapshot(session.state, origin === query ? "canQuery" : "canBrowse")
      ? session.state.view.workspace : null,
    invalidate: session.invalidateRead, canExport: () => canReadSnapshot(session.state, "canExport"),
    canExplain: () => canReadSnapshot(session.state, "canExplain"),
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
    if (!view && clearConfirmation && (dialog.open || !state.workspaces.length)) {
      clearConfirmation();
      document.getElementById("confirm-dialog").close();
    }
    const browse = canReadSnapshot(state, "canBrowse");
    const live = origin && origin !== query ? browse : canReadSnapshot(state);
    const previous = origin;
    if (!view || (visible && !live && origin && (origin !== query || !reads.hasDraft))) {
      origin = null;
      reads.close(!view);
    } else if (origin && !visible) reads.pause();
    const data = Boolean(origin && visible);
    const resuming = data && get("data").hidden && get("data-title").textContent;
    if (!dialog.open || session.ended) {
      const entries = manager.open && !session.ended && !busy
        ? savedDiagramRows(state, showSaved, session.remove, confirmSnapshot) : [];
      onInventory({ entries, busy: Boolean(busy), message: busy ? progress[busy] : state.notice });
    }
    dialog.classList.toggle("has-diagram", Boolean(view));
    get("title").textContent = visible ? view.workspace.name : "Database diagrams";
    get("generation").textContent = visible ? sourceCaption(view.workspace) : "Managed files";
    get("status").textContent = snapshotStatus(state);
    get("reload").hidden = Boolean(view && state.live) && !blocked;
    get("reload").disabled = Boolean(busy);
    get("back").hidden = !view;
    get("back").title = data || state.designOpen ? "Back to diagram" : "Back to workspaces";
    get("back").setAttribute("aria-label", get("back").title);
    get("back").disabled = get("close").disabled = busy === "save" || busy === "designSave" || busy === "remove";
    get("toolbar").hidden = data || designing;
    get("open-design").hidden = !visible || !view.canDesign || data || state.designOpen;
    get("open-design").disabled = Boolean(busy);
    get("design-label").textContent = drafts ? "Design draft" : "Design";
    query.hidden = !visible || (!snapshotReadGranted(state) && !reads.hasDraft);
    query.disabled = Boolean(busy || (!live && !reads.hasDraft));
    get("query-label").textContent = reads.hasDraft ? "Query draft" : "Query";
    get("compare").hidden = !visible || !state.live;
    get("compare").setAttribute("aria-disabled", String(Boolean(busy)));
    get("save").hidden = !visible;
    get("save").disabled = Boolean(busy) || !state.dirty || state.conflict;
    get("diagram").hidden = !visible || data || state.designOpen;
    get("data").hidden = !data;
    const notice = [state.pendingReview?.warning, state.notice].filter(Boolean).join(" ");
    design.render({ ...state, notice }, designing);
    review(state, designing);
    changes.render();
    if (visible && !diagram) diagram = createSnapshotDiagram(session.move, showData);
    if (!view || (visible && !state.designOpen)) diagram?.show(view);
    diagram?.setLive(browse);
    diagram?.setSaving(busy === "save");
    if (data) reads.resume(live ? "" : `Live reads unavailable. ${snapshotStatus(state)}`);
    if (resuming) get("data-title").focus();
    if (previous && !origin) (visible ? get("canvas") : get("reload")).focus();
  }

  function showData(opener, table = null) {
    const state = session.state;
    if (!dialog.open || document.hidden || origin || state.designOpen || !state.view || state.busy || state.blocked) return;
    if (!canReadSnapshot(state, table ? "canBrowse" : "canQuery") && (table || !reads.hasDraft)) return;
    origin = opener;
    render(state);
    reads.open(table, state.view.workspace);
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
      message: [layout && "Your unsaved card positions will be lost.", reads.hasDraft && "Your query will be cleared.",
        definitions && "Your unsaved definitions will be lost.", "Saved work stays intact."].filter(Boolean).join(" "),
      label: `Discard ${draft}`, cancelLabel: "Keep editing", callback: action,
    });
  }

  function close() {
    leave(() => {
      if (session.state.view || session.state.busy) session.close();
      dialog.close();
    });
  }

  function dismiss() {
    if (changes.dismiss()) return;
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
  function showSaved(entry) {
    if (!manager.open || dialog.open || document.hidden || session.ended
        || session.state.busy || !session.state.workspaces.includes(entry)) return;
    openDialog(dialog);
    session.open(entry);
  }
  get("reload").addEventListener("click", () => session.state.view ? session.verify() : close());
  get("open-design").addEventListener("click", () => {
    if (dialog.open && !document.hidden && !origin) session.openDesign();
  });
  query.addEventListener("click", () => showData(query));
  get("back").addEventListener("click", () => {
    if (get("data").hidden && !session.state.designOpen) close();
    else returnToDiagram();
  });
  get("close").addEventListener("click", close);
  get("compare").addEventListener("click", session.compare);
  get("save").addEventListener("click", () => diagram && session.save(diagram.positions()));
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    dismiss();
  });
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    if (!manager.open || document.hidden) session.close();
    else session.refresh();
  });
  manager.addEventListener("close", () => {
    if (!manager.open && !dialog.open && session.state.busy !== "remove") session.close();
  });
  document.addEventListener("visibilitychange", () => {
    if (!dialog.open) return;
    if (document.hidden) {
      reads.pause();
      if (session.state.designOpen) render(session.state);
      else changes.render();
    } else session.verify();
  });
  window.addEventListener("pagehide", () => {
    if (dialog.open) dialog.close();
    session.close();
  });
  return {
    refresh(sources) { if (!dialog.open && session.state.busy !== "remove") return session.refresh(sources); },
    inspect(profile) {
      if (dialog.open || session.ended || session.state.busy === "remove") return;
      openDialog(dialog);
      session.inspect(profile);
    },
    close: dismiss,
    get isOpen() { return dialog.open; },
    get hasDraft() { return session.state.dirty || reads.hasDraft || changes.dirty || Boolean(session.state.design?.drafts.size); },
  };
}
