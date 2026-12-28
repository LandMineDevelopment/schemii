import { fetchModel, persistModel } from "./model-api.js";
import { sourceAdditionText } from "./model-source.js";
import { draftLayout, joinModel, changedParts, layoutChanged, exploreChanged } from "./model-state.js";
import { ensureAliasConnections } from "./alias-model.js";
import { reconcileSourceCatalog } from "./source-reconciliation.js";

// The layout baseline follows the positions assigned by the mounted canvas.
// Definition, Explore and layout writes retain their own accepted revisions.
export function createModelSession() {
  let model, catalog, draft, initialLayout, additions, opening;
  let edits = {}, conflicted = false;

  async function open(id, options = {}) {
    opening?.abort();
    const request = new AbortController();
    opening = request;
    const signal = options.signal ? AbortSignal.any([options.signal, request.signal]) : request.signal;
    try {
      const next = await fetchModel(id, { source: model, ...options, signal });
      signal.throwIfAborted();
      const loaded = joinModel(next.model);
      additions = sourceAdditionText(reconcileSourceCatalog(loaded, next.catalog));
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
    if (event.layoutOnly) edits.layout = layoutChanged(draft, initialLayout);
    else if (event.outputs || event.exploreOnly) edits.explore = exploreChanged(model, draft);
    else edits = changedParts(model, draft, model.name, initialLayout);
  }

  // Renaming or reverting a name must never serialize a large model.
  const definitionDirty = name => Boolean(model && (edits.definition || name !== model.name));
  const dirty = name => definitionDirty(name) || !!edits.layout || !!edits.explore;

  function replace(factory) {
    const next = factory(catalog);
    ensureAliasConnections(next, catalog);
    draft = next;
  }

  async function save(name) {
    const before = model;
    try {
      await persistModel({ model, draft, catalog, name, initialLayout, onSaved(saved, part) {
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
      additions = "";
      return true;
    }
    track();
    return false;
  }

  function clear() {
    opening?.abort();
    opening = model = catalog = draft = initialLayout = null;
    edits = {};
    conflicted = false;
    additions = "";
  }

  return {
    open, save, replace, track, clear, dirty, definitionDirty,
    captureLayout() { initialLayout = draftLayout(draft); },
    markConflict() { conflicted = true; },
    get model() { return model; },
    get draft() { return draft; },
    get catalog() { return catalog; },
    get additions() { return additions; },
    get opening() { return !!opening; },
    get conflicted() { return conflicted; },
  };
}
