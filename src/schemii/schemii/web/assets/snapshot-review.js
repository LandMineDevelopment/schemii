import { element, replace } from "#common/dom.js";

function eligible({ live, comparison, designOpen, conflict, blocked }) {
  return designOpen && !blocked && !conflict && live?.mode === "read_write" && live.canReview
    && (comparison === null || comparison === "current");
}

export function reviewWorkingDesign({ state, run, update, api, denied }) {
  const { design, busy, view } = state;
  if (!eligible(state) || busy || !design?.saved || design.drafts.size || globalThis.document?.hidden) return;
  const { id, revision, fingerprint } = view.workspace;
  return run("designReview", options => api.review(id, revision, options), result => {
    if (result.workspaceId !== id || result.revision !== revision || result.sourceFingerprint !== fingerprint
        || result.designFingerprint !== design.document.fingerprint || !Array.isArray(result.changes)) return denied();
    const positions = new Map(design.document.objects.map(({ kind, name }, index) => [JSON.stringify([kind, name]), index]));
    const review = result.changes.map(({ kind, name }) => positions.get(JSON.stringify([kind, name])));
    if (review.includes(undefined)) return denied();
    update({ review, comparison: "current", notice: review.length
      ? "Review the changed definitions below. The working copy is unchanged."
      : "No definition changes. The saved design matches the working copy." });
  }, error => {
    if (error.code === "working_stale") update({ comparison: "changed",
      notice: "The working schema changed. Inspect the source again to start a new diagram. Your saved design is intact." });
    else if (error.status === 409) update({ conflict: true });
    else update({ notice: "Could not check the working copy. Retry review when the source is available." });
  });
}

export function bindWorkingReview(session) {
  const button = document.getElementById("snapshot-design-review");
  const list = document.getElementById("snapshot-design-changes");
  const editor = document.getElementById("snapshot-design-editor");
  button.addEventListener("click", async () => {
    await session.review();
    if (session.state.designOpen && document.activeElement === document.body)
      (list.firstElementChild || (button.hidden ? editor : button)).focus();
  });
  let shown;
  return (state, visible) => {
    const { design, review } = state;
    button.hidden = !visible || !eligible(state) || !design?.saved;
    button.disabled = Boolean(state.busy || design?.drafts.size);
    const entries = visible && !state.busy && review?.length ? review : null;
    if (entries === shown) return;
    shown = entries;
    list.hidden = !entries;
    replace(list);
    if (!entries) return;
    for (const index of entries) {
      const { kind, name } = design.document.objects[index];
      const select = element("button", { type: "button", className: "ui-button compact", text: `${kind} · ${name}` });
      select.addEventListener("click", () => { session.design.select(index); editor.focus(); });
      list.append(select);
    }
  };
}
