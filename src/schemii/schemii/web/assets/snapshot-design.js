import { element, replace } from "#common/dom.js";
import { downloadContent } from "#common/ui.js";
import { createTableBrowser } from "./workspace-browser.js";

const reasons = new Map([
  ["protected_schema", "One or more objects cannot be recreated safely."],
  ["virtual_table_uninspected", "The virtual table was not inspected."],
  ["possible_shadow_table", "This may be a shadow table managed by SQLite."],
  ["view_columns_unavailable", "The view's columns could not be inspected."],
  ["table_flags_unavailable", "SQLite table options are missing."],
  ["unresolved_foreign_key", "A foreign key could not be resolved."],
  ["internal_table", "SQLite manages this internal table."],
  ["internal_object", "SQLite manages this internal object."],
  ["unknown_metadata", "Some schema details could not be verified."],
  ["definition_unavailable", "The native definition is missing."],
  ["columns_unavailable", "The columns could not be inspected."],
  ["table_metadata_unavailable", "The table metadata is incomplete."],
  ["index_metadata_unavailable", "The index metadata is incomplete."],
  ["ambiguous_index", "The index could not be identified reliably."],
  ["automatic_index", "SQLite creates this index from a table constraint. Change the table definition instead."],
  ["automatic_sequence", "SQLite maintains this sequence for AUTOINCREMENT."],
  ["invalid_definition", "Check the syntax of the CREATE statement."],
  ["incomplete_definition", "Enter one complete CREATE statement."],
  ["definition_identity", "Keep the original object kind, name and owning table."],
  ["identity_mismatch", "Keep the original object kind, name and owning table."],
  ["unsupported_definition", "This definition uses an unsupported SQLite feature."],
  ["unresolved_dependency", "Check references to other objects and columns."],
  ["unknown_object", "Choose an existing object in this design."],
  ["duplicate_edit", "Only one definition per object is allowed."],
  ["object_set_changed", "Keep all existing objects without adding or removing any."],
  ["unintended_change", "This would change another definition. Check the related objects."],
  ["definition_mismatch", "SQLite could not preserve the definition exactly."],
  ["recreation_mismatch", "Recreating this design would lose schema details."],
  ["snapshot_cancelled", "Validation was cancelled. Try again."],
  ["snapshot_timeout", "Validation took too long. Try a simpler definition."],
  ["snapshot_busy", "The validator is busy. Try again shortly."],
  ["sqlite_unavailable", "SQLite validation is unavailable."],
  ["snapshot_limit", "This design exceeds SQLite validation limits."],
]);

const identity = object => JSON.stringify([object.kind, object.name]);
const quoted = name => `"${name.replaceAll('"', '""')}"`;
const editable = (design, index) => design?.canEdit && design.eligibility[index]?.role === "definition"
  && design.eligibility[index].editable === true;
const current = design => design?.document.objects[design.selected];
const changes = design => design?.drafts.size || 0;
const editorValue = sql => sql.replace(/\r\n?/g, "\n");

// Textareas normalize line endings, including inside SQLite string literals.
// Splice just the edited range back into the original native text.
function nativeEdit(before, input) {
  if (!before.includes("\r")) return input;
  const previous = editorValue(before);
  let start = 0, end = previous.length, nextEnd = input.length;
  while (start < end && previous[start] === input[start]) start++;
  while (end > start && nextEnd > start && previous[end - 1] === input[nextEnd - 1]) {
    end--;
    nextEnd--;
  }
  let left = start, right = end;
  for (const match of before.matchAll(/\r\n/g)) {
    if (match.index < left) left++;
    if (match.index < right) right++;
    else break;
  }
  return before.slice(0, left) + input.slice(start, nextEnd) + before.slice(right);
}

