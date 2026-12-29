import { element, replace } from "#common/dom.js";
import { downloadContent } from "#common/ui.js";
import { coverageWarnings } from "./snapshot-coverage.js";
import { reviewNotice } from "./snapshot-review.js";
import { createTableBrowser } from "./workspace-browser.js";

const reasons = new Map([
  ["protected_schema", "One or more objects cannot be recreated safely."],
  ...coverageWarnings,
  ["internal_object", "SQLite manages this internal object."],
  ["unknown_metadata", "Some schema details could not be verified."],
  ["definition_unavailable", "The native definition is missing."],
  ["columns_unavailable", "The columns could not be inspected."],
  ["table_metadata_unavailable", "The table metadata is incomplete."],
  ["index_metadata_unavailable", "The index metadata is incomplete."],
  ["ambiguous_index", "The index could not be identified reliably."],
  ["automatic_index", "SQLite creates this index from a table constraint. Change the table definition instead."],
  ["automatic_sequence", "SQLite maintains this sequence for AUTOINCREMENT."],
  ["invalid_document", "SQLite could not verify the saved design."],
  ["invalid_catalog", "SQLite could not verify the recorded schema."],
  ["protected_object", "This object cannot be recreated safely."],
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
  ["positional_dependency", "The column order changed. Name the columns in the INSERT or SELECT. For IN or NOT IN, use a subquery with named columns."],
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
const needsReview = design => Boolean(design?.conflicts.size || design?.lineReviews.size);
const canSave = design => design?.canEdit && changes(design) && !needsReview(design);
const editorValue = sql => sql.replace(/\r\n?/g, "\n");
const cutLimit = 16;
const definitionLimit = 8192;

// A textarea only exposes LF. Recover each break from the last verified edit,
// including unchanged spans inside a paste. If equally short edits disagree
// on a break's bytes, keep the displayed LF pending explicit review.
function nativeEdit(before, input, pendingCuts) {
  if (!input.includes("\n") || (!pendingCuts && !before.includes("\r"))) return { sql: input };
  const previous = editorValue(before);
  let start = 0, end = previous.length, nextEnd = input.length;
  while (start < end && previous[start] === input[start]) start++;
  while (end > start && nextEnd > start && previous[end - 1] === input[nextEnd - 1]) {
    end--;
    nextEnd--;
  }
  const removed = previous.slice(start, end), added = input.slice(start, nextEnd);
  // A new break could be a paste or a grouped undo from a different cut.
  // Only an exact checkpoint can restore those bytes without confirmation.
  const review = pendingCuts && added.includes("\n");
  if (!before.includes("\r")) return { sql: input, review };
  // Ordinary typing within one line never changes the order of breaks.
  if (!removed.includes("\n") && !added.includes("\n")) {
    const breaks = before.match(/\r\n?|\n/g);
    let at = 0;
    const sql = input.replace(/\n/g, () => breaks[at++]);
    if (editorValue(sql) === input) return { sql };
  }
  const aligned = alignBreaks(previous, input, before.match(/\r\n?|\n/g));
  if (review) return { sql: aligned.sql, review: true };
  // Whitespace alone cannot reorder quoted spans. A unique alignment is
  // enough even when two different native values look alike in the editor.
  if (aligned.review || (!removed.trim() && !added.trim())) return aligned;
  return preserveQuotedSpans(before, aligned.sql);
}

// Confirm LF accepts the displayed draft only. Its edits can themselves
// remove native breaks, and earlier cuts can still be undone afterwards.
function advanceLineBase({ before, cuts = [], truncated = false }, sql, confirmed = false) {
  // Keep intervening LF cuts too, so undo can walk back through mixed endings.
  const ending = truncated || cuts.length ? /\r\n?|\n/g : /\r/g;
  const count = value => value.match(ending)?.length ?? 0;
  if (!confirmed && count(before) <= count(sql)) return { before: sql, cuts, truncated };
  if (before.length > definitionLimit) return { before: sql, cuts: [], truncated: true };
  return {
    before: sql,
    cuts: [...cuts, { sql: before, confirmed }].slice(-cutLimit),
    truncated: truncated || cuts.length >= cutLimit,
  };
}

function draftEdit(baseline, input) {
  const { before, cuts = [], truncated = false } = baseline;
  // Older checkpoints can disagree with the LF choice even when their
  // displayed text matches. Only undoing that choice unlocks earlier cuts.
  for (let i = cuts.length - 1; i >= 0; i--) {
    const cut = cuts[i];
    if (input === editorValue(cut.sql)) {
      return { sql: cut.sql, next: { before: cut.sql, cuts: cuts.slice(0, i), truncated } };
    }
    if (cut.confirmed) break;
  }
  const { sql, review } = nativeEdit(before, input, truncated || cuts.length > 0);
  return review ? { sql } : { sql, next: advanceLineBase(baseline, sql) };
}

// Moving two columns can leave the shortest edit aligned by position.
// Identical native spans have the same bytes in every possible pairing.
// Skip comments so their quotes cannot start a span in the next definition.
function preserveQuotedSpans(base, sql) {
  const spans = /--[^\n]*|\/\*[\s\S]*?(?:\*\/|$)|'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]/g;
  function groups(text) {
    const tokens = new Map();
    for (const [token] of text.matchAll(spans)) {
      if (!/[\r\n]/.test(token) || token.startsWith("--") || token.startsWith("/*")) continue;
      const key = editorValue(token);
      const group = tokens.get(key) ?? { first: token, count: 0, mixed: false };
      group.count++;
      if (group.first !== token) group.mixed = true;
      tokens.set(key, group);
    }
    return tokens;
  }
  const original = groups(base), edited = groups(sql);
  let review = false;
  const restored = sql.replace(spans, token => {
    const key = editorValue(token);
    const source = original.get(key);
    if (!source) return token;
    if (source.mixed || edited.get(key).count > source.count) {
      review = true;
      return key;
    }
    return source.first;
  });
  return { sql: restored, review };
}

function alignBreaks(previous, input, breaks) {
  // Bound the insert/delete distance table to a diagonal band (at most
  // ~2.2M cells for SQLite's 8192-byte definitions). Never guess beyond it.
  const m = previous.length, n = input.length;
  const limit = Math.min(m + n, Math.floor(1_048_576 / Math.max(m, n)));
  if (Math.max(m, n) > definitionLimit || Math.abs(m - n) > limit) return { sql: input, review: true };
  const width = limit * 2 + 3;
  const cell = (i, j) => i * width + (j - i) + limit + 1;
  const cost = new Uint16Array((m + 1) * width).fill(65535);
  for (let i = 0; i <= m; i++) {
    for (let j = Math.max(0, i - limit); j <= Math.min(n, i + limit); j++) {
      const p = cell(i, j);
      if (!i || !j) cost[p] = i + j;
      else if (previous[i - 1] === input[j - 1]) cost[p] = cost[cell(i - 1, j - 1)];
      else cost[p] = 1 + Math.min(cost[cell(i - 1, j)], cost[cell(i, j - 1)]);
    }
  }
  if (cost[cell(m, n)] > limit) return { sql: input, review: true };

  // Trace every shortest path once per cell, not every possible edit script.
  const reachable = new Uint8Array(cost.length);
  reachable[cell(m, n)] = 1;
  const endings = new Map();
  let review = false, removedNative = false, addedBreak = false;
  function record(index, ending) {
    if (endings.has(index) && endings.get(index) !== ending) {
      review = true;
      ending = "\n";
    }
    endings.set(index, ending);
  }
  for (let i = m; i >= 0; i--) {
    const ending = previous[i - 1] === "\n" && breaks.pop();
    for (let j = Math.min(n, i + limit); j >= Math.max(0, i - limit); j--) {
      const p = cell(i, j);
      if (!reachable[p]) continue;
      if (i && cost[cell(i - 1, j)] + 1 === cost[p]) {
        reachable[cell(i - 1, j)] = 1;
        if (ending && ending !== "\n") removedNative = true;
      }
      if (j && cost[cell(i, j - 1)] + 1 === cost[p]) {
        reachable[cell(i, j - 1)] = 1;
        if (input[j - 1] === "\n") {
          addedBreak = true;
          record(j - 1, "\n");
        }
      }
      if (i && j && previous[i - 1] === input[j - 1] && cost[cell(i - 1, j - 1)] === cost[p]) {
        reachable[cell(i - 1, j - 1)] = 1;
        if (ending) record(j - 1, ending);
      }
    }
  }
  // A moved span may appear as a deletion and an unrelated insertion.
  if (removedNative && addedBreak) review = true;
  const sql = input.replace(/\n/g, (_, index) => endings.get(index));
  // A lone CR next to an inserted LF would collapse two visible breaks.
  return editorValue(sql) === input ? { sql, review } : { sql: input, review: true };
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
  const lineReviews = new Set();
  const lineBases = new Map();
  if (previous && !saved) {
    for (const [oldIndex, sql] of previous.drafts) {
      const original = previous.document.objects[oldIndex];
      const index = positions.get(identity(original));
      if (index === undefined) return null;
      const latest = document.objects[index].sql;
      const reviewing = previous.lineReviews.has(oldIndex);
      if (!reviewing && sql === latest) continue;
      drafts.set(index, sql);
      if (reviewing) lineReviews.add(index);
      lineBases.set(index, previous.lineBases.get(oldIndex));
      if (latest !== original.sql || previous.conflicts.has(oldIndex)) conflicts.add(index);
    }
  }
  const ordinal = result.unavailableOrdinal;
  const unavailableOrdinal = result.unavailableReason && Number.isInteger(ordinal) && document.objects[ordinal]
    ? ordinal : null;
  const prior = current(previous);
  const selected = prior && positions.get(identity(prior));
  return {
    document, eligibility, drafts, conflicts, saved: result.saved, unavailableReason: result.unavailableReason,
    lineReviews, lineBases, unavailableOrdinal,
    selected: conflicts.values().next().value ?? lineReviews.values().next().value ?? selected ?? unavailableOrdinal ?? 0,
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
    const { selected, drafts, conflicts, lineReviews, lineBases } = design;
    const saved = current(design).sql;
    const wasDraft = drafts.has(selected);
    const reviewing = lineReviews.has(selected);
    // The saved text and a confirmed LF draft can look identical in the
    // textarea. Decide whether anything changed only after recovering SQL.
    const baseline = lineBases.get(selected) ?? { before: saved };
    const { sql, next } = draftEdit(baseline, input);
    if (next && sql === saved) {
      drafts.delete(selected);
      conflicts.delete(selected);
      lineBases.delete(selected);
      lineReviews.delete(selected);
    } else {
      drafts.set(selected, sql);
      lineBases.set(selected, next ?? baseline);
      if (next) lineReviews.delete(selected);
      else lineReviews.add(selected);
    }
    if (wasDraft !== drafts.has(selected) || reviewing !== lineReviews.has(selected)
        || design.invalid != null || state().notice) {
      update({ design: { ...design, invalid: null }, notice: "" });
    }
  }

  function resolve(keepDraft) {
    const { design } = state();
    if (!active() || !design) return;
    const { selected, drafts, conflicts, lineReviews, lineBases } = design;
    const confirmLines = !conflicts.has(selected) && lineReviews.has(selected);
    if (!keepDraft || (confirmLines && drafts.get(selected) === current(design).sql)) {
      drafts.delete(selected);
      lineBases.delete(selected);
      lineReviews.delete(selected);
    } else if (confirmLines) {
      lineBases.set(selected, advanceLineBase(lineBases.get(selected), drafts.get(selected), true));
      lineReviews.delete(selected);
    }
    conflicts.delete(selected);
    update({ design: { ...design, invalid: null }, notice: "" });
  }

  function save() {
    const { view, conflict, design } = state();
    if (!active() || conflict || !canSave(design)) return;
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
        view: { ...view, workspace: { ...view.workspace, revision: result.revision, updatedAt: result.updatedAt } },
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
  if (busy === "designReview") return "Checking the working copy against this saved design…";
  if (busy === "designLoad") return "Loading design…";
  if (busy === "designSave") return "Validating and saving all changed definitions…";
  if (busy === "designExport") return "Preparing download…";
  if (layoutConflict) return "The saved layout changed too. Reload to review replacing your unsaved positions.";
  if (conflict) return "The workspace changed or a save is unconfirmed. Reload to compare with your drafts.";
  if (!design) return notice;
  const locked = !design.canEdit || !design.canExportSql;
  const { unavailableOrdinal: ordinal } = design, affected = ordinal != null && design.document.objects[ordinal];
  return [
    notice || reviewNotice(state),
    locked && affected && `Object ${ordinal + 1}, ${affected.kind} ${quoted(affected.name)}.`,
    locked && (reasons.get(design.unavailableReason) || "SQLite cannot safely recreate the entire design."),
    locked && !design.canEdit && !design.canExportSql && "Editing and SQL export are unavailable.",
    locked && !changes(design) && "You can download the recorded design as JSON.",
    !design.document.objects.length && "This design contains no objects.",
    design.conflicts.size && "Compare each conflicting draft with the latest definition and choose which to keep.",
    design.canEdit && !design.conflicts.size && design.lineReviews.size && (design.lineReviews.has(design.selected)
      ? "Some line endings are uncertain. Using line feeds (LF) for those breaks may change SQL values. Undo the edit or confirm LF."
      : "Choose Next draft to review uncertain line endings."),
    changes(design) && (design.canEdit ? "Save or discard all drafts to download this version."
      : "Discard drafts to download the recorded version."),
    state.dirty && "Save card positions separately on the diagram.",
  ].filter(Boolean).join(" ") || "Change existing CREATE statements, then save them together. Downloads use the version shown here.";
}

export function bindSnapshotDesign(session, confirm) {
  const get = id => document.getElementById(`snapshot-design-${id}`);
  const panel = document.getElementById("snapshot-design");
  const editor = get("editor"), status = get("status"), actions = session.design;
  const browser = createTableBrowser({
    root: get("browser"), panel, prefix: "snapshot-design-", toggle: get("explore"), summary: get("summary"),
    onLocate(id) {
      actions.select(Number(id));
      if (!panel.hidden) editor.focus();
    },
  });
  let catalog = null, selection = null, buttons = [];

  function markDraft(design, index) {
    const button = buttons[index];
    const object = design.document.objects[index];
    const label = design.conflicts.has(index) || design.lineReviews.has(index) ? "Review"
      : design.drafts.has(index) ? "Draft"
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
      if (object && object.kind !== "table" && editable(design, index) && session.state.view.workspace.mode === "read_write")
        get("help").prepend(element("strong", { text: "Export only. " }));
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
    const review = design?.canEdit && !session.state.conflict && !design.conflicts.size && design.lineReviews.has(index);
    get("keep").hidden = !conflict && !review;
    get("keep").textContent = conflict ? "Keep my draft" : "Confirm LF";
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
    get("reload").setAttribute("aria-disabled", String(busy));
    get("explore").disabled = busy || !catalog?.objects.length;
    if (busy && document.activeElement === get("save")) status.focus();
    get("save").disabled = busy || conflict || !canSave(design);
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
    status.dataset.warning = String(Boolean(conflict || design && (!design.canEdit || needsReview(design) || design.invalid != null)));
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
    if (session.state.busy) return;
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
    const { drafts, selected, conflicts, lineReviews } = session.state.design;
    const indices = [...(conflicts.size ? conflicts : lineReviews.size ? lineReviews : drafts).keys()];
    actions.select(indices[(indices.indexOf(selected) + 1) % indices.length]);
    editor.focus();
  });
  get("save").addEventListener("click", actions.save);
  for (const format of ["json", "sql"]) get(format).addEventListener("click", () => actions.exportFile(format));
  return { render };
}
