function owns(value, key) {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function encoded(value) {
  return encodeURIComponent(String(value || ""));
}

export function catalogTableId(table) {
  if (!table) return null;
  if (table.designId) return table.designId;
  return `catalog-table:${encoded(table.namespace)}:${encoded(table.name)}`;
}

export function catalogViewId(view) {
  if (!view) return null;
  if (view.designId) return view.designId;
  return `catalog-view:${encoded(view.catalogKind)}:${encoded(view.namespace)}:${encoded(view.name)}`;
}

export function catalogViews(catalog) {
  if (!catalog) return [];
  return [
    ...(catalog.views || []).map(view => ({ ...view, catalogKind: "view" })),
    ...(catalog.materializedViews || []).map(view => ({ ...view, catalogKind: "materialized_view" })),
  ];
}

export function selectedCatalogTable(catalog, selectionId) {
  if (!catalog || !selectionId) return null;
  return (catalog.tables || []).find(table => catalogTableId(table) === selectionId) || null;
}

export function selectedCatalogView(catalog, selectionId) {
  if (!catalog || !selectionId) return null;
  for (const [views, catalogKind] of [[catalog.views, "view"], [catalog.materializedViews, "materialized_view"]]) {
    const match = views?.find(view => (view.designId || catalogViewId({ ...view, catalogKind })) === selectionId);
    if (match) return { ...match, catalogKind };
  }
  return null;
}

export function navigatedCatalogTable(catalog, navigation) {
  const tables = catalog?.tables || [];
  return tables.find(table => navigation?.tableId && table.designId === navigation.tableId)
    || tables.find(table => table.name === navigation?.table)
    || null;
}

export function navigatedCatalogView(catalog, navigation) {
  const views = catalogViews(catalog);
  return views.find(view => navigation?.viewId && view.designId === navigation.viewId)
    || views.find(view => (
      view.name === navigation?.view && view.catalogKind === navigation?.viewKind
    ))
    || null;
}

export function transitionWorkspaceState(current, patch, { projectDesign }) {
  const activeWorkspace = owns(patch, "activeWorkspace")
    ? patch.activeWorkspace
    : current.activeWorkspace;
  const design = owns(patch, "design") ? patch.design : current.design;
  const designLayout = owns(patch, "designLayout") ? patch.designLayout : current.designLayout;
  const designHistory = owns(patch, "designHistory") ? patch.designHistory : current.designHistory;
  const databaseCatalog = owns(patch, "databaseCatalog")
    ? patch.databaseCatalog
    : current.databaseCatalog;

  let catalog = current.catalog;
  if (owns(patch, "catalog")) {
    catalog = patch.catalog;
  } else if (owns(patch, "design")) {
    catalog = design && activeWorkspace ? projectDesign(activeWorkspace, design) : null;
  }

  const requestedTableId = owns(patch, "selectedTableId")
    ? patch.selectedTableId
    : current.selectedTableId;
  const requestedViewId = owns(patch, "selectedViewId")
    ? patch.selectedViewId
    : current.selectedViewId;
  const selectedTableId = catalog === current.catalog && requestedTableId === current.selectedTableId
    ? current.selectedTableId : catalogTableId(selectedCatalogTable(catalog, requestedTableId));
  const selectedViewId = catalog === current.catalog && requestedViewId === current.selectedViewId
    ? current.selectedViewId : catalogViewId(selectedCatalogView(catalog, requestedViewId));

  const snapshot = {
    activeWorkspace,
    design,
    designLayout,
    designHistory,
    databaseCatalog,
    catalog,
    selectedTableId,
    selectedViewId,
  };
  const changed = Object.fromEntries(Object.keys(snapshot).map(key => [
    key,
    current[key] !== snapshot[key],
  ]));
  return { snapshot, changed };
}

export function createWorkspaceStateCommitter({ state, projectDesign, notify = () => {} }) {
  return function commitWorkspaceState(patch, metadata = {}) {
    const transition = transitionWorkspaceState(state, patch, { projectDesign });
    Object.assign(state, transition.snapshot);
    notify(transition, metadata);
    return transition;
  };
}

// Display the stable reference only where a name alone would be ambiguous.
export function sourceLabels(items) {
  const names = new Map();
  for (const { name } of items) names.set(name, (names.get(name) || 0) + 1);
  return item => names.get(item.name) > 1 ? `${item.name} · ${item.connectionId ?? item.id}` : item.name;
}

const revision = value => Number.isSafeInteger(value) && value > 0;
const identifier = value => typeof value === "string" && /^[a-zA-Z0-9_-]+$/.test(value);

function validSource({ mode, generation }) {
  if (mode === "read_write") return generation === null;
  return mode === "read_only" && typeof generation === "string"
    && /^[1-9]\d{0,18}$/.test(generation) && BigInt(generation) < 2n ** 63n;
}

export function grantedDiagram(workspace) {
  return workspace?.access === "granted" && identifier(workspace.id) && revision(workspace.revision)
    && identifier(workspace.connectionId) && revision(workspace.connectionRevision)
    && validSource(workspace) && typeof workspace.fingerprint === "string" && workspace.fingerprint.length > 0;
}

export function matchesDiagram(saved, selected) {
  return grantedDiagram(saved) && saved.id === selected.id && saved.fingerprint === selected.fingerprint
    && saved.connectionId === selected.connectionId && saved.connectionRevision === selected.connectionRevision
    && saved.mode === selected.mode && saved.generation === selected.generation;
}

export function validDiagram(view) {
  return grantedDiagram(view?.workspace) && view.catalog?.version === 1 && view.catalog.namespace === "main"
    && view.catalog.fingerprint === view.workspace.fingerprint && Array.isArray(view.catalog.objects)
    && Array.isArray(view.tables);
}

export function diagramInventory(index) {
  const profiles = index.profiles.filter(profile =>
    identifier(profile.id) && revision(profile.revision) && validSource(profile));
  const workspaces = [];
  for (const workspace of index.workspaces) {
    if (grantedDiagram(workspace)) workspaces.push(workspace);
    else if (workspace.access === "revoked" && identifier(workspace.id) && revision(workspace.revision)) {
      workspaces.push({ id: workspace.id, revision: workspace.revision, access: "revoked" });
    }
  }
  const notice = index.discoveryFailed ? "Live sources unavailable. Reload to try again. Saved diagrams are still available." : "";
  return { profiles, workspaces, notice };
}

export function linkedProfile(index, saved) {
  return index.profiles.find(profile => profile.id === saved.connectionId && profile.mode === saved.mode
    && profile.revision === saved.connectionRevision && profile.generation === saved.generation);
}
