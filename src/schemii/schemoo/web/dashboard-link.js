import { fieldKey, previewOutputs } from "./preview-state.js";

const invalid = "This tile link is incomplete or invalid. Start again from Explore.";

// A dimension has no independent ID. Its position in the saved measure is
// stable only within this exact model revision. Never send source field names.
function fragment({ modelId, measure, groups }) {
  return "#" + new URLSearchParams({
    tile: modelId, revision: measure.modelRevision, measure: measure.id, groups: JSON.stringify(groups),
  });
}

export function dashboardLink({ draft, model, definitionDirty, ready }) {
  if (definitionDirty) throw new Error("Save the model, then select the saved measure again.");
  const { measure, issue } = previewOutputs(draft, model);
  if (!measure || issue) throw new Error(issue || "Choose a saved measure first.");
  if (!ready) throw new Error("Check the preview before opening Schemer. Your draft stays here.");
  const keys = measure.dimensions.map(fieldKey);
  const groups = draft.fields.map(field => keys.indexOf(fieldKey(field)));
  return "/schemer" + fragment({ modelId: model.id, measure: draft.measure, groups });
}

export function parseTileLink(hash) {
  if (hash.length > 3000) throw new Error(invalid);
  const params = new URLSearchParams(hash.slice(1));
  const modelId = params.get("tile");
  const id = params.get("measure"), modelRevision = Number(params.get("revision"));
  let groups;
  try { groups = JSON.parse(params.get("groups")); }
  catch { throw new Error(invalid); }
  const link = { modelId, measure: { id, modelRevision }, groups };
  // Canonical serialization rejects extra, duplicated and missing parameters,
  // including a lost groups parameter that would turn a breakdown into a total.
  if (!/^model_[0-9a-f]{32}$/.test(modelId) || !id || /[\s\0]/u.test(id) || [...id].length > 200
      || !Number.isSafeInteger(modelRevision) || modelRevision < 1 || !Array.isArray(groups)
      || groups.length > 63 || new Set(groups).size !== groups.length
      || groups.some(index => !Number.isInteger(index) || index < 0 || index >= 64)
      || fragment(link) !== hash) throw new Error(invalid);
  return link;
}
