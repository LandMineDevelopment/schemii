export function createWorkspaceState() {
  return {
    startupComplete: false,
    session: null,
    readiness: null,
    runtimeError: null,
    connections: [],
    workspaces: [],
    workspacesLoaded: false,
    activeWorkspace: null,
    design: null,
    designLayout: null,
    designHistory: null,
    designSubmitting: false,
    historySubmitting: false,
    catalog: null,
    catalogLoading: false,
    catalogError: null,
    selectedTableId: null,
    selectedViewId: null,
    activeLayer: "tables",
    restoringNavigation: false,
  };
}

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

function validSource(id, { backend, database, namespace, mode, generation }) {
  if (!identifier(id) || !identifier(database) || !identifier(backend)
      || typeof namespace !== "string" || !namespace || namespace.includes("\0")) return false;
  if (mode === "read_write") {
    return id.startsWith("work_") && generation === null && backend === "sqlite" && namespace === "main";
  }
  return mode === "read_only" && (id.startsWith("file_") || id.startsWith("sqlite_") && backend === "sqlite")
    && typeof generation === "string"
    && /^[1-9]\d{0,18}$/.test(generation) && BigInt(generation) < 2n ** 63n;
}

export function validDiagramProfile(profile) {
  return revision(profile?.revision) && validSource(profile.id, profile);
}

function sameSource(left, right) {
  return left.backend === right.backend && left.database === right.database && left.namespace === right.namespace
    && left.mode === right.mode && left.generation === right.generation;
}

export function grantedDiagram(workspace) {
  return workspace?.access === "granted" && identifier(workspace.id) && revision(workspace.revision)
    && revision(workspace.connectionRevision) && validSource(workspace.connectionId, workspace)
    && typeof workspace.fingerprint === "string" && workspace.fingerprint.length > 0;
}

export function matchesDiagram(saved, selected) {
  return grantedDiagram(saved) && saved.id === selected.id && saved.fingerprint === selected.fingerprint
    && saved.connectionId === selected.connectionId && saved.connectionRevision === selected.connectionRevision
    && sameSource(saved, selected);
}

export function validDiagram(view) {
  if (!grantedDiagram(view?.workspace) || typeof view.canDesign !== "boolean") return false;
  const { workspace, catalog } = view;
  return catalog?.version === 1 && catalog.namespace === workspace.namespace && catalog.fingerprint === workspace.fingerprint
    && Array.isArray(catalog.objects) && catalog.objects.every(object => object?.namespace === workspace.namespace)
    && Array.isArray(catalog.relationships) && catalog.relationships.every(key =>
      key?.sourceNamespace === workspace.namespace && key.targetNamespace === workspace.namespace)
    && Array.isArray(view.tables);
}

export function diagramInventory(index) {
  const profiles = index.profiles.filter(validDiagramProfile);
  const workspaces = [];
  for (const workspace of index.workspaces) {
    if (grantedDiagram(workspace)) workspaces.push(workspace);
    else if (workspace.access === "revoked" && identifier(workspace.id) && revision(workspace.revision)) {
      workspaces.push({ id: workspace.id, revision: workspace.revision, access: "revoked" });
    }
  }
  const notice = index.discoveryFailed ? "Live sources unavailable. Reload to try again. Saved diagrams are still available." : "";
  return { profiles, workspaces, notice, actorId: typeof index.actorId === "string" ? index.actorId : null };
}

export function linkedProfile(index, saved) {
  return index.profiles.find(profile => profile.id === saved.connectionId
    && profile.revision === saved.connectionRevision && sameSource(profile, saved));
}
