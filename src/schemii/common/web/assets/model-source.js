// Match discovery to the inspected revision before using a source name or capabilities.
export function matchesCatalog(description, catalog) {
  const { profile, available, database, namespace, mode } = description ?? {};
  return available === true && typeof profile?.id === "string" && profile.id === catalog.connectionId
    && profile.revision === catalog.connectionRevision && database === catalog.database
    && (namespace === catalog.namespace || (namespace === null && mode === "server"));
}

export function sourceLabel(description, { database, namespace }) {
  const { profile, mode, generation } = description ?? {};
  if (!profile) return [database, namespace].filter(Boolean).join(".");
  const details = mode === "server" ? [database, namespace || profile.username]
    : [mode === "read_write" ? "Working copy" : "Snapshot", namespace, generation && `Generation ${generation}`];
  return [profile.name, profile.backend, ...details].filter(Boolean).join(" · ");
}

export function modelSource({ profile, database, available, actions, namespace }) {
  return available === true && database && (!profile.database || database === profile.database) && actions.includes("model_read")
    && actions.includes(profile.ownership === "schemii" ? "inspect_readable" : "inspect_catalog")
    && (namespace || actions.includes("list_namespaces"));
}

export function sourceChoices(connections) {
  const counts = new Map();
  const choices = connections.map(connection => {
    const { profile } = connection;
    const label = sourceLabel(connection, connection);
    counts.set(label, (counts.get(label) || 0) + 1);
    return [profile.id, label];
  });
  return choices.map(([id, label]) => [id, counts.get(label) > 1 ? `${label} · ${id}` : label]);
}
