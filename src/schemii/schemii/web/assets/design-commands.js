import { ApiError } from "#common/http.js";
import { errorPanel } from "#common/dom.js";
import { performDesignHistoryMove } from "./design-history.js";

function changeLabel(change) {
  const previous = change.previousName ? `${change.previousName} → ` : "";
  return `${change.operation} ${change.kind} ${previous}${change.name}`;
}

// Only a command for the snapshot that was actually reviewed can begin a write.
// History previews may replace state.design after dispatch, so guard responses
// by the workspace operation rather than by the optimistic document.
export function createDesignCommands({
  state, api, workspaceLayout, changes, beginWorkspaceMutation, commitWorkspaceState,
  hasTableDraft, syncTableRevision, cancelAuthoring, setLayer, loadActiveDesign,
  askConfirmation, showToast, errorToast, updateHeader,
}) {
  function begin(workspaceId) {
    const operation = beginWorkspaceMutation();
    return {
      ...operation,
      isCurrent: () => operation.isCurrent() && state.activeWorkspace?.id === workspaceId,
    };
  }

  function conflictPanel(error) {
    const conflict = error instanceof ApiError && error.code === "design_conflict";
    return errorPanel(error, {
      retryLabel: conflict ? "Reload design" : null,
      onRetry: conflict ? () => loadActiveDesign() : null,
    });
  }

  function install({ design, layout, history }, selection = {}, render = true) {
    commitWorkspaceState({
      design, designLayout: layout, designHistory: history, ...selection,
      ...(!render && { catalog: state.catalog }),
    }, {
      render, canvasMode: render ? "catalog" : "positions",
      canvasPositions: workspaceLayout.restore(design, layout),
    });
    if (!render) syncTableRevision();
  }

  async function present(snapshot, operation, { reveal = true, selection, beforeInstall } = {}) {
    const transition = await changes.prepare(snapshot.design.content, reveal);
    try {
      if (!operation.isCurrent()) return null;
      beforeInstall?.();
      state.catalogError = null;
      install(snapshot, selection);
      transition.finish();
      return snapshot.design;
    } finally {
      transition.restore();
    }
  }

  async function replaceActiveDesign(content, {
    selectedTableId = state.selectedTableId, selectedViewId = state.selectedViewId,
    historyGroupId = null, revealChanges = false, source = state.design, beforeInstall,
  } = {}) {
    const workspaceId = state.activeWorkspace?.id;
    function requireSource() {
      if (!source || !workspaceId || source !== state.design || state.activeWorkspace?.id !== workspaceId
          || state.historySubmitting || state.catalogLoading) {
        throw new Error("The design changed. Review the current design and try again.");
      }
    }
    requireSource();
    if (!await workspaceLayout.flush()) throw new Error("Unsaved changes · resolve the layout save before retrying.");
    requireSource();
    const operation = begin(workspaceId);
    try {
      await api.replaceDesign(workspaceId, {
        expectedDesignRevision: source.revision,
        content,
        ...(historyGroupId ? { historyGroupId } : {}),
      }, { signal: operation.signal });
      if (!operation.isCurrent()) return null;
      const snapshot = await api.getDesignSnapshot(workspaceId, { signal: operation.signal });
      if (!operation.isCurrent()) return null;
      return await present(snapshot, operation, {
        reveal: revealChanges, beforeInstall, selection: { selectedTableId, selectedViewId },
      });
    } catch (error) {
      if (operation.isCurrent()) throw error;
      return null;
    } finally {
      operation.finish();
    }
  }

  function saveTable(table, beforeInstall) {
    const content = state.design.content;
    const tables = content.tables.map(item => item.id === table.id ? table : item);
    return replaceActiveDesign({ ...content, tables }, { selectedTableId: table.id, beforeInstall });
  }

  function applyMutation(mutation, { cue = true, render = true } = {}) {
    const before = state.design.content;
    if (render) cancelAuthoring();
    install(mutation, {}, render);
    if (cue) changes.show(before, mutation.design.content);
  }

  function restorePreview(rollback) {
    changes.clear();
    cancelAuthoring();
    install(rollback, { selectedTableId: rollback.selectedTableId, selectedViewId: rollback.selectedViewId });
    setLayer(rollback.activeLayer, { historyMode: "replace" });
  }

  function historySource() {
    return { workspaceId: state.activeWorkspace?.id, design: state.design, history: state.designHistory };
  }

  function canMove(source) {
    if (!source.workspaceId || source.workspaceId !== state.activeWorkspace?.id || source.history !== state.designHistory
        || !source.design || source.design !== state.design || state.catalogLoading
        || state.historySubmitting || state.designSubmitting) return false;
    if (!hasTableDraft()) return true;
    showToast("Save or discard the table edits before changing design history.", { error: true });
    return false;
  }

  async function run(source, execute) {
    if (!canMove(source) || !await workspaceLayout.flush() || !canMove(source)) return;
    state.historySubmitting = true;
    updateHeader();
    const operation = begin(source.workspaceId);
    let reload = false;
    try {
      await execute(operation);
    } catch (error) {
      if (!operation.isCurrent()) return;
      errorToast(error);
      reload = error instanceof ApiError && (error.status === 409
        || ["design_changed", "nothing_to_undo", "nothing_to_redo"].includes(error.code));
    } finally {
      operation.finish();
      state.historySubmitting = false;
      updateHeader();
    }
    if (reload) await loadActiveDesign();
  }

  async function move(direction) {
    const source = historySource();
    if (!canMove(source)) return;
    const action = source.history?.[direction];
    if (!action) return;
    const apply = () => run(source, async operation => {
      const result = await performDesignHistoryMove({
        state, direction, operation,
        // View analysis must read the confirmed server revision.
        deferPreview: Boolean(source.design.content.views?.length
          || action.delta?.some(({ path }) => !path.length || path[0] === "views")),
        applyPreview: changes.preview, applyMutation, restorePreview,
        requestMove: (move, ...args) => api[move === "undo" ? "undoDesign" : "redoDesign"](...args),
      });
      if (!result || !operation.isCurrent()) return;
      if (result.error) throw result.error;
      const headline = result.presentation?.headline || action.title || "Design changed";
      const next = state.designHistory?.[direction]?.title;
      showToast(`${headline} · ${direction} complete.${next ? ` Next ${direction}: ${next}.` : ""}`);
    });
    if (!action.crossesBaseline) return apply();
    askConfirmation({
      title: `${direction === "undo" ? "Undo" : "Redo"} across baseline?`,
      message: `${action.title}. This changes the desired design to the other side of the current PostgreSQL baseline; PostgreSQL itself will not be changed.`,
      label: direction === "undo" ? "Undo change" : "Redo change",
      callback: apply,
    });
  }

  async function reset() {
    const source = historySource();
    if (!canMove(source)) return;
    try {
      const preview = await api.previewDesignBaselineReset(source.workspaceId);
      if (!canMove(source)) return;
      if (preview.designRevision !== source.design.revision) {
        showToast("The design changed. Review the refreshed design and try again.", { error: true });
        return loadActiveDesign();
      }
      const examples = preview.summary.changes.slice(0, 4).map(changeLabel).join("; ");
      const remainder = Math.max(0, preview.summary.changeCount - 4);
      askConfirmation({
        title: "Reset desired design to baseline?",
        message: `${preview.summary.title}. ${examples}${remainder ? `; plus ${remainder} more` : ""}. This restores saved design metadata to ${preview.baseline.label}; it does not run DDL and can be undone.`,
        label: "Reset design",
        callback: () => run(source, async operation => {
          const mutation = await api.resetDesignToBaseline(source.workspaceId, {
            expectedDesignRevision: preview.designRevision,
            baselineId: preview.baseline.id,
            baselineRevision: preview.baseline.revision,
            reviewDigest: preview.reviewDigest,
          }, { signal: operation.signal });
          if (!operation.isCurrent()) return;
          cancelAuthoring();
          if (await present(mutation, operation)) showToast(`Reset desired design to ${preview.baseline.label}.`);
        }),
      });
    } catch (error) {
      if (!canMove(source)) return;
      errorToast(error);
      if (error instanceof ApiError && error.code === "design_already_at_baseline") await loadActiveDesign();
    }
  }

  return { replaceActiveDesign, saveTable, conflictPanel, move, reset };
}
