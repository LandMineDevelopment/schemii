import { element, replace } from "#common/dom.js";

export const backup = "Ask an administrator to stop writes and mount an immutable snapshot that matches this working copy byte for byte. After any write, prepare a fresh snapshot. Reopen the diagram and review again.";

function eligible({ live, comparison, designOpen, conflict, blocked }) {
  return designOpen && !blocked && !conflict && live?.mode === "read_write" && live.canReview
    && (comparison === null || comparison === "current");
}

// A rebuild plan describes one changed table. Only the provider can verify
// its definition, dependencies, data and matching backup.
export function reviewedTable({ design, review }) {
  const object = review?.length === 1 && design.document.objects[review[0]];
  return object?.kind === "table" ? object : null;
}

export function reviewNotice({ design, live, review, pendingReview }) {
  if (!review || pendingReview) return "";
  if (!review.length) return "No definition changes. The saved design matches the working copy.";
  const { name, kind } = design.document.objects[review[0]];
  if (kind !== "table") return `Export only. A rebuild cannot apply changes to the ${kind} ${JSON.stringify(name)}.`;
  if (review.length > 1) return `${review.length} tables changed. A rebuild requires exactly one changed table. Keep one edit or export the design.`;
  if (!live.canPlan) return "Rebuild review is unavailable. Ask an administrator to check Review schema permission and backup availability.";
  return `Choose Review rebuild to have the provider check ${JSON.stringify(name)} and verify the backup. This check leaves the copy unchanged.`;
}

export function focusDefinition(session, index) {
  session.design.select(index);
  document.getElementById("snapshot-design-editor").focus();
}

export function reviewWorkingDesign({ state, run, update, api, denied }) {
  const { design, busy, view } = state;
  if (!eligible(state) || busy || !design?.saved || design.drafts.size || globalThis.document?.hidden) return;
  const { id, revision, fingerprint } = view.workspace;
  return run("designReview", options => api.review(id, revision, options), result => {
    if (result.workspaceId !== id || result.revision !== revision || result.sourceFingerprint !== fingerprint
        || result.designFingerprint !== design.document.fingerprint || !Array.isArray(result.changes)) return denied();
    const positions = new Map(design.document.objects.map(({ kind, name }, index) => [JSON.stringify([kind, name]), index]));
    const review = result.changes.map(({ kind, name }) => positions.get(JSON.stringify([kind, name])));
    if (review.includes(undefined)) return denied();
    const blocked = review.findIndex(index => design.document.objects[index].kind !== "table");
    if (blocked > 0) review.unshift(...review.splice(blocked, 1));
    update({ review, comparison: "current", design: { ...design, selected: review[0] ?? design.selected } });
  }, error => {
    if (error.code === "working_stale") update({ comparison: "changed",
      notice: "The working schema changed. Inspect the source again to start a new diagram. Your saved design is intact." });
    else if (error.status === 409) update({ conflict: true });
    else update({ notice: "Could not check the working copy. Retry review when the source is available." });
  });
}

export function bindWorkingReview(session) {
  const button = document.getElementById("snapshot-design-review");
  const list = document.getElementById("snapshot-design-changes");
  const editor = document.getElementById("snapshot-design-editor");
  button.addEventListener("click", async () => {
    await session.review();
    if (session.state.designOpen && document.activeElement === document.body)
      (list.firstElementChild || (button.hidden ? editor : button)).focus();
  });
  let shown;
  return (state, visible) => {
    const { design, review } = state;
    button.hidden = !visible || !eligible(state) || !design?.saved;
    button.disabled = Boolean(state.busy || design?.drafts.size);
    const entries = visible && !state.busy && review?.length ? review : null;
    if (entries === shown) return;
    shown = entries;
    list.hidden = !entries;
    replace(list);
    if (!entries) return;
    const table = reviewedTable(state);
    for (const index of entries) {
      const { kind, name } = design.document.objects[index];
      const first = !table && index === entries[0];
      const select = element("button", { type: "button", className: "ui-button compact",
        text: `${first ? "Open definition · " : ""}${kind} · ${name}`, attrs: { "aria-describedby": "snapshot-design-status" } });
      select.addEventListener("click", () => focusDefinition(session, index));
      list.append(select);
    }
    if (table) list.append(element("details", {}, [
      element("summary", { text: "Backup requirements" }), backup,
    ]));
  };
}

const requirements = new Map([
  ["objects", "A rebuild must leave all other objects, including automatic indexes, unchanged."],
  ["plain_table", "Both definitions need plain INTEGER, REAL, TEXT or BLOB columns without defaults, checks or extra clauses. Keep the same STRICT setting."],
  ["primary_key", "Keep the original INTEGER PRIMARY KEY that identifies each row."],
  ["index", "A rebuild requires a table without indexes, including automatic indexes."],
  ["foreign_key", "A rebuild requires an independent table with no incoming or outgoing foreign keys."],
  ["columns", "Only append nullable columns or add NOT NULL to existing non-key columns. Keep names, types and column order."],
  ["required_values", "Adding NOT NULL requires a value in every existing row. Keep the column nullable or fill missing values first."],
  ["stored_values", "Existing values must match the declared column types. Use finite numbers for REAL columns."],
  ["row_projection", "Review must read every column and row ID. Avoid hidden columns and names such as _rowid_ that hide row IDs."],
  ["schema", "Review requires a schema without views, triggers, partial indexes or tables with inaccessible row IDs."],
]);

export function rebuildRequirement(error) {
  if (error.status === 403 && error.code === "working_denied") return requirements.get(error.details?.rebuild);
}

export function rebuildDetails(state, plan) {
  const proposed = reviewedTable(state);
  const before = state.view.catalog.objects.find(item => item.kind === "table" && item.name === plan.table);
  const names = columns => columns.map(name => JSON.stringify(name)).join(", ");
  const tightened = before.columns.filter((column, i) => !column.not_null && proposed.columns[i].not_null);
  return [
    element("p", { text: `${plan.rows} existing ${plan.rows === 1 ? "row" : "rows"} · ${plan.requiredBytes.toLocaleString()} bytes required · Backup verified` }),
    element("p", { text: `Copy by name · ${names(plan.columns)}` }),
    plan.additions.length && element("p", { text: `Add with NULL · ${names(plan.additions)}` }),
    tightened.length && element("p", { text: `Require a value · ${names(tightened.map(c => c.name))}` }),
    element("details", {}, [element("summary", { text: "Current and proposed definitions" }),
      element("h3", { text: "Current" }), element("pre", { text: before.sql }),
      element("h3", { text: "Proposed" }), element("pre", { text: proposed.sql })]),
  ].filter(Boolean);
}
