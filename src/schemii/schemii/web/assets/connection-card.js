import { element, errorPanel, replace } from "#common/dom.js";
import { createIconButton, setControlLoading } from "#common/ui.js";

export function connectionCard(connection, { onTest, onEdit, onDelete }) {
  const managed = connection.ownership === "schemii";
  const ssl = connection.sslMode === "disable" ? "SSL disabled" : `SSL mode · ${connection.sslMode}`;
  const credentials = managed ? "shared by your organization"
    : connection.credentialStored ? "credential stored" : "credential not stored";
  const description = element("div", {}, [
    element("strong", { text: connection.name }),
    element("p", { text: `${connection.username}@${connection.host}:${connection.port}/${connection.database}` }),
    element("small", { text: `${ssl} · ${credentials} · revision ${connection.revision}` }),
  ]);
  const actions = element("div", { className: "manager-actions ui-action-group end wrap" });
  const card = element("article", { className: "manager-card" }, [description, actions]);
  let test, result, edit;
  if (connection.canTest) {
    test = element("button", { type: "button", text: "Test", className: "ui-button compact",
      attrs: { "aria-label": `Test ${connection.name}` } });
    test.addEventListener("click", () => onTest(connection));
    actions.append(test);
    result = element("div", { className: "connection-result" });
    description.append(result);
  }
  if (!managed) {
    edit = createIconButton({ icon: "edit", label: `Edit ${connection.name}`, tooltip: "Edit connection", className: "compact" });
    const remove = createIconButton({ icon: "delete", label: `Delete ${connection.name}`, tooltip: "Delete connection", className: "compact danger" });
    edit.addEventListener("click", () => onEdit(connection));
    remove.addEventListener("click", () => onDelete(connection));
    actions.append(edit, remove);
  }

  function renderTest(state) {
    if (!test) return;
    setControlLoading(test, state?.loading, { loadingLabel: `Testing ${connection.name}…` });
    const text = state?.loading ? "Testing this PostgreSQL connection…" : state?.result
      ? `Connected to ${state.result.database} · PostgreSQL ${state.result.serverVersion}` : "";
    replace(result, state?.error ? errorPanel(state.error) : text && element("p", { className: "connection-test", text }));
  }

  return { card, edit, renderTest };
}
