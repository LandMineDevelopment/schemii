import { element, replace } from "#common/dom.js";
import { unavailableButton } from "./unavailable.js";
import { actionButton, metadataGrid, valueText } from "./catalog-fields.js";

const MAX_INSPECTOR_ITEMS = 250;

function section(title, count, action = null) {
  const label = element("h3", { text: title });
  if (count !== null) label.append(" ", element("small", { text: count }));
  const heading = element("header", { className: "section-title" }, [label, action]);
  return element("section", { className: "inspector-section" }, heading);
}

function itemCard(title, kind, entries = [], definition = null, actions = [], designId = null) {
  const card = element("article", {
    className: "inspector-item",
    dataset: designId ? { changeObjectId: designId, changeRoot: "" } : {},
  });
  const head = element("header", { className: "inspector-item-head" });
  head.append(element("strong", { text: title }), element("span", { text: kind }));
  card.append(head);
  if (entries.length) {
    const list = element("dl");
    for (const [label, value] of entries) list.append(element("dt", { text: label }), element("dd", { text: valueText(value) }));
    card.append(list);
  }
  if (definition) card.append(element("p", { text: definition }));
  for (const button of actions) button.setAttribute("aria-label", `${button.textContent} ${title}`);
  if (actions.length) card.append(element("div", { className: "inspector-item-actions" }, actions));
  return card;
}

function listOrEmpty(wrapper, items, desired = false) {
  if (!items.length) wrapper.append(element("p", { className: "none-reported", text: desired ? "None in this design." : "None reported by the live catalog." }));
  else wrapper.append(element("div", { className: "inspector-list" }, items));
}

function boundedInspectorList(wrapper, values, renderItem, noun, desired = false) {
  const visible = values.slice(0, MAX_INSPECTOR_ITEMS);
  listOrEmpty(wrapper, visible.map(renderItem), desired);
  if (values.length > visible.length) {
    wrapper.append(element("p", {
      className: "none-reported",
      text: `Showing the first ${visible.length} of ${values.length} ${noun}. Use the downloaded ${desired ? "desired design" : "live catalog JSON"} for the complete set.`,
    }));
  }
}

