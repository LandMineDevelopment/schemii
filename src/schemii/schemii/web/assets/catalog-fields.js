import { element } from "#common/dom.js";

export function valueText(value) {
  if (value === null || value === undefined || value === "") return "Not set";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) return value.join(", ") || "None";
  return String(value);
}

export function metadataGrid(entries) {
  const list = element("dl", { className: "metadata-grid" });
  for (const [label, value] of entries) {
    const item = element("div");
    item.append(element("dt", { text: label }), element("dd", { text: valueText(value) }));
    list.append(item);
  }
  return list;
}

export function actionButton(label, onClick, { danger = false } = {}) {
  const button = element("button", {
    className: `ui-button compact${danger ? " danger" : ""}`,
    type: "button",
    text: label,
  });
  button.addEventListener("click", onClick);
  return button;
}
