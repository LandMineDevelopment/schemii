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

export function sourceAdditionText(sourceAdditions) {
  const parts=[];
  if(sourceAdditions.tables.length)parts.push(`${sourceAdditions.tables.length} new table${sourceAdditions.tables.length===1?"":"s"}`);
  if(sourceAdditions.columns.length)parts.push(`${sourceAdditions.columns.length} new column${sourceAdditions.columns.length===1?"":"s"}`);
  if(sourceAdditions.relationships.length)parts.push(`${sourceAdditions.relationships.length} new connection${sourceAdditions.relationships.length===1?"":"s"} (disabled)`);
  return parts.join(" · ");
}
