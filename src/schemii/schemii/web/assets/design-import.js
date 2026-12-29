import { element, replace } from "#common/dom.js";
import { createLatestRequestController } from "./request-coordinator.js";

const limit = 4 * 1024 * 1024;
const tooLarge = "This file is too large. Choose a design JSON file up to 4 MiB.";
const fields = ["tables", "columns", "relationships", "keys", "checks", "indexes", "functions", "views", "triggers", "types"];

async function readDesign(file) {
  if (file.size > limit) throw new Error(tooLarge);
  let bytes;
  try {
    bytes = await file.arrayBuffer();
  } catch {
    throw new Error("Could not read this file. Check access or choose a local copy.");
  }
  let content;
  try {
    // Preserve even an initial BOM. The server reviews and confirms the same text.
    content = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  } catch {
    throw new Error("This file is not UTF-8. Re-export the design as JSON and choose that file.");
  }
  if (!content.trim()) throw new Error("This file is empty. Choose a Schemii design JSON export.");
  return content;
}

function preview({ dialect, formatVersion, designRevision, counts, warnings }) {
  const summary = element("section", { className: "design-import-summary", attrs: { "aria-label": "Import preview" } });
  summary.append(element("strong", { text: `${dialect.engine} dialect v${dialect.version} · Revision ${designRevision} · JSON v${formatVersion}` }));
  const objects = fields.filter(key => counts[key] > 0);
  if (objects.length) {
    summary.append(element("dl", {}, objects.map(key => element("div", {}, [
      element("dt", { text: key[0].toUpperCase() + key.slice(1) }),
      element("dd", { text: counts[key] }),
    ]))));
  } else summary.append(element("p", { text: "Empty design · No schema objects" }));
  if (warnings.length) summary.append(element("div", { className: "design-import-warnings" }, [
    element("strong", { text: "Import warnings" }),
    element("ul", {}, warnings.map(text => element("li", { text }))),
  ]));
  return summary;
}

function validateReview(review) {
  if (review?.formatVersion !== 2 || typeof review.dialect?.engine !== "string" || !Number.isInteger(review.dialect.version)
      || !Number.isInteger(review.designRevision) || typeof review.name !== "string" || !review.name.trim()
      || [...review.name].length > 128 || review.name.trim() !== review.name
      || typeof review.reviewDigest !== "string" || !review.reviewDigest
      || !Array.isArray(review.warnings) || !review.warnings.every(text => typeof text === "string")
      || !fields.every(key => Number.isSafeInteger(review.counts?.[key]) && review.counts[key] >= 0)) {
    throw new Error("The preview is incomplete. Review the file again before importing.");
  }
}

function rejection(error) {
  if (error.status === 413 && error.code !== "design_file_limit") return tooLarge;
  if (error.status === 422) return `${error.message} Choose another file or re-export the design as JSON.`;
  return error.message;
}

function localDesign(workspace) {
  return typeof workspace?.id === "string" && workspace.id
    && !workspace.connectionId && !workspace.database && !workspace.namespace;
}

function importLookup(name, existing, savedId) {
  return {
    name,
    matches: item => localDesign(item) && (savedId ? item.id === savedId : item.name === name && !existing.has(item.id)),
    status: savedId ? "Saved import" : "Import unconfirmed",
    description: savedId ? "Imported local design" : "Possible match · Local design",
    empty: savedId ? "Saved design not listed yet" : "No new local match yet",
  };
}

function button(text, primary = false) {
  return element("button", { type: "button", text, className: primary ? "ui-button primary" : "ui-button" });
}