export function renderInspector({
  inspector,
  empty,
  content,
  title = null,
  table,
  catalog,
  onEditTable = null,
  onAddKey = null,
  onEditKey = null,
  onDeleteKey = null,
  onAddCheck = null,
  onEditCheck = null,
  onDeleteCheck = null,
  onAddIndex = null,
  onEditIndex = null,
  onDeleteIndex = null,
  onAddTrigger = null,
  onEditTrigger = null,
  onDeleteTrigger = null,
  onAddRelationship = null,
  onEditRelationship = null,
  onDeleteRelationship = null,
  showTableDetails = true,
  onPreviewRows = null,
}) {
  inspector.classList.toggle("is-empty", !table);
  empty.hidden = Boolean(table);
  content.hidden = !table;
  replace(content);
  if (title) title.textContent = table?.name || "Table inspector";
  if (!table || !catalog) return;
  const desired = catalog.source === "design";

  if (showTableDetails) {
    const identity = section("Table identity", null, onPreviewRows ? actionButton("Preview rows", onPreviewRows) : null);
    identity.append(metadataGrid([
      ["Namespace", table.namespace],
      ["Kind", table.kind],
      ["Partition", table.isPartition],
      ["Partition key", table.partitionKey],
    ]));
    content.append(identity);
  }

  const relationshipValues = catalog.relationships.filter(relationship =>
    (relationship.sourceNamespace === table.namespace && relationship.sourceTable === table.name)
    || (relationship.targetNamespace === table.namespace && relationship.targetTable === table.name));
  const foreignKeysByColumn = new Map();
  for (const relationship of relationshipValues) {
    if (relationship.sourceNamespace !== table.namespace || relationship.sourceTable !== table.name) continue;
    for (const column of relationship.sourceColumns) {
      const names = foreignKeysByColumn.get(column) || [];
      names.push(relationship.name);
      foreignKeysByColumn.set(column, names);
    }
  }

  if (showTableDetails) {
    const columns = section(
      "Columns",
      table.columns.length,
      desired && onEditTable
        ? actionButton("Edit table", onEditTable)
        : unavailableButton("column-create", "Add column"),
    );
    boundedInspectorList(columns, table.columns, column => {
      const primary = table.primaryKey?.columns?.includes(column.name) || false;
      const collation = column.collationSchema && column.collationName ? `${column.collationSchema}.${column.collationName}` : null;
      return itemCard(column.name, `DB #${column.ordinal}`, [
        ["Data type", column.dataType],
        ["Nullable", column.nullable],
        ["Primary key", primary],
        ["Foreign keys", foreignKeysByColumn.get(column.name) || []],
        ["Default", column.defaultExpression],
        ["Identity", column.identity],
        ["Generated", column.generated],
        ["Collation", collation],
      ], null, desired ? [] : [
        unavailableButton("column-edit", "Edit"),
        unavailableButton("column-delete", "Delete"),
      ], column.designId);
    }, "columns", desired);
    content.append(columns);
  }

  const constraintValues = [
    ...(table.primaryKey ? [{ ...table.primaryKey, displayKind: "Primary key" }] : []),
    ...table.uniqueConstraints.map(item => ({ ...item, displayKind: "Unique" })),
    ...table.checks.map(item => ({ ...item, displayKind: "Check" })),
    ...table.notNullConstraints.map(item => ({ ...item, displayKind: "Not null" })),
    ...table.exclusionConstraints.map(item => ({ ...item, displayKind: "Exclusion" })),
  ];
  const constraints = section(
    "Constraints",
    constraintValues.length,
    desired && (onAddKey || onAddCheck) ? element("span", { className: "section-actions" }, [
      ...(onAddKey ? [actionButton("Add key", onAddKey)] : []),
      ...(onAddCheck ? [actionButton("Add check", onAddCheck)] : []),
    ]) : null,
  );
  boundedInspectorList(constraints, constraintValues, constraint => {
    const editableKey = desired && constraint.designId
      && (constraint.displayKind === "Primary key" || constraint.displayKind === "Unique");
    const editableCheck = desired && constraint.designId && constraint.displayKind === "Check";
    return itemCard(constraint.name, constraint.displayKind, [
      ["Columns", constraint.columns],
      ...(desired ? [] : [["Validated", constraint.validated]]),
      ["Deferrable", constraint.deferrable],
      ["Initially deferred", constraint.initiallyDeferred],
    ], constraint.definition, editableKey ? [
      ...(onEditKey ? [actionButton("Edit", () => onEditKey(constraint))] : []),
      ...(onDeleteKey ? [actionButton("Delete", () => onDeleteKey(constraint), { danger: true })] : []),
    ] : editableCheck ? [
      ...(onEditCheck ? [actionButton("Edit", () => onEditCheck(constraint))] : []),
      ...(onDeleteCheck ? [actionButton("Delete", () => onDeleteCheck(constraint), { danger: true })] : []),
    ] : [], constraint.designId);
  }, "constraints", desired);
  content.append(constraints);

  const indexes = section(
    "Indexes",
    table.indexes.length,
    desired && onAddIndex ? actionButton("Add index", onAddIndex) : null,
  );
  boundedInspectorList(indexes, table.indexes, index => itemCard(index.name, index.method, [
    ["Columns", index.columns || []],
    ["Expression", index.expression],
    ["Unique", index.unique],
    ...(desired ? [] : [["Valid", index.valid]]),
    ["Predicate", index.predicate],
  ], desired ? null : index.definition, desired && index.designId ? [
    ...(onEditIndex ? [actionButton("Edit", () => onEditIndex(index))] : []),
    ...(onDeleteIndex ? [actionButton("Delete", () => onDeleteIndex(index), { danger: true })] : []),
  ] : [], index.designId), "indexes", desired);
  content.append(indexes);

  const triggers = section(
    "Triggers",
    table.triggers.length,
    desired && onAddTrigger ? actionButton("Add trigger", onAddTrigger) : null,
  );
  boundedInspectorList(triggers, table.triggers, trigger => itemCard(trigger.name, "Trigger", [
    ["Timing", trigger.timing?.replaceAll("_", " ")],
    ["Events", trigger.events],
    ["Scope", trigger.orientation],
    ["Function", trigger.functionName],
    ["Condition", trigger.whenExpression],
    ["Enabled", trigger.enabled],
  ], trigger.definition, desired && trigger.designId ? [
    ...(onEditTrigger ? [actionButton("Edit", () => onEditTrigger(trigger))] : []),
    ...(onDeleteTrigger ? [actionButton("Delete", () => onDeleteTrigger(trigger), { danger: true })] : []),
  ] : [], trigger.designId), "triggers", desired);
  content.append(triggers);

  const relationships = section(
    "Relationships",
    relationshipValues.length,
    desired && onAddRelationship ? actionButton("Add relationship", onAddRelationship) : unavailableButton("relationship-create", "Add relationship"),
  );
  boundedInspectorList(relationships, relationshipValues, relationship => {
    const direction = relationship.sourceTable === table.name && relationship.sourceNamespace === table.namespace ? "Outgoing" : "Incoming";
    return itemCard(relationship.name, direction, [
      ["Source", `${relationship.sourceNamespace}.${relationship.sourceTable} (${relationship.sourceColumns.join(", ")})`],
      ["Target", `${relationship.targetNamespace}.${relationship.targetTable} (${relationship.targetColumns.join(", ")})`],
      ["On update", relationship.onUpdate],
      ["On delete", relationship.onDelete],
      ["Match", relationship.matchType],
      ...(desired ? [] : [["Validated", relationship.validated]]),
      ["Deferrable", relationship.deferrable],
      ["Initially deferred", relationship.initiallyDeferred],
    ], relationship.definition, desired ? [
      ...(onEditRelationship ? [actionButton("Edit", () => onEditRelationship(relationship))] : []),
      ...(onDeleteRelationship ? [actionButton("Delete", () => onDeleteRelationship(relationship), { danger: true })] : []),
    ] : [
      unavailableButton("relationship-edit", "Edit"),
      unavailableButton("relationship-delete", "Delete"),
    ], relationship.designId);
  }, "relationships", desired);
  content.append(relationships);
}
