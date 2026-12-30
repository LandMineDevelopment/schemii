import { element, errorPanel, replace } from "#common/dom.js";
import { createIconButton, createIconElement, setControlLoading } from "#common/ui.js";

export function sourceChoice({ name, engine, source, reason, action }, onOpen, opensDialog) {
  const button = element("button", { className: "workspace-source", type: "button", attrs: {
    "aria-label": [name, engine, source, action].join(", "),
    "aria-haspopup": opensDialog && !reason ? "dialog" : null,
  } }, [
    element("span", {}, [
      element("strong", { text: name }), element("span", { className: "workspace-engine", text: engine }),
      reason ? element("span", { className: "workspace-unavailable", text: reason }) : null,
      element("small", { text: source }),
    ]),
  ]);
  button.disabled = Boolean(reason);
  if (!reason) {
    const icon = createIconElement("later");
    icon.classList.add("ui-leading-icon");
    button.append(icon);
    button.addEventListener("click", onOpen);
  }
  return button;
}

export function connectionCard(connection, { label, onOpen, onTest, onEdit, onDelete, working }) {
  const choice = sourceChoice(label, () => onOpen(connection), true);
  const card = element("article", { className: "connection-item" }, [choice]);
  if (connection.mode !== "server") {
    const rows = working.actions(connection, label);
    if (rows) card.append(rows);
    return { card };
  }

  const managed = connection.ownership === "schemii";
  const ssl = connection.sslMode === "disable" ? "SSL disabled" : `SSL mode · ${connection.sslMode}`;
  const credentials = managed ? "shared by your organization"
    : connection.credentialStored ? "credential stored" : "credential not stored";
  choice.querySelector("span").append(element("small", { text: `${ssl} · ${credentials} · revision ${connection.revision}` }));
  const target = `${label.name}, ${label.engine}, ${label.source}`;
  const actions = element("div", { className: "manager-actions ui-action-group end wrap" });
  let test, result, edit;
  if (connection.canTest) {
    test = element("button", { type: "button", text: "Test", className: "ui-button compact",
      attrs: { "aria-label": `Test ${target}` } });
    test.addEventListener("click", () => onTest(connection));
    actions.append(test);
    result = element("div", { className: "connection-result" });
  }
  if (connection.ownership === "user") {
    edit = createIconButton({ icon: "edit", label: `Edit ${target}`, tooltip: "Edit connection", className: "compact" });
    const remove = createIconButton({ icon: "delete", label: `Delete ${target}`, tooltip: "Delete connection", className: "compact danger" });
    edit.addEventListener("click", () => onEdit(connection));
    remove.addEventListener("click", () => onDelete(connection));
    actions.append(edit, remove);
  }
  if (test || edit) card.append(actions);
  if (result) card.append(result);

  function renderTest(state) {
    if (!test) return;
    setControlLoading(test, state?.loading, { loadingLabel: `Testing ${target}…` });
    const text = state?.loading ? "Testing this connection…" : state?.result
      ? `Connected to ${state.result.database} · ${label.engine} ${state.result.serverVersion}` : "";
    replace(result, state?.error ? errorPanel(state.error) : text && element("p", { className: "connection-test", text }));
  }

  return { card, edit, renderTest };
}
