import { publicText, serverAddress } from "./source-identity.js";

// Match discovery to the inspected revision before using a source name or capabilities.
export function matchesCatalog(description, catalog) {
  const { profile, available, database, namespace, mode } = description ?? {};
  return available === true && typeof profile?.id === "string" && profile.id === catalog.connectionId
    && profile.revision === catalog.connectionRevision && database === catalog.database
    && (namespace === catalog.namespace || (namespace === null && mode === "server"));
}

function sourceTitle({ profile, mode, generation, database, namespace }) {
  const details = mode === "server" ? [serverAddress(profile), publicText(database), publicText(profile.username)]
    : [mode === "read_write" ? "Working copy" : "Snapshot", publicText(namespace), generation && `Generation ${generation}`];
  return [publicText(profile.name) || "Saved connection", profile.backend, ...details].filter(Boolean).join(" · ");
}

// Carry the same disambiguator from discovery through schema review and saved actions.
export function labeledSources(connections) {
  const counts = new Map();
  const titles = connections.map(connection => sourceTitle(connection).replace(/\s+/g, " "));
  for (const title of titles) counts.set(title, (counts.get(title) || 0) + 1);
  return connections.map((source, i) => ({
    ...source, title: counts.get(titles[i]) > 1 ? `${titles[i]} · ${source.profile.id}` : titles[i],
  }));
}

export function sourceLabel(description, { connectionId, database, namespace }) {
  if (!description) return [publicText(database), publicText(namespace), publicText(connectionId)].filter(Boolean).join(" · ");
  return [description.title ?? sourceTitle(description), description.mode === "server" && publicText(namespace)].filter(Boolean).join(" · ");
}

export function modelSource({ profile, database, available, actions, namespace }) {
  return available === true && database && (!profile.database || database === profile.database) && actions.includes("model_read")
    && actions.includes(profile.ownership === "schemii" ? "inspect_readable" : "inspect_catalog")
    && (namespace || actions.includes("list_namespaces"));
}
