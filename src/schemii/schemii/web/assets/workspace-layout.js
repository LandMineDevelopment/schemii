import { ApiError } from "#common/http.js";
import { designLayoutContent, designPositions, restoreDesignPositions } from "./design-projection.js";

const conflicts = new Map([
  ["design_layout_conflict", "design"],
  ["workspace_conflict", "workspace"],
  ["connection_conflict", "review"],
]);

// A session belongs to one loaded snapshot, even when reloading the same workspace.
// Only a confirmed write can advance its persisted revision.
export function createWorkspaceLayout({
  state, api, getPositions, commitWorkspaceState, loadConnections, showToast, askConfirmation, onChange,
}) {
  let session = {};

  function hasDraft() {
    return Boolean(session.dirty || session.saving || session.conflict || session.preserved);
  }

  function draft() {
    if (!hasDraft() || !state.activeWorkspace) return null;
    const workspaceId = state.activeWorkspace.id;
    if (!state.design) return session.preserved?.workspaceId === workspaceId ? session.preserved : null;
    return { workspaceId, content: designLayoutContent(state.design, getPositions()) };
  }

  function reset({ preserve = false } = {}) {
    clearTimeout(session.timer);
    session = { preserved: preserve ? draft() : null };
  }

  function restore(design, layout, { discardPositions = false } = {}) {
    const local = discardPositions ? null : draft();
    const { positions, needsReview } = restoreDesignPositions(design, layout, local);
    reset();
    if (needsReview) session.conflict = { kind: "review" };
    return positions;
  }

  function positions() {
    return state.catalog?.source === "design" && state.design && state.designLayout
      ? designPositions(state.design, state.designLayout)
      : getPositions();
  }

  function changed() {
    if (!state.activeWorkspace || !state.catalog || state.catalogLoading) return;
    // Keep the newest drag separate from a write already in progress.
    session.dirty = true;
    session.error = null;
    clearTimeout(session.timer);
    if (!session.conflict && !session.saving) session.timer = setTimeout(save, 550);
    onChange();
  }

  async function write(owner) {
    const workspaceId = state.activeWorkspace.id;
    const current = () => owner === session && state.activeWorkspace?.id === workspaceId;
    while (owner.dirty) {
      owner.dirty = false;
      try {
        if (!state.design || !state.designLayout) {
          throw new Error("The saved design layout is unavailable. Refresh the design before saving positions");
        }
        const result = await api.replaceDesignLayout(workspaceId, {
          expectedLayoutRevision: state.designLayout.revision,
          expectedDesignRevision: state.design.revision,
          content: designLayoutContent(state.design, getPositions(), state.designLayout.content.objects),
        });
        if (!current()) return false;
        commitWorkspaceState({ designLayout: result }, { render: false, canvas: false });
      } catch (error) {
        if (!current()) return false;
        owner.dirty = true;
        const kind = error instanceof ApiError && error.status === 409 && conflicts.get(error.code);
        if (kind) {
          owner.conflict = { kind, error };
          if (kind === "review") await loadConnections();
        } else owner.error = error;
        return false;
      }
    }
    return true;
  }

  function save() {
    const owner = session;
    clearTimeout(owner.timer);
    if (owner.saving) return owner.saving;
    if (!owner.dirty || owner.conflict || !state.activeWorkspace || !state.catalog || state.catalogLoading) return false;
    owner.error = null;
    owner.saving = write(owner).finally(() => {
      if (session !== owner) return;
      owner.saving = null;
      if (owner.dirty && !owner.error && !owner.conflict) owner.timer = setTimeout(save, 250);
      onChange();
    });
    onChange();
    return owner.saving;
  }

  function saveNow() {
    if (!state.activeWorkspace || !state.catalog || state.catalogLoading || session.conflict) return false;
    session.dirty = true;
    return save();
  }

  function apply() {
    if (state.catalogLoading || session.saving || session.conflict?.kind !== "review") return;
    session.conflict = null;
    return saveNow();
  }

  async function flush(nextWorkspaceId = null) {
    const owner = session;
    if (owner.conflict) {
      showToast("Resolve the layout conflict before leaving this workspace.", { error: true });
      return false;
    }
    if (owner.saving || owner.dirty) {
      const saved = await save();
      if (owner !== session) return false;
      if (!saved || hasDraft()) {
        showToast("The current layout could not be saved. Retry or reload it before leaving this workspace.", { error: true });
        return false;
      }
    }
    if (owner.preserved && owner.preserved.workspaceId !== nextWorkspaceId) {
      const discard = await new Promise(resolve => askConfirmation({
        title: "Discard unsaved table positions?",
        message: "Keep your positions and retry loading the current workspace to review them, or discard them to continue.",
        label: "Discard positions",
        cancelLabel: "Keep positions",
        callback: () => resolve(true),
        onCancel: () => resolve(false),
      }));
      if (!discard || owner !== session) return false;
      owner.preserved = null;
      onChange();
    }
    return true;
  }

  return {
    reset, restore, positions, changed, save, saveNow, apply, flush, hasDraft,
    get conflict() { return session.conflict; },
    get status() {
      return {
        layoutDirty: Boolean(session.dirty || session.preserved),
        layoutSaving: Boolean(session.saving),
        layoutError: session.error,
        layoutConflict: Boolean(session.conflict),
      };
    },
  };
}
