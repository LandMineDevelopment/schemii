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