function controls() {
  const dialog = element("dialog", { className: "ui-dialog design-import", attrs: { "aria-labelledby": "design-import-title" } });
  const file = element("input", { type: "file", attrs: {
    accept: ".json,application/json", autofocus: "", "aria-label": "Design JSON file", "aria-describedby": "design-file-help",
  } });
  const clear = button("Clear file");
  const name = element("input", { type: "text", attrs: { autocomplete: "off", required: "" } });
  const label = element("label", { className: "ui-named-action__label" }, ["New workspace name", name]);
  const result = element("div", { attrs: { "aria-live": "polite" } });
  const status = element("div", { attrs: { role: "status", tabindex: -1 } });
  const cancel = button("Cancel");
  const review = button("Review again", true);
  const confirm = button("Create local design", true);
  const files = element("div", { className: "design-import-files" }, [
    element("span", { text: "Design JSON · UTF-8 · Up to 4 MiB", attrs: { id: "design-file-help" } }), file, clear,
  ]);
  dialog.append(element("article", { className: "ui-dialog__shell" }, [
    element("header", { className: "ui-dialog__head" }, [
      element("div", {}, [
        element("h2", { text: "Import design JSON", attrs: { id: "design-import-title" } }),
        element("p", { text: "Create a local copy without data or connections. The original design stays unchanged." }),
      ]),
    ]),
    element("div", { className: "design-import-body" }, [files, label, result, status]),
    element("footer", { className: "ui-dialog__actions" }, [cancel, review, confirm]),
  ]));
  return { dialog, file, files, clear, name, label, result, status, cancel, review, confirm };
}

