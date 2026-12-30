export const byId = id => document.getElementById(id);

// Resolve static controls once. Keep nonstandard aliases explicit.
export function workspaceElements() {
  const elements = {
    inspectorBody: byId("table-inspector-body"),
    inspectorToggle: byId("table-inspector-toggle"),
    inspectorClose: byId("table-inspector-close"),
    inspectorDataToolsButton: byId("table-data-tools-button"),
    inspectorTitle: byId("table-inspector-title"),
    inspectorEyebrow: byId("table-inspector-eyebrow"),
  };
  for (const id of [
    "runtime-dot", "runtime-status", "workspace-title", "connections-button", "refresh-catalog-button", "save-layout-button",
    "download-catalog-button", "download-catalog-label", "export-design-sql-button",

    "main-layout", "tool-rail", "canvas", "canvas-stage", "tables-layer", "relationship-lines",
    "catalog-state", "conflict-banner", "conflict-message", "apply-connection-layout-button",
    "reload-conflict-button", "zoom-output", "relationship-output", "relationship-authoring-banner",
    "relationship-authoring-step", "relationship-authoring-instruction", "cancel-relationship-authoring",
    "review-key-authoring", "fit-button", "create-table-button", "create-relationship-button",
    "create-key-button", "create-index-button", "zoom-in-button", "zoom-out-button",

    "inspector", "inspector-structure-panel", "inspector-data-workspace", "inspector-rows-header",
    "inspector-data-actions", "show-inspector-rows", "show-inspector-console", "inspector-rows-content",
    "inspector-console-content", "maximize-inspector-data", "minimize-inspector-data",
    "inspector-rows-title", "inspector-rows-body", "inspector-rows-status", "refresh-inspector-rows",
    "open-full-row-preview", "inspector-sql-draft", "clear-inspector-sql", "run-inspector-sql",
    "cancel-inspector-sql", "inspector-sql-status", "inspector-sql-results", "inspector-empty-copy",
    "inspector-empty", "inspector-content", "inspector-table-form", "inspector-table-name",
    "inspector-design-columns", "inspector-column-count", "add-inspector-column-button",
    "discard-inspector-table-button", "save-inspector-table-button", "inspector-table-status",
    "delete-table-button",

    "catalog-stats", "views-list", "views-search", "view-detail", "browse-views-tool",
    "create-view-tool", "views-source-label",

    "workspaces-dialog", "connections-dialog", "connections-count", "connections-list", "connections-status",
    "reload-connections-button", "add-connection-button", "connection-editor-dialog", "connection-form",
    "connection-editor-title", "connection-editor-copy", "connection-name", "connection-host",
    "connection-port", "connection-database", "connection-username", "connection-password",
    "connection-ssl-mode", "connection-timeout", "remove-credential-row", "remove-credential",
    "connection-form-status", "save-connection-button", "reload-editor-connection",
    "connection-impact-dialog", "connection-impact-title", "connection-impact-copy",
    "connection-impact-status", "connection-impact-list", "refresh-connection-impact",
    "delete-reviewed-connection",

    "design-table-dialog", "design-table-form", "design-table-title", "design-table-copy",
    "design-table-name", "design-columns", "add-design-column-button", "design-table-status",
    "save-design-table-button",

    "design-view-dialog", "design-view-form", "design-view-title", "design-view-copy",
    "design-view-name", "design-view-kind", "design-view-population-row", "design-view-populate",
    "design-view-definition", "design-view-preview", "design-view-status", "save-design-view-button",
    "generated-expression-help-dialog",

    "design-key-dialog", "design-key-form", "design-key-title", "design-key-table", "design-key-kind",
    "design-key-name", "design-key-columns", "design-key-status", "save-design-key-button",

    "design-check-dialog", "design-check-form", "design-check-title", "design-check-table",
    "design-check-name", "design-check-expression", "design-check-dependencies", "design-check-status",
    "save-design-check-button",

    "design-index-dialog", "design-index-form", "design-index-title", "design-index-table",
    "design-index-name", "design-index-method", "design-index-unique", "design-index-columns",
    "design-index-expression", "design-index-expression-dependencies", "design-index-predicate",
    "design-index-predicate-dependencies", "design-index-status", "save-design-index-button",

    "design-relationship-dialog", "design-relationship-form", "design-relationship-title",
    "design-relationship-copy", "design-relationship-name", "design-relationship-source",
    "design-relationship-target", "design-relationship-key", "design-relationship-mappings",
    "reselect-design-relationship", "design-relationship-type-alignment",
    "design-relationship-on-update", "design-relationship-on-delete", "design-relationship-deferrable",
    "design-relationship-deferred", "design-relationship-status", "save-design-relationship-button",

    "functions-button", "functions-dialog", "functions-source", "functions-copy", "functions-search",
    "functions-count", "functions-list", "create-function-button", "design-routine-dialog",
    "design-routine-form", "design-routine-title", "design-routine-definition", "design-routine-preview",
    "design-routine-status", "save-design-routine-button",

    "types-button", "types-dialog", "types-search", "types-count", "types-list", "create-type-button",
    "design-type-dialog", "design-type-form", "design-type-title", "design-type-definition",
    "design-type-preview", "design-type-status", "save-design-type-button",

    "design-trigger-dialog", "design-trigger-form", "design-trigger-title", "design-trigger-definition",
    "design-trigger-preview", "design-trigger-status", "save-design-trigger-button",
    "delete-design-trigger-button",

    "objects-button", "objects-dialog", "objects-source", "objects-copy", "objects-search",
    "objects-count", "objects-list",

    "relation-preview-dialog", "relation-preview-title", "relation-preview-copy",
    "relation-preview-body", "relation-preview-status", "create-trigger-button",

    "review-migration-button", "undo-design-button", "redo-design-button", "reset-design-button",

    "dependency-impact-dialog", "dependency-impact-title", "dependency-impact-copy",
    "dependency-impact-status", "dependency-impact-tree",
  ]) {
    const key = id.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
    elements[key] = byId(id);
  }
  return elements;
}
