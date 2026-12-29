// Match discovery to the inspected revision before using a source name or capabilities.
export function matchesCatalog(description, catalog) {
  const { profile, available, database, namespace, mode } = description ?? {};
  return available === true && typeof profile?.id === "string" && profile.id === catalog.connectionId
    && profile.revision === catalog.connectionRevision && database === catalog.database
    && (namespace === catalog.namespace || (namespace === null && mode === "server"));
}

export function sourceLabel(description, { database, namespace }) {
  const { profile, mode } = description ?? {};
  if (!profile) return [database, namespace].filter(Boolean).join(".");
  if (mode === "read_only" || mode === "read_write") {
    const engine = profile.backend === "sqlite" ? "SQLite" : profile.backend;
    return [profile.name, engine, mode === "read_write" ? "Working copy" : "Snapshot", namespace].join(" · ");
  }
  return [profile.name, database, namespace || profile.username].filter(Boolean).join(" · ");
}