export function bindDesignImport({
  api, state, signal, dialog: manager, openDialog, navigationIssue, flushLayoutBeforeTransition, remember, openWorkspace, loadWorkspaces,
}) {
  const trigger = document.getElementById("workspace-import");
  let active;
  const close = () => { active?.close(); active = null; };
  manager.addEventListener("close", () => { if (!manager.open) close(); }, { signal });
  signal?.addEventListener("abort", close, { once: true });
  trigger.addEventListener("click", () => {
    if (manager.open && !active?.open) show();
  }, { signal });
  return close;

  function show() {
    const { dialog, file, files, clear, name, label, result, status, cancel, review, confirm } = controls();
    const requests = createLatestRequestController();
    active = dialog;
    const current = () => dialog.open && manager.open && !signal?.aborted;
    let content, reviewed, find;
    const originalId = state.activeWorkspace?.id;
    let traversed = false;
    const onNavigate = () => { traversed = true; };
    const navigated = () => traversed || state.activeWorkspace?.id !== originalId;

    function reset(keepFile = false) {
      requests.cancel();
      content = reviewed = null;
      if (!keepFile) file.value = "";
      name.value = status.textContent = "";
      name.disabled = review.disabled = false;
      name.setCustomValidity("");
      clear.hidden = label.hidden = review.hidden = confirm.hidden = true;
      replace(result);
    }

    function needsReview(message) {
      reviewed = null;
      replace(result);
      confirm.hidden = true;
      review.hidden = false;
      status.textContent = message;
    }

    async function inspect(selected) {
      const request = requests.begin();
      const live = () => current() && request.isCurrent();
      clear.hidden = false;
      name.disabled = review.disabled = true;
      status.textContent = selected ? "Reading file…" : "Reviewing design…";
      try {
        if (selected) {
          const text = await readDesign(selected);
          if (!live()) return;
          content = text;
        }
        const body = label.hidden ? { content } : { content, name: name.value.trim() };
        status.textContent = "Reviewing design…";
        const response = await api.reviewDesignImport(body, { signal: request.signal });
        if (!live()) return;
        validateReview(response);
        replace(result, preview(response));
        reviewed = response;
        name.value = response.name;
        label.hidden = confirm.hidden = false;
        review.hidden = true;
        status.textContent = "";
      } catch (error) {
        if (!live()) return;
        if (!content || error.status === 413 || (error.status === 422 && label.hidden)) {
          reset();
          status.textContent = rejection(error);
          file.focus();
          return;
        }
        needsReview(rejection(error));
      } finally {
        request.finish();
        if (live()) {
          name.disabled = review.disabled = false;
          (reviewed ? name : review).focus();
        }
      }
    }

    function updateName() {
      const value = name.value.trim();
      name.setCustomValidity(!value ? "Enter a workspace name."
        : [...value].length > 128 ? "Use up to 128 characters." : "");
      needsReview("Review the new name before creating this design.");
    }

    async function create() {
      if (!reviewed || confirm.disabled || !current()) return;
      if (name.value.trim() !== reviewed.name) return updateName();
      const { name: workspaceName, reviewDigest } = reviewed;
      const existing = new Set(state.workspaces.map(item => item.id));
      existing.add(originalId);
      let sent = false, savedId;

      // Once a write might have succeeded, the only next step is a read.
      function locate(message) {
        reset();
        find = importLookup(workspaceName, existing, savedId);
        files.hidden = true;
        cancel.textContent = "Show saved designs";
        status.textContent = message;
      }

      function blocked() {
        const issue = navigationIssue()
          || (navigated() && "Your workspace changed. Cancel and review the file in the current workspace.");
        if (issue) status.textContent = issue;
        return issue;
      }

      file.disabled = clear.disabled = name.disabled = cancel.disabled = confirm.disabled = true;
      status.textContent = "Checking saved designs…";
      status.focus();
      const request = requests.begin();
      try {
        if (blocked()) return;
        // The picker's startup list can be stale, incomplete or still loading.
        const before = await api.listWorkspaces({ signal: request.signal });
        if (!current() || blocked()) return;
        if (!Array.isArray(before) || before.some(item => typeof item?.id !== "string" || !item.id)) {
          status.textContent = "Could not check saved designs. Try again before importing.";
          return;
        }
        for (const item of before) existing.add(item.id);
        status.textContent = "Checking current workspace…";
        const flushed = await flushLayoutBeforeTransition();
        if (!current() || blocked()) return;
        if (!flushed) {
          status.textContent = "Save or reload the current layout first.";
          return;
        }
        status.textContent = "Creating local design…";
        sent = true;
        const workspace = await api.confirmDesignImport({
          content, name: workspaceName, reviewDigest, confirm: true,
        }, { signal: request.signal });
        if (!current()) return;
        if (!localDesign(workspace) || workspace.name !== workspaceName || existing.has(workspace.id)) {
          return locate(`Could not verify a new local design. Check Saved designs for “${workspaceName}” before importing again.`);
        }
        savedId = workspace.id;
        remember(workspace);
        status.textContent = "Opening design…";
        if (!navigated() && await openWorkspace(workspace)) {
          if (current()) { dialog.close(); manager.close(); }
        } else if (current()) locate(`Saved “${workspaceName}”. Open it from Saved designs when you’re ready.`);
      } catch (error) {
        if (!current()) return;
        if (savedId) locate(`Saved “${workspaceName}”, but it could not open. Find it in Saved designs.`);
        else if (!sent) status.textContent = error.message;
        else if (error.code === "design_already_imported") locate(error.message);
        else if (error.status === 413) {
          reset();
          status.textContent = rejection(error);
        } else if ([401, 403, 409, 422].includes(error.status)) needsReview(rejection(error));
        else locate(`Import could not be confirmed. Check Saved designs for “${workspaceName}” before importing again.`);
      } finally {
        request.finish();
        if (current()) {
          file.disabled = clear.disabled = name.disabled = cancel.disabled = confirm.disabled = false;
          (find ? cancel : reviewed ? confirm : review.hidden ? file : review).focus();
        }
      }
    }

    reset();
    file.addEventListener("change", () => {
      const selected = file.files[0];
      reset(Boolean(selected));
      if (selected) void inspect(selected);
    });
    clear.addEventListener("click", () => { reset(); file.focus(); });
    name.addEventListener("input", updateName);
    name.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing && !review.hidden) review.click();
    });
    review.addEventListener("click", () => {
      if (content && (label.hidden || name.reportValidity())) void inspect();
    });
    confirm.addEventListener("click", create);
    cancel.addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", event => { if (cancel.disabled) event.preventDefault(); });
    window.addEventListener("popstate", onNavigate);
    document.body.append(dialog);
    openDialog(dialog);
    dialog.addEventListener("close", () => {
      window.removeEventListener("popstate", onNavigate);
      reset();
      dialog.remove();
      if (active !== dialog) return;
      active = null;
      if (find && manager.open && !signal?.aborted) void loadWorkspaces({ find });
    }, { once: true });
  }
}
