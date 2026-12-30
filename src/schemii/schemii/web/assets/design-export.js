import { element } from "#common/dom.js";
import { confirmAction } from "#common/confirmation.js";
import { createIconElement, downloadContent } from "#common/ui.js";

function action(text, name) {
  const icon = createIconElement(name);
  icon.classList.add("ui-leading-icon");
  return element("button", { type: "button", hidden: true }, [icon, text]);
}

// Portable and recovery files use the same media type but carry the full design.
function matchesHandoff(file, revision) {
  if (file.fileName !== `schemii-handoff-r${revision}.json`) return false;
  try {
    const handoff = JSON.parse(file.content);
    return handoff?.format === "schemii_handoff" && handoff.designRevision === revision;
  } catch {
    return false;
  }
}

export function bindDesignExport({
  state, elements, signal, api, tableEditor, inspectorPane, setLayer, showToast, errorToast,
}) {
  const { downloadCatalogButton: json, downloadCatalogLabel, exportDesignSqlButton: sql } = elements;
  const trigger = json.closest("details").querySelector("summary");
  const handoff = action("Schema handoff", "schemas");
  handoff.setAttribute("aria-haspopup", "dialog");
  const saveJson = action("Save then export JSON", "save");
  const saveSql = action("Save then export SQL", "save");
  const stop = action("Cancel download", "stop");
  sql.after(handoff, saveJson, saveSql, stop);
  let pending = null;

  // Cancelling a download must never interrupt a save already sent to the server.
  function cancel() {
    pending?.controller.abort();
    pending = null;
  }

  function update() {
    const { design, activeWorkspace, catalogLoading, historySubmitting, designSubmitting } = state;
    if (pending && (pending.workspaceId !== activeWorkspace?.id || catalogLoading || historySubmitting
        || (pending.design && (design !== pending.design || designSubmitting)))) cancel();
    const busy = Boolean(pending || catalogLoading || historySubmitting || designSubmitting);
    const revision = design ? `saved revision ${design.revision}${tableEditor.hasDraft ? " only" : ""}` : "";
    downloadCatalogLabel.textContent = design ? `JSON · ${revision}` : "Download design JSON";
    sql.lastChild.textContent = design ? `SQL · ${revision}` : "Export design SQL";
    handoff.hidden = !design;
    if (design) handoff.lastChild.textContent = `Schema handoff · ${revision}`;
    json.disabled = busy;
    sql.disabled = handoff.disabled = busy || !design;
    saveJson.hidden = saveSql.hidden = !design || !tableEditor.hasDraft;
    saveJson.disabled = saveSql.disabled = busy || elements.saveInspectorTableButton.disabled;
    if (!pending && document.activeElement === stop) trigger.focus({ preventScroll: true });
    stop.hidden = !pending;
  }

  async function download(format, save) {
    const workspaceId = state.activeWorkspace?.id;
    if (!workspaceId || !state.design) {
      showToast("No schema workspace is loaded. Open a workspace first.");
      return;
    }
    if (pending || state.catalogLoading || state.designSubmitting || state.historySubmitting) return;
    const request = { workspaceId, design: save ? null : state.design, controller: new AbortController() };
    pending = request;
    trigger.focus({ preventScroll: true });
    update();
    try {
      if (save) {
        if (state.activeLayer !== "tables") setLayer("tables");
        inspectorPane.reveal({ expand: true });
        request.design = await tableEditor.save();
        if (pending !== request) return;
        if (!request.design) {
          const problem = elements.inspectorTableStatus.querySelector(".error-panel");
          if (problem && document.activeElement === trigger) {
            problem.tabIndex = -1;
            problem.focus();
          }
          return;
        }
      }
      const design = request.design;
      const current = () => pending === request && state.activeWorkspace?.id === workspaceId && state.design === design;
      if (!current()) return;
      if (design.workspaceId !== workspaceId || !Number.isSafeInteger(design.revision)) {
        throw new Error("Refresh the saved design before downloading");
      }
      const revision = design.revision;
      async function confirmDownload(options) {
        const approved = await confirmAction({
          ...options, destructive: false, busyLabel: "Preparing…",
          onConfirm: () => {}, signal: request.controller.signal,
        });
        if (!current()) return false;
        if (!approved) showToast("Download cancelled.");
        return approved;
      }
      const isHandoff = format === "schemii_handoff";
      if (isHandoff && !await confirmDownload({
        title: `Schema handoff · saved revision ${revision}`,
        message: (tableEditor.hasDraft ? "Unsaved edits are excluded. " : "")
          + "This redacted JSON lists objects, relationships and creation order for an empty schema. It omits SQL and data.",
        details: "Schema names remain visible. Check them before sharing. The file grants no access. Deployment requires a fresh review and separate approval at the destination.",
        confirmLabel: "Download handoff",
      })) return;
      const type = isHandoff || format === "schemii_portable" ? "JSON" : "SQL";
      showToast(`Preparing ${isHandoff ? "schema handoff" : type} for revision ${revision}…`);
      const fetchFile = format => api.exportDesign(workspaceId, { expectedDesignRevision: revision, format },
        { signal: request.controller.signal });
      let file;
      try {
        file = await fetchFile(format);
      } catch (error) {
        if (!current()) return;
        if (format !== "schemii_portable" || !["invalid_design_file", "design_file_limit"].includes(error.code)) throw error;
        if (!await confirmDownload({
          title: "Portable export unavailable", message: error.message,
          details: `Recovery JSON keeps the design from revision ${revision} for manual reference. It cannot be imported and omits source warnings.`,
          confirmLabel: "Download recovery JSON",
        })) return;
        file = await fetchFile("schemii_json");
      }
      if (!current()) return;
      if (file?.workspaceId !== workspaceId || file.designRevision !== revision
          || file.mediaType !== `application/${type.toLowerCase()}` || typeof file.content !== "string" || !file.fileName
          || (isHandoff && !matchesHandoff(file, revision))) {
        throw new Error("The download did not match the selected format or revision. Refresh the design and try again");
      }
      downloadContent(file.content, file.fileName, file.mediaType);
      showToast(`${isHandoff ? "Schema handoff" : type} for design revision ${revision} downloaded.`);
    } catch (error) {
      if (pending !== request) return;
      if (error.code === "design_conflict") {
        showToast("The saved design changed. Refresh the design and review the new revision before exporting.", { error: true });
      } else errorToast(error);
    } finally {
      if (pending === request) {
        pending = null;
        update();
      }
    }
  }

  for (const [button, saveButton, format] of [[json, saveJson, "schemii_portable"], [sql, saveSql, "postgresql_sql"]]) {
    button.addEventListener("click", () => download(format, false), { signal });
    saveButton.addEventListener("click", () => download(format, true), { signal });
  }
  handoff.addEventListener("click", () => download("schemii_handoff", false), { signal });
  stop.addEventListener("click", () => {
    cancel();
    trigger.focus({ preventScroll: true });
    update();
    showToast("Download cancelled.");
  }, { signal });
  signal.addEventListener("abort", () => {
    cancel();
    for (const button of [handoff, saveJson, saveSql, stop]) button.remove();
  }, { once: true });

  return { update };
}