// A reload can reorder implicit objects. Match by both native identity parts,
// never an ordinal, display label, folded name or dotted path.
function reviewedDesign(result, previous, saved) {
  const { document, eligibility } = result;
  if (document?.engine !== "sqlite" || document.version !== 1 || document.namespace !== "main"
      || !Array.isArray(document.objects) || !Array.isArray(eligibility)
      || document.objects.length !== eligibility.length || typeof result.saved !== "boolean") return null;
  const positions = new Map();
  let covered = result.unavailableReason === null;
  for (const [index, object] of document.objects.entries()) {
    const rule = eligibility[index];
    if (rule?.ordinal !== index || !["table", "view", "index", "trigger"].includes(object?.kind)
        || typeof object.name !== "string" || (object.sql !== null && typeof object.sql !== "string")
        || positions.has(identity(object))) return null;
    positions.set(identity(object), index);
    const definition = rule.role === "definition" && object.sql && rule.editable === true && rule.reason === null;
    const auxiliary = rule.role === "auxiliary" && rule.editable === false;
    if (!definition && !auxiliary) covered = false;
  }

  const drafts = new Map();
  const conflicts = new Set();
  if (previous && !saved) {
    for (const [oldIndex, sql] of previous.drafts) {
      const original = previous.document.objects[oldIndex];
      const index = positions.get(identity(original));
      if (index === undefined) return null;
      const latest = document.objects[index].sql;
      if (sql === latest) continue;
      drafts.set(index, sql);
      if (latest !== original.sql || previous.conflicts.has(oldIndex)) conflicts.add(index);
    }
  }
  const prior = current(previous);
  const selected = prior && positions.get(identity(prior));
  return {
    document, eligibility, drafts, conflicts, saved: result.saved, unavailableReason: result.unavailableReason,
    selected: conflicts.values().next().value ?? selected ?? 0,
    canEdit: covered && result.canEdit === true, canExportSql: covered && result.canExportSql === true,
  };
}

