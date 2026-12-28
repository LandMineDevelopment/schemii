import { element, replace } from "#common/dom.js";
import { installSortableList } from "#common/sortable.js";
import { unavailableButton } from "./unavailable.js";
import { createIconButton } from "./ui.js";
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
  columnOrderMode = "database",
  hasCustomColumnOrder = false,
  onColumnOrderModeChange = null,
  onColumnOrderChange = null,
  onResetColumnOrder = null,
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
    const orderControls = !desired && onColumnOrderModeChange
      ? element("div", { className: "column-order-controls", attrs: { "aria-label": "Column display order" } }, [
        ...["database", "custom"].map(mode => {
          const button = element("button", {
            className: `ui-button compact${columnOrderMode === mode ? " active" : ""}`,
            type: "button",
            text: mode === "database" ? "Database" : "Custom",
            attrs: { "aria-pressed": columnOrderMode === mode ? "true" : "false" },
          });
          button.addEventListener("click", () => onColumnOrderModeChange(mode));
          return button;
        }),
        ...(hasCustomColumnOrder && onResetColumnOrder
          ? [actionButton("Reset", onResetColumnOrder)]
          : []),
      ])
      : null;
    const columns = section(
      "Columns",
      table.columns.length,
      desired && onEditTable
        ? actionButton("Edit table", onEditTable)
        : orderControls || unavailableButton("column-create", "Add column"),
    );
    if (!desired && onColumnOrderModeChange) {
      columns.append(element("p", {
        className: "column-order-copy",
        text: columnOrderMode === "custom"
          ? hasCustomColumnOrder
            ? "Custom order is saved by Schemii. DB numbers remain the physical PostgreSQL order."
            : "Drag columns into a display order. PostgreSQL will not be changed."
          : "Physical order reported by PostgreSQL. Choose Custom to arrange this display.",
      }));
    }
    const visibleColumns = !desired && columnOrderMode === "custom"
      ? table.columns
      : table.columns.slice(0, MAX_INSPECTOR_ITEMS);
    const columnCards = visibleColumns.map(column => {
      const primary = table.primaryKey?.columns?.includes(column.name) || false;
      const collation = column.collationSchema && column.collationName ? `${column.collationSchema}.${column.collationName}` : null;
      const card = itemCard(column.name, `DB #${column.ordinal}`, [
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
      if (!desired && columnOrderMode === "custom" && onColumnOrderChange) {
        card.classList.add("live-column-order-row");
        card.dataset.sortKey = column.name;
        const handle = createIconButton({
          icon: "drag",
          label: `Reorder ${column.name}`,
          tooltip: `Drag to reorder ${column.name}`,
          className: "compact live-column-sort-handle",
        });
        handle.dataset.sortHandle = "";
        card.querySelector(".inspector-item-head")?.prepend(handle);
      }
      return card;
    });
    if (!columnCards.length) {
      columns.append(element("p", { className: "none-reported", text: desired ? "None in this design." : "None reported by the live catalog." }));
    } else {
      const list = element("div", {
        className: `inspector-list${!desired && columnOrderMode === "custom" ? " live-column-order-list" : ""}`,
      }, columnCards);
      columns.append(list);
      if (!desired && columnOrderMode === "custom" && onColumnOrderChange) {
        installSortableList(list, {
          itemSelector: ".live-column-order-row",
          itemLabel: item => item.dataset.sortKey,
          onReorder: (_fromIndex, _toIndex, details) => onColumnOrderChange(
            [...list.children].map(item => item.dataset.sortKey),
            details,
          ),
        });
      }
    }
    if (table.columns.length > columnCards.length) {
      columns.append(element("p", {
        className: "none-reported",
        text: `Showing the first ${columnCards.length} of ${table.columns.length} columns. Use the downloaded live catalog JSON for the complete set.`,
      }));
    }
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
