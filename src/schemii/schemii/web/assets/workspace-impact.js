import { element, errorPanel, replace } from "#common/dom.js";
import { createIconButton } from "#common/ui.js";
import { deleteDesignObject } from "./design-objects.js";
import { allViews } from "./catalog.js";

export function renderDependencyTreeBranch(node) {
  const childrenNodes = node.children || [];
  const branch = element("div", {
    className: `dependency-impact-branch${node.deleteDisabled ? " is-delete-disabled" : ""}`,
    dataset: { impactObjectId: node.id },
  });
  const children = element("div", { className: "dependency-impact-children" });
  children.hidden = true;
  const toggle = element("button", {
    className: "dependency-impact-toggle",
    attrs: {
      type: "button",
      "aria-expanded": "false",
      "aria-label": childrenNodes.length ? `Show resources under ${node.name}` : `${node.name} has no nested resources`,
    },
  }, [element("span", { text: childrenNodes.length ? "›" : "·" })]);
  toggle.disabled = !childrenNodes.length;
  toggle.addEventListener("click", () => {
    const expanded = toggle.getAttribute("aria-expanded") !== "true";
    toggle.setAttribute("aria-expanded", String(expanded));
    children.hidden = !expanded;
  });
  const select = element("button", { className: "dependency-impact-select", attrs: { type: "button" } }, [
    element("span", {}, [
      element("small", { text: node.kind }),
      element("strong", { text: node.name, attrs: { title: node.name } }),
    ]),
    element("code", { text: node.context || node.consequence, attrs: { title: node.consequence } }),
  ]);
  if (typeof node.onSelect === "function") select.addEventListener("click", node.onSelect);
  else select.disabled = true;
  const remove = createIconButton({
    icon: "delete",
    label: node.deleteLabel || `Delete ${node.kind} ${node.name}`,
    tooltip: node.deleteTooltip || `Delete ${node.name}`,
    className: "compact danger dependency-impact-delete",
  });
  remove.disabled = Boolean(
    node.deleteDisabled
    || (!childrenNodes.length && typeof node.onDelete !== "function"),
  );
  remove.addEventListener("click", () => {
    if (childrenNodes.length) {
      toggle.setAttribute("aria-expanded", "true");
      children.hidden = false;
      branch.classList.remove("is-blocked");
      void branch.offsetWidth;
      branch.classList.add("is-blocked");
      node.onBlockedDelete?.();
      return;
    }
    node.onDelete?.();
  });
  const row = element("div", { className: "dependency-impact-row" }, [toggle, select, remove]);
  for (const child of childrenNodes) children.append(renderDependencyTreeBranch(child));
  branch.append(row, children);
  return branch;
}

