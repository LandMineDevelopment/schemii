import { array, humanizeIdentifier, JOURNEY_STAGE_IDS, text } from "./inspection-map.js";

const ROUTE_OWNER_GROUPS = [
  { id: "owner:common", label: "Common", description: "schemii.common" },
  { id: "owner:schemii", label: "Schemii", description: "schemii.schemii" },
  { id: "owner:schemoo", label: "Schemoo", description: "schemii.schemoo" },
  { id: "owner:schemer", label: "Schemer", description: "schemii.schemer" },
];

const OWNER_ORDER = new Map(ROUTE_OWNER_GROUPS.map((group, index) => [group.id, index]));

function groupLabel(value) {
  return humanizeIdentifier(text(value).replace(/[-_]+/g, " "))
    .replace(/\bApi\b/g, "API")
    .replace(/\bAi\b/g, "AI")
    .replace(/\bOauth\b/g, "OAuth")
    .replace(/\bSql\b/g, "SQL")
    .replace(/\bPostgres\b/g, "PostgreSQL");
}

function sourceModuleArea(module, fallback) {
  const parts = text(module).split(".").filter(Boolean);
  const ownershipIndex = parts.findIndex((part, index) => (
    part === "common" || (part === "schemii" && index > 0)
  ));
  const area = ownershipIndex >= 0 ? parts[ownershipIndex + 1] : parts.at(-2);
  const source = text(area, fallback);
  return {
    id: source.toLocaleLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "other",
    label: groupLabel(source),
    description: text(module),
  };
}

function routeOwnership(route) {
  const moduleParts = text(route.endpoint.module).split(".").filter(Boolean);
  let owner = OWNER_ORDER.has(`owner:${moduleParts[1]}`) ? moduleParts[1] : "";
  if (!owner) {
    const pathOwner = route.path.match(/^\/api\/v1\/(schemii|schemoo|schemer)(?:\/|$)/)?.[1];
    owner = pathOwner || "common";
  }
  return ROUTE_OWNER_GROUPS[OWNER_ORDER.get(`owner:${owner}`) ?? 0];
}

function routeFeature(route, owner) {
  const tag = array(route.contract?.tags)
    .map(value => text(value).toLocaleLowerCase())
    .find(value => value && !["ungrouped", owner].includes(value));
  if (tag) {
    const normalized = tag
      .replace(new RegExp(`^${owner}-`), "")
      .replace(/-planned$/, "");
    if (normalized) return groupLabel(normalized);
  }
  const area = sourceModuleArea(route.endpoint.module, "routes");
  return area.id === owner ? "Routes" : area.label;
}

function sourceEntryGroup(object, fallback) {
  const area = sourceModuleArea(object.module, fallback);
  return { ...area, id: `module:${area.id}` };
}

export function entriesForLens(model, lens) {
  if (lens === "database") {
    return model.database.operations.map(operation => {
      const group = sourceEntryGroup(operation.implementation, "database");
      const labels = [operation.title, group.label, operation.implementation.module].join(" ");
      return {
        id: operation.id,
        type: "database",
        title: operation.title,
        subtitle: operation.implementation.qualname,
        searchText: `${labels.toLocaleLowerCase()} ${operation.searchText}`,
        roots: [operation.implementation.id],
        operation,
        groupId: group.id,
        groupLabel: group.label,
        groupDescription: group.description,
      };
    });
  }
  if (lens === "internals") {
    return model.components.map(component => {
      const group = sourceEntryGroup(component.implementation, component.implementation.kind);
      const entry = {
        id: component.id,
        type: "component",
        title: component.implementation.name,
        subtitle: component.contracts.map(contract => contract.name).join(" · ") || component.implementation.kind,
        roots: component.methods.map(method => method.id),
        component,
        groupId: group.id,
        groupLabel: group.label,
        groupDescription: group.description,
      };
      entry.searchText = entrySearchText(entry);
      return entry;
    });
  }
  return model.routes.map(route => {
    const group = routeOwnership(route);
    const owner = group.id.replace("owner:", "");
    const entry = {
      id: route.id,
      type: "route",
      title: route.contract?.summary || humanizeIdentifier(route.endpoint.name),
      subtitle: `${route.method.toUpperCase()} ${route.path}`,
      path: route.path,
      method: route.method,
      lifecycle: route.contract?.lifecycle || "implemented",
      roots: route.rootObjectIds,
      route,
      groupId: group.id,
      groupLabel: group.label,
      groupDescription: group.description,
      featureLabel: routeFeature(route, owner),
    };
    entry.searchText = entrySearchText(entry);
    return entry;
  });
}