export function createSnapshotDesign({ api, state, update, run, denied, validReload, download = downloadContent }) {
  function active() {
    const s = state();
    return s.designOpen && s.view && !s.busy && !s.blocked && !globalThis.document?.hidden;
  }

  function fail(error) {
    const { busy, design } = state();
    const saving = busy === "designSave";
    if (error.status === 409 || (saving && (!error.status || error.status >= 500 || error.status < 400))) {
      update({ conflict: true, notice: "" });
      return;
    }
    const index = error.details?.ordinal;
    const invalid = Number.isInteger(index) && Boolean(design?.document.objects[index]);
    const fallback = saving ? "Check your definitions and try again."
      : busy === "designLoad" ? "Could not open the design. Try Reload." : "Could not download this version. Try again.";
    const reason = reasons.get(error.code) || fallback;
    update({
      notice: [saving && "Design was not saved.", invalid && `Object ${index + 1}.`, reason].filter(Boolean).join(" "),
      ...(invalid && { design: { ...design, selected: index, invalid: index } }),
    });
  }

  function load(discardLayout = false) {
    if (!active()) return;
    const { view, design } = state();
    const { id, revision, fingerprint } = view.workspace;
    return run("designLoad", async options => {
      const result = await api.design(id, options);
      // Never adopt a newer revision for a layout we haven't seen.
      const fresh = result?.revision > revision && !options.signal.aborted ? await api.open(id, options) : null;
      return { result, fresh };
    }, ({ result, fresh }) => {
      if (!result?.workspaceId || !result.sourceFingerprint) return fail({});
      if (result.workspaceId !== id || result.sourceFingerprint !== fingerprint) return denied();
      if (!Number.isSafeInteger(result.revision) || result.revision < revision
          || (fresh && fresh.workspace?.revision !== result.revision)) return fail({ status: 409 });
      if (result.revision > revision && !validReload(fresh, view.workspace)) return denied();
      const next = reviewedDesign(result, design, false);
      if (!next) return fail({});
      const moved = fresh && JSON.stringify(fresh.tables) !== JSON.stringify(view.tables);
      if (moved && state().dirty && !discardLayout) {
        update({ conflict: true, layoutConflict: true });
        return;
      }
      update({
        design: next, conflict: false, layoutConflict: false,
        ...(fresh && { view: moved ? fresh : { ...view, workspace: fresh.workspace } }),
        ...(moved && { dirty: false }),
        notice: design ? "Latest version loaded." : "",
      });
    }, fail);
  }

  function select(index) {
    const { design } = state();
    if (active() && design?.document.objects[index]) update({ design: { ...design, selected: index } });
  }

  function edit(input) {
    const { design } = state();
    if (!active() || !editable(design, design?.selected)) return;
    const { selected, drafts, conflicts } = design;
    const saved = current(design).sql;
    const wasDraft = drafts.has(selected);
    if (input === editorValue(saved)) {
      drafts.delete(selected);
      conflicts.delete(selected);
    } else drafts.set(selected, nativeEdit(drafts.get(selected) ?? saved, input));
    if (wasDraft !== drafts.has(selected) || design.invalid != null || state().notice) {
      update({ design: { ...design, invalid: null }, notice: "" });
    }
  }

  function resolve(keepDraft) {
    const { design } = state();
    if (!active() || !design) return;
    if (!keepDraft) design.drafts.delete(design.selected);
    design.conflicts.delete(design.selected);
    update({ design: { ...design, invalid: null }, notice: "" });
  }

  function save() {
    const { view, conflict, design } = state();
    if (!active() || conflict || !design?.canEdit || !changes(design) || design.conflicts.size) return;
    const { id, revision, fingerprint } = view.workspace;
    const edits = [];
    for (const [index, object] of design.document.objects.entries()) {
      if (!design.drafts.has(index)) continue;
      const sql = design.drafts.get(index);
      if (!editable(design, index) || !sql.trim()) return fail({ code: "incomplete_definition", details: { ordinal: index } });
      edits.push({ kind: object.kind, name: object.name, sql });
    }
    const body = { expectedRevision: revision, sourceFingerprint: fingerprint, edits };
    return run("designSave", options => api.saveDesign(id, body, options), result => {
      if (!result?.workspaceId || !result.sourceFingerprint) return fail({});
      if (result.workspaceId !== id || result.sourceFingerprint !== fingerprint) return denied();
      const next = reviewedDesign(result, design, true);
      if (!next?.saved || !Number.isSafeInteger(result.revision) || result.revision !== revision + 1) return fail({});
      update({
        view: { ...view, workspace: { ...view.workspace, revision: result.revision } },
        design: next, notice: "Design saved.",
      });
    }, fail);
  }

  function exportFile(format) {
    const { view, conflict, design } = state();
    if (!active() || conflict || !design || changes(design)
        || (format !== "json" && !(format === "sql" && design.canExportSql))) return;
    const { id, revision } = view.workspace;
    return run("designExport", options => api.exportDesign(id, revision, format, options), blob => {
      if (state().blocked || globalThis.document?.hidden) return;
      download(blob, `sqlite-design-r${revision}.${format}`);
      update({ notice: `${format.toUpperCase()} download started.` });
    }, fail);
  }

  return { load, select, edit, resolve, save, exportFile };
}

function metadata(object) {
  const lines = [];
  if (object.kind === "table") {
    const flags = [object.strict && "STRICT", object.without_rowid && "WITHOUT ROWID", object.virtual && "Virtual table"];
    if (flags.some(Boolean)) lines.push(flags.filter(Boolean).join(" · "));
  }
  for (const column of object.columns || []) {
    lines.push([
      quoted(column.name), column.declared_type || "No declared type",
      column.primary_key_position && `Primary key position ${column.primary_key_position}`,
      column.not_null && "NOT NULL", column.default_sql != null && `DEFAULT ${column.default_sql}`,
      ["", "Hidden", "Generated · virtual", "Generated · stored"][column.hidden],
    ].filter(Boolean).join(" · "));
  }
  for (const key of object.foreign_keys || []) {
    const to = key.target_columns ? key.target_columns.map(quoted).join(", ") : "primary key";
    lines.push(`Foreign key (${key.source_columns.map(quoted).join(", ")}) → ${quoted(key.target_table)} (${to})`);
  }
  if (object.kind === "index" || object.kind === "trigger") lines.push(`On ${quoted(object.table_name)}`);
  if (object.index) {
    if (object.index.unique) lines.push("Unique");
    if (object.index.partial) lines.push("Partial index");
    for (const term of object.index.terms) {
      if (term.key) lines.push([term.name == null ? "Expression" : quoted(term.name),
        term.collation, term.descending ? "DESC" : "ASC"].filter(Boolean).join(" · "));
    }
  }
  return lines;
}