export function createDesignImpactController({
  api, state, elements, tableEditor, openDialog, askConfirmation,
  canvas, setLayer, selectView, designEditors, editConstraint,
  loadActiveDesign, replaceActiveDesign,
  updateDesignControls, updateHeader, showToast, errorToast, conflictPanel,
}) {
  const local = {
    dependencyImpactRootId: null,
    dependencyImpactLoading: false,
    dependencyHistoryGroupId: null,
    pendingDesignDeletion: null,
  };
  const bindings = new AbortController();
  const listen = (target, type, handler) => target.addEventListener(type, handler, { signal: bindings.signal });

  function navigateToImpactNode(node) {
    elements.dependencyImpactDialog.close();
    if (["table", "column", "key", "check", "index", "relationship", "trigger"].includes(node.kind) && node.tableName) {
      setLayer("tables", { historyMode: "push" });
      canvas.select(node.tableName, { notify: true });
      if (node.kind === "trigger") designEditors.openDesignTriggerEditor(node.objectId, node.tableName);
      else editConstraint(node);
      return;
    }
    if (node.kind === "view") {
      const view = allViews(state.catalog).find(item => item.designId === node.objectId);
      if (view) {
        setLayer("views", { historyMode: null });
        selectView(view);
      }
      return;
    }
    if (node.kind === "routine") designEditors.openDesignRoutineEditor(node.objectId);
    if (node.kind === "type") designEditors.openDesignTypeEditor(node.objectId);
  }

  function deletionLabel(node) {
    const labels = {
      type: "type",
      table: "table",
      column: "column",
      key: "key",
      check: "check",
      index: "index",
      relationship: "relationship",
      routine: "routine",
      view: "view",
      trigger: "trigger",
    };
    return labels[node.kind] || "object";
  }

  function deletionConfirmation(node, callback) {
    askConfirmation({
      title: `Delete ${deletionLabel(node)}`,
      message: `Remove “${node.name}” from the desired design? ${node.consequence} PostgreSQL is not changed until this design is applied as a migration.`,
      label: `Delete ${deletionLabel(node)}`,
      callback,
    });
  }

  function impactError(impact) {
    const count = impact.dependents.length;
    return new Error(
      `“${impact.target.name}” is still used by ${count} designed object${count === 1 ? "" : "s"}. Delete or update the affected objects shown below first.`,
    );
  }

  function designDependencyTreeNode(node) {
    return {
      id: node.objectId,
      kind: node.kind,
      name: node.name,
      context: node.context,
      consequence: node.consequence,
      children: node.children.map(designDependencyTreeNode),
      onSelect: () => navigateToImpactNode(node),
      onDelete: () => requestDesignObjectDeletion(node.objectId, { dependencyLeaf: node }),
      onBlockedDelete: () => replace(
        elements.dependencyImpactStatus,
        errorPanel(new Error(`Resolve the nested dependencies under “${node.name}” first.`)),
      ),
    };
  }

  function renderDependencyImpact(impact) {
    elements.dependencyImpactTitle.textContent = `Resolve dependencies for ${impact.target.name}`;
    elements.dependencyImpactCopy.textContent = impactError(impact).message;
    replace(elements.dependencyImpactStatus);
    replace(
      elements.dependencyImpactTree,
      ...impact.dependents.map(node => renderDependencyTreeBranch(designDependencyTreeNode(node))),
    );
  }

  function newDesignHistoryGroupId() {
    if (typeof crypto.randomUUID === "function") {
      return `dgrp_${crypto.randomUUID().replaceAll("-", "")}`;
    }
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return `dgrp_${[...bytes].map(value => value.toString(16).padStart(2, "0")).join("")}`;
  }

  async function loadDependencyImpact(objectId, { open = true } = {}) {
    if (!state.activeWorkspace || !state.design || local.dependencyImpactLoading) return null;
    const workspaceId = state.activeWorkspace.id;
    const source = state.design;
    local.dependencyImpactLoading = true;
    try {
      const impact = await api.getDesignDeletionImpact(workspaceId, objectId);
      if (bindings.signal.aborted || state.activeWorkspace?.id !== workspaceId || state.design !== source) return null;
      if (impact.designRevision !== state.design.revision) {
        await loadActiveDesign();
        throw new Error("The design changed while deletion dependencies were being checked. Review the refreshed design and try again.");
      }
      if (impact.blocked) {
        local.dependencyImpactRootId = objectId;
        local.dependencyHistoryGroupId ||= newDesignHistoryGroupId();
        renderDependencyImpact(impact);
        if (open) openDialog(elements.dependencyImpactDialog);
      }
      return impact;
    } finally {
      local.dependencyImpactLoading = false;
    }
  }

  async function persistDesignObjectDeletion(node, { historyGroupId = null } = {}) {
    let resolvedRoot;
    state.designSubmitting = true;
    updateDesignControls();
    try {
      const result = deleteDesignObject(state.design.content, node.objectId);
      const selectedTableId = result.kind === "table" && state.selectedTableId === result.object.id
        ? null
        : state.selectedTableId;
      const selectedViewId = result.kind === "view" && state.selectedViewId === result.object.id
        ? null
        : state.selectedViewId;
      const design = await replaceActiveDesign(result.content, {
        selectedTableId,
        selectedViewId,
        historyGroupId,
        revealChanges: true,
      });
      if (!design) return;
      tableEditor.syncDeletedObject(result);
      showToast(`Deleted ${node.name} from design revision ${design.revision}.`);
      if (local.dependencyImpactRootId && elements.dependencyImpactDialog.open) {
        const rootId = local.dependencyImpactRootId;
        const refreshed = await loadDependencyImpact(rootId, { open: false });
        if (refreshed && !refreshed.blocked) {
          const pending = local.pendingDesignDeletion;
          elements.dependencyImpactDialog.close();
          local.dependencyImpactRootId = null;
          local.pendingDesignDeletion = null;
          // A resolved root still needs its own confirmation, in the same history group.
          resolvedRoot = { rootId, options: pending?.objectId === rootId ? pending.options : {} };
        }
      }
    } catch (error) {
      if (elements.dependencyImpactDialog.open) replace(elements.dependencyImpactStatus, conflictPanel(error));
      else errorToast(error);
    } finally {
      state.designSubmitting = false;
      updateHeader();
    }
    if (resolvedRoot) await requestDesignObjectDeletion(resolvedRoot.rootId, resolvedRoot.options);
  }

  async function requestDesignObjectDeletion(objectId, {
    onConfirmed = null,
    statusTarget = null,
    dependencyLeaf = null,
    historyGroupId = local.dependencyHistoryGroupId,
  } = {}) {
    if (!objectId || state.designSubmitting || state.historySubmitting) return;
    const source = state.design;
    const workspaceId = state.activeWorkspace?.id;
    const current = () => !bindings.signal.aborted && state.design === source && state.activeWorkspace?.id === workspaceId;
    try {
      const impact = await loadDependencyImpact(objectId, { open: !dependencyLeaf });
      if (!impact || !current()) return;
      if (impact.blocked) {
        if (!dependencyLeaf) {
          local.pendingDesignDeletion = {
            objectId,
            options: {
              onConfirmed,
              statusTarget,
              historyGroupId: historyGroupId || local.dependencyHistoryGroupId,
            },
          };
        }
        if (statusTarget) replace(statusTarget, errorPanel(impactError(impact)));
        if (dependencyLeaf) renderDependencyImpact(impact);
        return;
      }
      const node = impact.target;
      deletionConfirmation(node, async () => {
        if (!current() || state.designSubmitting || state.historySubmitting || state.catalogLoading) {
          showToast("The design changed. Review the current dependencies before deleting.", { error: true });
          return;
        }
        if (onConfirmed) await onConfirmed(node);
        else await persistDesignObjectDeletion(node, {
          historyGroupId: historyGroupId || local.dependencyHistoryGroupId,
        });
      });
    } catch (error) {
      if (statusTarget) replace(statusTarget, errorPanel(error));
      else if (elements.dependencyImpactDialog.open) replace(elements.dependencyImpactStatus, conflictPanel(error));
      else errorToast(error);
    }
  }

  listen(elements.dependencyImpactDialog, "close", () => {
    local.dependencyImpactRootId = null;
    local.pendingDesignDeletion = null;
    local.dependencyHistoryGroupId = null;
  });

  return {
    requestDesignObjectDeletion,
    destroy() {
      bindings.abort();
      local.pendingDesignDeletion = null;
      replace(elements.dependencyImpactTree);
    },
  };
}
