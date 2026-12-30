import { fetchModel, persistModel } from "./model-api.js";
import { draftDefinition, draftLayout, joinModel, changedParts, layoutChanged, exploreChanged, sameDocument } from "./model-state.js";
import { ensureAliasConnections } from "./alias-model.js";
import { reconcileSourceCatalog } from "./source-reconciliation.js";

// The layout baseline follows the positions assigned by the mounted canvas.
// Definition, Explore and layout writes retain their own accepted revisions.
export function createModelSession({ reviewDefinition } = {}) {
  let model, catalog, draft, initialLayout, sourceNotice, opening, review;
  let edits = {}, conflicted = false;

  function cancelReview() { review?.abort(); }

  async function open(id, options = {}) {
    cancelReview();
    opening?.abort();
    const request = new AbortController();
    opening = request;
    const signal = options.signal ? AbortSignal.any([options.signal, request.signal]) : request.signal;
    try {
      const next = await fetchModel(id, { source: model, ...options, signal });
      signal.throwIfAborted();
      const loaded = joinModel(next.model);
      // A missing dimension must not silently broaden a named query to a total.
      const grouping = loaded.measure && loaded.fields;
      sourceNotice = reconcileSourceCatalog(loaded, next.catalog);
      if (grouping) loaded.fields = grouping;
      ({ model, catalog } = next);
      draft = loaded;
      initialLayout = undefined;
      edits = {};
      conflicted = false;
      return true;
    } catch (error) {
      if (request.signal.aborted) return false;
      request.abort();
      throw error;
    } finally {
      if (opening === request) opening = null;
    }
  }

  function track(event = {}) {
    cancelReview();
    if (event.nameOnly) return;
    if (event.layoutOnly) edits.layout = layoutChanged(draft, initialLayout);
    else if (event.outputs || event.exploreOnly) edits.explore = exploreChanged(model, draft);
    else edits = changedParts(model, draft, model.name, initialLayout);
  }

  // Renaming or reverting a name must never serialize a large model.
  const definitionDirty = name => Boolean(model && (edits.definition || name !== model.name));
  const dirty = name => definitionDirty(name) || !!edits.layout || !!edits.explore;

  function replace(factory) {
    cancelReview();
    const next = factory(catalog);
    for (const key of ["measures", "calculations"]) {
      if (draft[key] && !next[key]) next[key] = draft[key];
    }
    ensureAliasConnections(next, catalog);
    draft = next;
  }

  async function save(name) {
    const before = model;
    let retainedExplore;
    try {
      // Even a rename advances the model revision and can invalidate measure pins.
      // A dismissal cancels the entire save, including any layout or Explore edits.
      const changes = changedParts(model, draft, name, initialLayout);
      // Refreshing a legacy source contract writes a new definition even for a layout edit.
      changes.definition ||= model.definition.sourceContract?.scope !== "model" && model.catalogFingerprint !== catalog.fingerprint;
      if (reviewDefinition && changes.definition) {
        const proposed = structuredClone(draftDefinition(draft));
        const check = review = new AbortController();
        try {
          if (!await reviewDefinition(before, proposed, check.signal) || check.signal.aborted) return null;
          if (!sameDocument(proposed, draftDefinition(draft))) {
            throw new Error("The draft changed during review. Check the latest changes before saving.");
          }
        } finally {
          if (review === check) review = null;
        }
      }
      retainedExplore = await persistModel({ model, draft, catalog, name, changes, onSaved(saved, part) {
        // A pending write may finish after final page teardown. Never
        // publish into a retired draft or start the next part of its save.
        if (!model) throw new DOMException("Model closed", "AbortError");
        model = saved;
        if (part === "layoutRevision") initialLayout = saved.layout;
      } });
    } catch (error) {
      if (!model) throw error;
      conflicted ||= error.status === 409;
      track();
      throw error;
    }
    // Keep the editor, selection and scroll intact for a layout-only save.
    if (before.revision !== model.revision || before.exploreRevision !== model.exploreRevision) {
      draft = joinModel(model);
      if (retainedExplore) Object.assign(draft, retainedExplore);
      edits = { explore: !!retainedExplore };
      sourceNotice = "";
      return true;
    }
    track();
    return false;
  }

  function clear() {
    cancelReview();
    opening?.abort();
    opening = model = catalog = draft = initialLayout = null;
    edits = {};
    conflicted = false;
    sourceNotice = "";
  }

  return {
    open, save, replace, track, clear, dirty, definitionDirty, cancelReview,
    pendingExplore: () => !!edits.explore,
    pendingLayout: () => !!edits.layout,
    captureLayout() { initialLayout = draftLayout(draft); },
    markConflict() { cancelReview(); conflicted = true; },
    get model() { return model; },
    get draft() { return draft; },
    get catalog() { return catalog; },
    get sourceNotice() { return sourceNotice; },
    get opening() { return !!opening; },
    get conflicted() { return conflicted; },
  };
}