function guidance(design) {
  const rule = design.eligibility[design.selected];
  if (rule.reason) return reasons.get(rule.reason) || "This definition is protected.";
  if (!editable(design, design.selected)) return "Read only. You can inspect the recorded SQL.";
  const hint = {
    table: "Include all columns, keys, constraints and table options.",
    index: "Keep the same table and review expressions and partial index conditions.",
    trigger: "Keep the same table or view and include the complete trigger body.",
    view: "Check the columns referenced by dependent objects.",
  }[current(design).kind];
  return `Keep the same kind and name. ${hint}`;
}

function message(state) {
  const { design, conflict, layoutConflict, notice, busy } = state;
  if (busy === "designLoad") return "Loading design…";
  if (busy === "designSave") return "Validating and saving all changed definitions…";
  if (busy === "designExport") return "Preparing download…";
  if (layoutConflict) return "The saved layout changed too. Reload to review replacing your unsaved positions.";
  if (conflict) return "The workspace changed or a save is unconfirmed. Reload to compare with your drafts.";
  if (!design) return notice;
  const locked = !design.canEdit || !design.canExportSql;
  return [
    notice,
    locked && (reasons.get(design.unavailableReason) || "SQLite cannot safely recreate the entire design."),
    locked && !design.canEdit && !design.canExportSql && "Editing and SQL export are unavailable.",
    locked && !changes(design) && "You can download the recorded design as JSON.",
    !design.document.objects.length && "This design contains no objects.",
    design.conflicts.size && "Compare each conflicting draft with the latest definition and choose which to keep.",
    changes(design) && (design.canEdit ? "Save or discard all drafts to download this version."
      : "Discard drafts to download the recorded version."),
    state.dirty && "Save card positions separately on the diagram.",
  ].filter(Boolean).join(" ") || "Change existing CREATE statements, then save them together. Downloads use the version shown here.";
}

