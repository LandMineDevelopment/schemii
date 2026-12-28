// Own the optimistic request/confirmation ordering. Presentation and workspace
// commits remain with the application; a matching response updates metadata
// without replacing the already mounted optimistic detail surface.
export async function performDesignHistoryMove({
  state, direction, operation, applyPreview, requestMove, applyMutation, restorePreview,
  deferPreview = false,
}) {
  const workspaceId = state.activeWorkspace.id;
  const expectedDesignRevision = state.design.revision;
  const rollback = {
    design: state.design,
    layout: state.designLayout,
    history: state.designHistory,
    activeLayer: state.activeLayer,
    selectedTableId: state.selectedTableId,
    selectedViewId: state.selectedViewId,
  };
  const action = state.designHistory?.[direction] || null;
  const delta = action?.delta || [];
  const isCurrent = () => operation.isCurrent() && state.activeWorkspace?.id === workspaceId;
  let presentation = null;
  let mutation;
  try {
    if (delta.length && !deferPreview) {
      const preview = await applyPreview(delta, { isCurrent });
      if (!isCurrent()) return null;
      presentation = preview.presentation;
    }
    mutation = await requestMove(direction, workspaceId, { expectedDesignRevision }, {
      signal: operation.signal,
    });
  } catch (error) {
    if (!isCurrent()) return null;
    if (delta.length && !deferPreview) restorePreview(rollback);
    return { error };
  }
  if (!isCurrent()) return null;
  // A response confirms the server change. No presentation failure from here
  // on can put the old revision back into the editor.
  if (delta.length && deferPreview) {
    try {
      const preview = await applyPreview(delta, { isCurrent, mutation });
      if (!isCurrent()) return null;
      presentation = preview.presentation;
    } catch (error) {
      if (!isCurrent()) return null;
      applyMutation(mutation, { cue: false, render: true });
      return { error };
    }
  }
  const matches = delta.length && (state.design.content === mutation.design.content
    || JSON.stringify(state.design.content) === JSON.stringify(mutation.design.content));
  applyMutation(mutation, { cue: !matches, render: !matches });
  return { presentation };
}
