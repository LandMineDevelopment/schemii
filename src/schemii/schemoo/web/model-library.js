import { requestJson } from "#common/http.js";
import { element } from "#common/dom.js";
import { createIconButton } from "#common/ui.js";
import { confirmModelDeletion } from "./model-deletion.js";
export { confirmModelDeletion } from "./model-deletion.js";
import { namedAction } from "#common/named-action.js";
import { modelSelect, disposeSelects } from "./select.js";
import { offerAssistant } from "#common/model-creation.js";
import { labeledSources, matchesCatalog, modelSource, sourceLabel } from "#common/model-source.js";
import { modelFromCatalog } from "./model-draft.js";
import { sourceSelection } from "./source-selection.js";

const API = "/api/v1/schemoo";

let libraryRequest;
const refreshActions = new Set();
export function refreshModelLibraryActions() {
  if (!document.getElementById("model-library")?.open) return;
  for (const refresh of refreshActions) refresh();
}
export async function openModelLibrary(onOpen, options = {}) {
  const { confirmOpen = () => true, onDeleted = () => {}, canWrite = () => true, onAssistant = null } = options;
  libraryRequest?.abort();
  libraryRequest = new AbortController();
  const { signal } = libraryRequest;
  refreshActions.clear();
  const dialog = document.getElementById("model-library"), content = document.getElementById("library-content");
  const disposeLibrary = () => {
    libraryRequest.abort();
    refreshActions.clear();
    disposeSelects(content);
  };
  // The close event is queued. Abort before a ready catalog can replace
  // the draft, retaining close as a fallback for older dialog implementations.
  dialog.addEventListener("beforetoggle", event => {
    if (event.newState === "closed") disposeLibrary();
  }, { signal });
  dialog.addEventListener("close", () => { if (!dialog.open) disposeLibrary(); }, { signal });
  const loading = element("p", { text: "Loading your models and connections…", attrs: { role: "status" } });
  const alert = element("p", { className: "warning", attrs: { role: "alert" } });
  disposeSelects(content);
  content.replaceChildren(alert, loading);
  if (!dialog.open) {
    // Native dialog dismissal restores its invoker, including on initial load.
    document.getElementById("open-models").focus({ preventScroll: true });
    dialog.showModal();
  }
  try {
    const [{ models }, discovery] = await Promise.all([requestJson(`${API}/models`, { signal }),
      requestJson("/api/v1/connections/discovery?product=schemoo", { signal })]);
    const sources = labeledSources(discovery.connections);
    const connections = sources.filter(modelSource);
    if (signal.aborted || !dialog.open) return;
    loading.remove();
    const status = element("p", { className: "hint", attrs: { role: "status" } });
    let selection = 0;
    const choose = async (model, created = false, inspected) => {
      if (signal.aborted || !dialog.open) return;
      let ticket = selection;
      try {
        // A declined choice must leave the accepted request and its feedback together.
        if (!confirmOpen()) return;
        ticket = ++selection;
        alert.textContent = "";
        status.textContent = `Opening ${model.name}…`;
        const description = connections.find(item => item.profile.id === model.connectionId) ?? null;
        const opened = await onOpen(model.id, { source: model, created: created ? model : null, inspected, signal, description });
        if (signal.aborted || !dialog.open || ticket !== selection) return;
        if (opened !== false) dialog.close();
        else status.textContent = "";
      } catch (error) {
        if (signal.aborted || !dialog.open || ticket !== selection) return;
        status.textContent = "";
        alert.textContent = created ? `“${model.name}” was saved but could not be opened. ${error.message}` : error.message;
        dialog.scrollTop = 0;
      }
    };
    const saved = element("div");
    content.append(saved);
    const list = element("div", { className: "model-list" });
    const refresh = createIconButton({ icon: "refresh", label: "Refresh models" });
    refresh.title = "Refresh models";
    refresh.onclick = () => openModelLibrary(onOpen, options);
    const heading = element("div", { className: "model-list-heading" }, [element("h3", { text: "Your saved models" }), refresh]);

    // A committed write belongs to the library even if another selection
    // wins the open. Retain only its summary for later, fresh opens.
    function showSaved(model, ticket, inspected) {
      if (signal.aborted || !dialog.open) return;
      const { definition, layout, explore, ...summary } = model;
      if (!models.length) {
        list.replaceChildren();
        saved.replaceChildren(heading, list);
      }
      models.unshift(summary);
      list.prepend(modelRow(summary));
      if (ticket !== selection) return;
      list.scrollTop = 0;
      return choose(model, true, inspected);
    }

    function modelRow(model) {
      const source = sources.find(item => item.profile.id === model.connectionId && item.database === model.database);
      const state = !source ? "" : !source.available ? " · Unavailable" : modelSource(source) ? "" : " · Preview unsupported";
      const label = sourceLabel(source, model);
      const target = `${model.name}, ${label}`;
      const button = element("button", { type: "button", className: "model-option" }, [
        element("strong", { text: model.name }), element("small", { text: `${label} · revision ${model.revision}${state}` }),
      ]);
      const remove = createIconButton({ icon: "delete", label: `Delete model ${target}`, tooltip: "Delete model", className: "model-option-delete danger" });
      const duplicate = createIconButton({ icon: "copy", label: `Duplicate model ${target}`, tooltip: "Duplicate model", className: "model-option-copy" });
      const refreshRow = () => {
        remove.disabled = duplicate.disabled = !canWrite(model);
      };
      refreshRow();
      refreshActions.add(refreshRow);
      const row = element("div", { className: "model-list-row" }, [button, duplicate, remove]);
      let copying = false;
      duplicate.onclick = async () => {
        if (copying || !canWrite(model)) return;
        // Keep the invoking button focusable so closing the naming dialog
        // restores keyboard focus. The modal and guard prevent re-entry.
        const ticket = selection;
        copying = true;
        let copied = null;
        try {
          const names = new Set(models.map(item => item.name.toLocaleLowerCase()));
          let initial = `${model.name.slice(0, 123)} copy`;
          for (let n = 2; names.has(initial.toLocaleLowerCase()); n++) {
            const suffix = ` copy ${n}`; initial = model.name.slice(0, 128 - suffix.length) + suffix;
          }
          await namedAction({ title: "Duplicate model", initial, inputLabel: "New model name", submitLabel: "Create copy", busyLabel: "Copying…", allowRetry: false,
            description: `Copy “${model.name}” from ${label}. Includes aliases, filters, calculations, layout and previews. Save pending edits first. The copy uses the same connection and excludes source data, credentials, results and chat history.`,
            onSave: async name => {
              if (!canWrite(model)) throw new Error("Wait for the current operation to finish, then reopen this dialog.");
              try {
                copied = await requestJson(`${API}/models/${encodeURIComponent(model.id)}/duplicate`, { method: "POST", body: {
                  name, expectedRevision: model.revision, expectedLayoutRevision: model.layoutRevision, expectedExploreRevision: model.exploreRevision,
                }, timeoutMs: 30000 });
              } catch (error) {
                error.message += " Close this dialog and refresh the model list before trying again, to check whether a copy was created or the source changed.";
                throw error;
              }
            },
          });
          if (copied) await showSaved(copied, ticket);
        } catch (error) {
          if (!signal.aborted && ticket === selection) status.textContent = error.message;
        } finally { copying = false; duplicate.disabled = !canWrite(model); }
      };
      let deleting = false;
      button.onclick = () => choose(model);
      remove.onclick = async () => {
        if (!canWrite(model) || remove.disabled || deleting) return;
        deleting = true;
        try {
          if (!await confirmModelDeletion(model, label)) return;
          refreshActions.delete(refreshRow);
          models.splice(models.indexOf(model), 1);
          row.remove(); status.textContent = `Deleted “${model.name}”. Source data is unchanged.`;
          if (!list.children.length) list.append(element("p", { className: "hint", text: "No saved models remain. Create a model below to get started." }));
          await onDeleted(model);
          if (dialog.open) (list.querySelector("button") || refresh).focus();
        } catch (error) { status.textContent = error.message; }
        finally { deleting = false; remove.disabled = !canWrite(model); }
      };
      return row;
    }

    if (models.length) {
      for (const model of models) list.append(modelRow(model));
      saved.append(heading, list);
    } else saved.append(heading, element("p", { className: "hint", text: "No saved models yet. Creating a model leaves the source database unchanged." }));
    if (!connections.length) {
      const message = discovery.connections.some(item => !item.available)
        ? "Your saved sources are unavailable. Reopen Models to reconnect."
        : discovery.connections.length ? "These sources do not support modeling with your current access."
        : "No sources available for modeling. Add a connection in Schemii or ask for access.";
      content.append(element("p", { text: message }), element("a", { text: "Open Schemii", attrs: { href: "/" } }), status);
      return;
    }
    if (!models.length && onAssistant) void offerAssistant(saved, () => { dialog.close(); onAssistant(); }, signal);
    const form = element("form", { className: "model-create-form" });
    const name = element("input", { attrs: { "aria-label": "Model name", maxlength: "128", required: "", placeholder: "Organization model" } });
    name.oninput = () => name.setCustomValidity("");
    let source, namespace = "", namespaceRequest, lastSelection;
    const namespaceHost = element("div");
    const create = element("button", { type: "submit", className: "ui-button primary", text: "Choose tables and fields" });
    const refreshCreate = () => { create.disabled = !namespace || !canWrite(); };
    refreshActions.add(refreshCreate);
    refreshCreate();
    const connection = modelSelect("Source connection", [["", "Choose connection"], ...connections.map(item => [item.profile.id, item.title])], "", async value => {
      source = connections.find(item => item.profile.id === value);
      namespace = ""; refreshCreate();
      namespaceRequest?.abort();
      status.textContent = "";
      disposeSelects(namespaceHost); namespaceHost.replaceChildren();
      if (!source) return;
      if (source.namespace) {
        namespace = source.namespace;
        namespaceHost.append(element("p", { className: "hint", text: `Schema · ${namespace}` }));
        refreshCreate();
        return;
      }
      namespaceRequest = new AbortController();
      const lookup = AbortSignal.any([signal, namespaceRequest.signal]);
      status.textContent = "Loading visible schemas…";
      try {
        const data = await requestJson(`/api/v1/connections/${encodeURIComponent(value)}/namespaces?product=schemoo`, { timeoutMs: 30000, signal: lookup });
        if (lookup.aborted) return;
        if (data.connectionId !== value || data.connectionRevision !== source.profile.revision)
          throw new Error("This connection changed. Refresh models and choose the source again.");
        const available = data.namespaces.filter(n => !n.system);
        namespaceHost.append(modelSelect("Source schema", [["", "Choose schema"], ...available.map(n => [n.name, n.name])], "", value => { namespace = value; refreshCreate(); }));
        status.textContent = available.length ? "" : "No accessible non-system schemas on this connection.";
      } catch (error) { if (!lookup.aborted) status.textContent = error.message; }
    });
    form.append(element("h3", { text: "Create a model" }), element("label", { className: "stack" }, ["Model name", name]), element("label", { className: "stack" }, ["Connection", connection]), namespaceHost, create);
    form.onsubmit = async event => {
      event.preventDefault();
      if (form.inert || create.disabled || !source || !namespace || !canWrite()) return;
      if (!name.value.trim()) {
        name.setCustomValidity("Enter a model name with at least one non-space character.");
        name.reportValidity();
        return;
      }
      const connectionId = source.profile.id;
      const ticket = selection;
      const current = () => !signal.aborted && dialog.open && selection === ticket;
      form.inert = true;
      alert.textContent = "";
      status.textContent = "Loading tables and fields…";
      try {
        const catalog = await requestJson(`${API}/catalog?connection_id=${encodeURIComponent(connectionId)}&namespace=${encodeURIComponent(namespace)}`, { timeoutMs: 30000, signal });
        if (!current()) return;
        if (!matchesCatalog(source, catalog) || catalog.namespace !== namespace || !catalog.sourceToken || !catalog.fingerprint)
          throw new Error("This connection changed. Refresh models and choose the source again.");
        if (!catalog.tables.some(table => table.columns.length))
          throw new Error("No readable tables or views in this schema. Choose another source or ask for access.");
        status.textContent = "";
        // Keep choices across Back, never the old catalog. Creation uses this fresh inspection.
        const key = JSON.stringify([connectionId, catalog.connectionRevision, catalog.database, namespace,
          catalog.sourceToken, catalog.fingerprint]);
        const changed = lastSelection && lastSelection.key !== key;
        const picker = sourceSelection({
          catalog, name: name.value.trim(), source: sourceLabel(source, catalog), onBack, onCreate,
          initialSelection: changed ? new Map() : lastSelection?.fields,
        });
        if (changed) alert.textContent = "The source or schema changed. Your previous selection was cleared.";
        saved.hidden = form.hidden = true;
        status.before(picker);
        dialog.scrollTop = 0;
        picker.querySelector("input").focus({ preventScroll: true });

        function onBack(fields) {
          lastSelection = fields && { key, fields };
          picker.remove();
          saved.hidden = form.hidden = false;
          status.textContent = alert.textContent = "";
          create.focus();
        }
        async function onCreate(fields) {
          if (picker.inert || !current()) return;
          const body = modelFromCatalog(name.value.trim(), connectionId, namespace, catalog, fields);
          picker.inert = true;
          alert.textContent = "";
          status.textContent = "Creating model…";
          // A create cannot be cancelled after dispatch. Keep its outcome
          // visible until we can open the saved model or offer recovery.
          const close = document.getElementById("close-model-library");
          const keepOpen = event => event.preventDefault();
          close.disabled = true;
          dialog.addEventListener("cancel", keepOpen);
          try {
            const model = await requestJson(`${API}/models`, { method: "POST", body, timeoutMs: 30000 });
            if (!current()) return;
            onBack();
            name.value = "";
            await showSaved(model, ticket, catalog);
          } catch (error) {
            if (!current()) return;
            status.textContent = "";
            if (!error.status || error.status >= 500 || error.code === "invalid_response") {
              onBack();
              form.inert = true;
              alert.textContent = `${error.message} Refresh models to check whether the model was saved before trying again.`;
              refresh.focus();
            } else {
              if (error.status === 403 || error.code === "model_source_changed") onBack(fields);
              alert.textContent = error.message;
            }
            dialog.scrollTop = 0;
          } finally {
            dialog.removeEventListener("cancel", keepOpen);
            close.disabled = picker.inert = false;
          }
        }
      } catch (error) {
        if (!current()) return;
        status.textContent = "";
        alert.textContent = error.message;
        dialog.scrollTop = 0;
      } finally { form.inert = false; }
    };
    content.append(form, status);
  } catch (error) {
    if (signal.aborted || !dialog.open) return;
    loading.remove();
    alert.textContent = error.message;
    const retry = element("button", { type: "button", className: "ui-button compact", text: "Try again" });
    retry.onclick = () => openModelLibrary(onOpen, options);
    content.append(retry);
  }
}