export function bindSnapshotDesign(session, confirm) {
  const get = id => document.getElementById(`snapshot-design-${id}`);
  const panel = document.getElementById("snapshot-design");
  const editor = get("editor");
  const status = get("status");
  const actions = session.design;
  const browser = createTableBrowser({
    root: get("browser"), panel, prefix: "snapshot-design-", toggle: get("explore"), summary: get("summary"),
    onLocate(id) {
      actions.select(Number(id));
      if (!panel.hidden) editor.focus();
    },
  });
  let catalog = null;
  let selection = null;
  let buttons = [];

  function markDraft(design, index) {
    const button = buttons[index];
    const object = design.document.objects[index];
    const label = design.conflicts.has(index) ? "Review" : design.drafts.has(index) ? "Draft"
      : design.eligibility[index].role === "protected" ? "Protected" : "";
    button.dataset.draft = String(design.drafts.has(index));
    button.lastElementChild.textContent = [object.kind, label].filter(Boolean).join(" · ");
    button.setAttribute("aria-label", [object.kind, quoted(object.name), label].filter(Boolean).join(" "));
  }

  function renderDefinition(design, busy) {
    const object = current(design);
    const index = design?.selected;
    const draft = design?.drafts.has(index);
    const conflict = design?.conflicts.has(index);
    get("definition").hidden = !object;
    if (object !== selection) {
      selection = object;
      browser.setSelection(object ? String(index) : null);
      get("object").textContent = object ? `${index + 1}. ${object.kind} ${quoted(object.name)}` : "";
      get("help").textContent = object ? guidance(design) : "";
      get("source").textContent = object?.sql ?? (object ? "No native SQL was recorded." : "");
      get("reference-label").textContent = design?.saved ? "Saved definition and metadata" : "Original definition and metadata";
      get("reference").open = Boolean(conflict);
      replace(get("metadata"), ...(object ? metadata(object).map(text => element("li", { text })) : []));
    }
    const value = editorValue(design?.drafts.get(index) ?? object?.sql ?? "");
    if (editor.value !== value) editor.value = value;
    editor.placeholder = object?.sql == null ? "No native SQL was recorded." : "";
    editor.readOnly = busy || !editable(design, index);
    editor.setAttribute("aria-invalid", String(Boolean(object && design.invalid === index)));
    get("keep").hidden = !conflict;
    get("keep").disabled = busy;
    get("reset").hidden = !draft;
    get("reset").disabled = busy;
    if (object) markDraft(design, index);
  }

  function render(state, show) {
    const { design, conflict } = state;
    const busy = Boolean(state.busy);
    const entering = panel.hidden && show;
    panel.hidden = !show;
    if (design && !show) return;
    if (catalog !== design?.document) {
      catalog = design?.document;
      const entries = catalog?.objects.map((object, index) => ({
        id: String(index), name: object.name || '""', columns: object.columns || [], kind: object.kind,
      }));
      browser.setCatalog(null, state.view?.workspace.id ?? null, entries);
      buttons = get("table-matches").querySelectorAll("button");
      buttons.forEach((_, index) => markDraft(design, index));
    }
    get("browser").inert = busy;
    get("reload").disabled = busy;
    get("explore").disabled = busy || !catalog?.objects.length;
    get("save").disabled = busy || conflict || !design?.canEdit || !changes(design) || Boolean(design?.conflicts.size);
    get("json").disabled = busy || conflict || !design || Boolean(changes(design));
    get("sql").disabled = get("json").disabled || !design?.canExportSql;
    get("next").hidden = !changes(design) || (changes(design) === 1 && design.drafts.has(design.selected));
    get("next").disabled = busy || get("next").hidden;
    get("summary").textContent = design ? [
      design.saved ? "Saved design" : "Original schema", `Revision ${state.view.workspace.revision}`,
      `${catalog.objects.length} ${catalog.objects.length === 1 ? "object" : "objects"}`, changes(design) && `${changes(design)} unsaved`,
    ].filter(Boolean).join(" · ") : "";
    const text = show ? message(state) : "";
    if (status.textContent !== text) status.textContent = text;
    status.dataset.warning = String(Boolean(conflict || design && (!design.canEdit || design.conflicts.size || design.invalid != null)));
    renderDefinition(design, busy);
    if (entering) get("title").focus();
  }

  editor.addEventListener("input", () => actions.edit(editor.value));
  panel.addEventListener("keydown", event => {
    if (panel.hidden || event.key.toLowerCase() !== "s" || !(event.ctrlKey || event.metaKey) || event.isComposing) return;
    event.preventDefault();
    if (!event.repeat) actions.save();
  });
  get("reload").addEventListener("click", () => {
    if (!session.state.layoutConflict) return actions.load();
    confirm({
      title: "Replace unsaved card positions?",
      message: "Reload the latest diagram and design. Your local definition drafts and query will stay here.",
      label: "Reload and replace layout", cancelLabel: "Keep editing", callback: () => actions.load(true),
    });
  });
  get("reset").addEventListener("click", () => {
    const selected = current(session.state.design);
    confirm({
      title: "Discard this definition draft?", message: "Other drafts and saved definitions will stay intact.",
      label: "Discard draft", cancelLabel: "Keep editing",
      callback() {
        if (current(session.state.design) === selected) actions.resolve(false);
        editor.focus();
      },
    });
  });
  get("keep").addEventListener("click", () => { actions.resolve(true); editor.focus(); });
  get("next").addEventListener("click", () => {
    const { drafts, selected, conflicts } = session.state.design;
    const indices = [...(conflicts.size ? conflicts : drafts).keys()];
    actions.select(indices[(indices.indexOf(selected) + 1) % indices.length]);
    editor.focus();
  });
  get("save").addEventListener("click", actions.save);
  for (const format of ["json", "sql"]) get(format).addEventListener("click", () => actions.exportFile(format));
  return { render };
}