function entrySearchText(entry) {
  if (entry.type === "route") {
    return [
      entry.id,
      entry.title,
      entry.subtitle,
      entry.method,
      entry.path,
      entry.lifecycle,
      entry.groupLabel,
      entry.featureLabel,
      entry.route.operationId,
      entry.route.endpoint.name,
      entry.route.endpoint.qualname,
      entry.route.endpoint.module,
      entry.route.endpoint.docstring,
      ...array(entry.route.contract?.tags),
      ...array(entry.route.contract?.schemas),
    ].filter(Boolean).join(" ").toLocaleLowerCase();
  }
  if (entry.type === "component") {
    return [
      entry.id,
      entry.title,
      entry.subtitle,
      entry.groupLabel,
      entry.component.implementation.qualname,
      entry.component.implementation.module,
      ...entry.component.contracts.flatMap(contract => [contract.name, contract.qualname]),
      ...entry.component.methods.flatMap(method => [method.name, method.qualname, method.docstring]),
    ].filter(Boolean).join(" ").toLocaleLowerCase();
  }
  return entry.searchText;
}

export function buildEntryCatalog(entries, {
  query = "",
  groupId = "all",
  includeEmptyRouteOwners = false,
} = {}) {
  const allGroups = new Map();
  if (includeEmptyRouteOwners) {
    for (const group of ROUTE_OWNER_GROUPS) {
      allGroups.set(group.id, { ...group, entries: [] });
    }
  }
  for (const entry of entries) {
    if (!allGroups.has(entry.groupId)) {
      allGroups.set(entry.groupId, {
        id: entry.groupId,
        label: entry.groupLabel,
        description: entry.groupDescription,
        entries: [],
      });
    }
    allGroups.get(entry.groupId).entries.push(entry);
  }
  const availableGroups = [...allGroups.values()].sort((left, right) => {
    const leftOrder = OWNER_ORDER.get(left.id);
    const rightOrder = OWNER_ORDER.get(right.id);
    if (leftOrder !== undefined || rightOrder !== undefined) {
      return (leftOrder ?? ROUTE_OWNER_GROUPS.length) - (rightOrder ?? ROUTE_OWNER_GROUPS.length);
    }
    return left.label.localeCompare(right.label);
  });
  const normalizedQuery = text(query).toLocaleLowerCase();
  const groups = availableGroups.map(group => ({
    ...group,
    entries: group.entries.filter(entry => (
      (groupId === "all" || group.id === groupId)
      && (!normalizedQuery || entry.searchText.includes(normalizedQuery))
    )),
  })).filter(group => group.entries.length);
  return {
    groups,
    availableGroups,
    totalCount: entries.length,
    visibleCount: groups.reduce((count, group) => count + group.entries.length, 0),
  };
}

export function routeFeatureGroups(entries) {
  const groups = new Map();
  for (const entry of entries) {
    const label = text(entry.featureLabel, "Other");
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(entry);
  }
  return [...groups.entries()].map(([label, featureEntries]) => ({
    id: label.toLocaleLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "other",
    label,
    entries: featureEntries,
  }));
}

export function mapLocation({ pathname, search }, compact = false) {
  const params = new URLSearchParams(search);
  const initial = pathname === "/api-map" ? "api" : pathname === "/db-map" ? "database" : "e2e";
  const lens = ["e2e", "api", "internals", "database"].includes(params.get("lens")) ? params.get("lens") : initial;
  const depth = params.get("depth");
  return {
    lens,
    entryId: params.get("entry") || params.get("operation"),
    stage: lens === "e2e" && JOURNEY_STAGE_IDS.includes(params.get("stage")) ? params.get("stage") : null,
    rootObjectId: params.get("root"),
    depth: depth === "all" ? "all" : ["1", "3"].includes(depth) ? Number(depth) : compact ? 1 : 3,
    showOutcomes: params.get("outcomes") === "1",
  };
}
