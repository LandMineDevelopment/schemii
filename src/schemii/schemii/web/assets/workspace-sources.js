import { validDiagramProfile } from "./workspace-state.js";

export function publicConnection(value) {
  return {
    id: value.id,
    backend: value.backend,
    ownership: value.ownership,
    ownerId: value.ownerId,
    revision: value.revision,
    name: value.name,
    host: value.host,
    port: value.port,
    database: value.database,
    username: value.username,
    sslMode: value.sslMode,
    connectTimeout: value.connectTimeout,
    credentialStored: value.credentialStored,
    createdAt: value.createdAt,
    updatedAt: value.updatedAt,
  };
}

function workspaceSource({ profile, database, namespace, mode, available, actions, generation, canReview, canCheckOutcome }, actorId) {
  if (!profile || !database || !Array.isArray(actions)) return null;
  const { id, name, revision, backend } = profile;
  if (typeof id !== "string" || !/^[\w-]+$/.test(id) || typeof backend !== "string" || !/^[\w-]+$/.test(backend)
      || typeof name !== "string" || !Number.isSafeInteger(revision) || revision < 1) return null;
  const permits = action => available === true && actions.includes(action);
  const inspect = permits("inspect_catalog");
  if (mode === "server") {
    if (profile.database !== database) return null;
    return { ...publicConnection(profile), mode, available, canTest: permits("test_connection"),
      canInspect: inspect && permits("list_namespaces") };
  }

  const file = { id, name, revision, backend, database, namespace, mode, generation, actorId, available, canInspect: inspect };
  // The same opaque reference has different wire names on legacy profiles.
  if (!validDiagramProfile(file) || [profile.database, profile.snapshotId, profile.writableId, profile.resourceId]
    .some(reference => reference !== undefined && reference !== database)) return null;
  if (mode === "read_only") return { ...file, canQuery: permits("console_read"),
    canBrowse: permits("browse_rows"), canExplain: permits("console_read") && permits("explain"),
    canExport: permits("csv_export") };

  const review = inspect && canReview === true;
  const canPlan = review && permits("migration_review");
  const canBrowse = inspect && permits("browse_rows");
  return { ...file, canReview: review, canPlan, canRebuild: canPlan && permits("migration_apply"),
    canAskAboutSchema: inspect && permits("ai_read"), canImport: inspect && permits("bulk_import"),
    canBrowse, allowRowUpdates: canBrowse && permits("update_row"), canCheckOutcome: canCheckOutcome === true };
}

// Pending save receipts remain checkable even when a working copy is offline.
export function hasWorkingData(item) {
  return item.mode === "read_write" && typeof item.actorId === "string" && Boolean(item.actorId)
    && (item.canBrowse || item.canCheckOutcome);
}

export function workspaceDiscovery({ actorId, connections: descriptions }) {
  const connections = descriptions.map(item => workspaceSource(item, actorId)).filter(Boolean);
  return { actorId, connections, working: connections.filter(hasWorkingData) };
}

export function sourceCaption({ backend, mode, generation }) {
  const kind = mode === "read_write" ? "Working copy" : `Snapshot · Generation ${generation}`;
  return `${backend} · ${kind}`;
}

export function sourceCount(items) {
  if (!items.length) return "No saved connections. Add a connection or ask for access.";
  const unavailable = items.filter(item => !item.canInspect).length;
  const total = `${items.length} saved ${items.length === 1 ? "connection" : "connections"}`;
  return unavailable ? `${total} · ${unavailable} unavailable` : total;
}

// A saved host is user input. Accept simple hostnames and IP literals, never parse a DSN for display.
export function serverAddress({ host, port }) {
  const literal = typeof host === "string" && (/^[\w.-]+$/.test(host) || /^\[?[0-9a-f:]*:[0-9a-f:]+\]?$/i.test(host));
  return literal && (Number.isInteger(port) ? `${host}:${port}` : host);
}

export function publicText(value) {
  return typeof value === "string" && !/[\p{C}\\=]|:\S|\S@\S|^\/|\/\//u.test(value) ? value : "";
}

const shortReference = id => id.length > 16 ? `…${id.slice(-8)}` : id;

function fileSource({ database, namespace, mode, generation }) {
  const access = mode === "read_only" ? "Read-only" : "Working copy";
  return [access, publicText(namespace), generation && `Gen ${generation}`, shortReference(database)].filter(Boolean).join(" · ");
}

export function sourceDescriptions(connections) {
  const labels = new Map();
  const groups = new Map();
  for (const profile of connections) {
    const name = publicText(profile.name) || "Saved connection";
    const engine = profile.backend;
    const server = profile.mode === "server";
    const address = server && serverAddress(profile);
    const source = server ? [address, publicText(profile.database)].filter(Boolean).join(" · ") || "Server" : fileSource(profile);
    const key = [name, engine, source].join("\n").replace(/\s+/g, " ").toLowerCase();
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(profile.id);
    const reason = !profile.available ? "Unavailable" : !profile.canInspect ? "No schema access" : "";
    const action = reason || (profile.mode === "server" ? "Choose schema"
      : profile.mode === "read_only" ? "Open snapshot diagram" : "Open diagram");
    labels.set(profile.id, { name, engine, source, address, reason, action });
  }
  // Only disambiguate otherwise identical rows. Never rely on a unique ID suffix.
  for (const ids of groups.values()) {
    if (ids.length === 1) continue;
    const distinct = new Set(ids.map(shortReference)).size === ids.length;
    for (const id of ids) labels.get(id).name += ` · ${distinct ? shortReference(id) : id}`;
  }
  return labels;
}
