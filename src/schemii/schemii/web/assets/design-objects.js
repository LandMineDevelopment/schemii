import { id, validatedName } from "./design.js";
import { deleteDesignCheck, deleteDesignIndex, deleteDesignKey } from "./design-constraints.js";

export function saveDesignView(content, values, randomUUID = crypto.randomUUID.bind(crypto)) {
  const name = validatedName(values.name, "view name");
  const definition = String(values.definition || "").trim().replace(/;+\s*$/, "");
  const kind = values.kind === "materialized_view" ? "materialized_view" : "view";
  if (!definition) throw new Error("Enter the SELECT query that defines this view.");
  if (/^create\s+/i.test(definition)) {
    throw new Error("Enter only the SELECT query body. Schemii generates CREATE VIEW and the view name.");
  }
  const existing = values.viewId
    ? content.views.find(view => view.id === values.viewId)
    : null;
  if (values.viewId && !existing) throw new Error("The view changed while this editor was open. Reload the design and try again.");
  if (existing && existing.name !== name && (content.triggers || []).some(trigger => trigger.relationName === existing.name)) {
    throw new Error(`Delete or retarget the triggers on “${existing.name}” before renaming it.`);
  }
  const duplicateTable = content.tables.some(table => table.name === name);
  const duplicateView = content.views.some(view => view.id !== existing?.id && view.name === name);
  if (duplicateTable || duplicateView) throw new Error(`A table or view named “${name}” already exists in the design.`);
  const view = {
    id: existing?.id || id("view", randomUUID),
    name,
    kind,
    definition,
    populateOnCreate: kind === "materialized_view" ? values.populateOnCreate !== false : null,
  };
  const revised = structuredClone(content);
  if (existing) revised.views = revised.views.map(item => item.id === existing.id ? view : item);
  else revised.views.push(view);
  return { content: revised, view };
}

export function deleteDesignView(content, viewId) {
  const view = content.views.find(item => item.id === viewId);
  if (!view) throw new Error("The selected view is no longer in this design.");
  const revised = structuredClone(content);
  revised.views = revised.views.filter(view => view.id !== viewId);
  return { content: revised };
}

export function saveDesignRoutine(content, values, randomUUID = crypto.randomUUID.bind(crypto)) {
  const definition = String(values.definition || "").trim();
  if (!definition) throw new Error("Enter one CREATE FUNCTION or CREATE PROCEDURE statement.");
  const next = structuredClone(content);
  const routineId = values.routineId || id("function", randomUUID);
  const routine = { id: routineId, definition };
  const existingIndex = next.functions.findIndex(item => item.id === routineId);
  if (values.routineId && existingIndex < 0) throw new Error("The selected routine is no longer in this design.");
  if (existingIndex >= 0) next.functions[existingIndex] = routine;
  else next.functions.push(routine);
  return { content: next, routine };
}

export function deleteDesignRoutine(content, routineId) {
  const next = structuredClone(content);
  if (!next.functions.some(routine => routine.id === routineId)) {
    throw new Error("The selected routine is no longer in this design.");
  }
  next.functions = next.functions.filter(routine => routine.id !== routineId);
  return next;
}

export function saveDesignTrigger(content, values, randomUUID = crypto.randomUUID.bind(crypto)) {
  const definition = String(values.definition || "").trim();
  if (!definition) throw new Error("Enter one CREATE TRIGGER statement.");
  const next = structuredClone(content);
  if (!next.triggers) next.triggers = [];
  const triggerId = values.triggerId || id("trigger", randomUUID);
  const trigger = { id: triggerId, definition };
  const existingIndex = next.triggers.findIndex(item => item.id === triggerId);
  if (values.triggerId && existingIndex < 0) throw new Error("The selected trigger is no longer in this design.");
  if (existingIndex >= 0) next.triggers[existingIndex] = trigger;
  else next.triggers.push(trigger);
  return { content: next, trigger };
}

export function deleteDesignTrigger(content, triggerId) {
  const next = structuredClone(content);
  if (!(next.triggers || []).some(trigger => trigger.id === triggerId)) {
    throw new Error("The selected trigger is no longer in this design.");
  }
  next.triggers = next.triggers.filter(trigger => trigger.id !== triggerId);
  return next;
}

export function saveDesignType(content, values, randomUUID = crypto.randomUUID.bind(crypto)) {
  const definition = String(values.definition || "").trim();
  if (!definition) throw new Error("Enter one CREATE TYPE AS ENUM or CREATE DOMAIN statement.");
  const next = structuredClone(content);
  if (!next.types) next.types = [];
  const typeId = values.typeId || id("type", randomUUID);
  const designType = { id: typeId, definition };
  const existingIndex = next.types.findIndex(item => item.id === typeId);
  if (values.typeId && existingIndex < 0) throw new Error("The selected type is no longer in this design.");
  if (existingIndex >= 0) next.types[existingIndex] = designType;
  else next.types.push(designType);
  return { content: next, designType };
}

export function deleteDesignType(content, typeId) {
  const next = structuredClone(content);
  if (!(next.types || []).some(designType => designType.id === typeId)) {
    throw new Error("The selected type is no longer in this design.");
  }
  next.types = next.types.filter(designType => designType.id !== typeId);
  return next;
}

export function deleteDesignObject(content, objectId) {
  const table = content.tables.find(item => item.id === objectId);
  if (table) {
    const next = structuredClone(content);
    next.tables = next.tables.filter(item => item.id !== objectId);
    return { content: next, object: table, kind: "table" };
  }
  for (const owner of content.tables) {
    const column = owner.columns.find(item => item.id === objectId);
    if (column) {
      if (owner.columns.length === 1) throw new Error(`Delete table “${owner.name}” instead of its only column.`);
      const next = structuredClone(content);
      next.tables.find(item => item.id === owner.id).columns = owner.columns.filter(item => item.id !== objectId);
      return { content: next, object: column, kind: "column" };
    }
    if (owner.keys.some(item => item.id === objectId)) {
      const result = deleteDesignKey(content, owner.id, objectId);
      return { ...result, object: result.key, kind: "key" };
    }
    if (owner.checks.some(item => item.id === objectId)) {
      const result = deleteDesignCheck(content, owner.id, objectId);
      return { ...result, object: result.check, kind: "check" };
    }
    if (owner.indexes.some(item => item.id === objectId)) {
      const result = deleteDesignIndex(content, owner.id, objectId);
      return { ...result, object: result.index, kind: "index" };
    }
  }
  const relationship = content.relationships.find(item => item.id === objectId);
  if (relationship) {
    const next = structuredClone(content);
    next.relationships = next.relationships.filter(item => item.id !== objectId);
    return { content: next, object: relationship, kind: "relationship" };
  }
  const view = content.views.find(item => item.id === objectId);
  if (view) return { ...deleteDesignView(content, objectId), object: view, kind: "view" };
  const routine = content.functions.find(item => item.id === objectId);
  if (routine) return { content: deleteDesignRoutine(content, objectId), object: routine, kind: "routine" };
  const trigger = (content.triggers || []).find(item => item.id === objectId);
  if (trigger) return { content: deleteDesignTrigger(content, objectId), object: trigger, kind: "trigger" };
  const designType = (content.types || []).find(item => item.id === objectId);
  if (designType) return { content: deleteDesignType(content, objectId), object: designType, kind: "type" };
  throw new Error("The selected object is no longer in this design.");
}
