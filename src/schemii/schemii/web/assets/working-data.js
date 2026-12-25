import { element, replace } from "#common/dom.js";
import { createIconElement } from "#common/ui.js";
import { discoverConnections, workingApi } from "./api.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { sourceLabels } from "./workspace-state.js";
import { cellNode, renderSnapshotPage } from "./snapshot-results.js";

const pageSize = 50;
const access = copy => !copy.canBrowse ? "Save outcomes only" : copy.allowRowUpdates ? "Edit existing rows" : "Read only";
const denied = error => [401, 403, 404, 410].includes(error.status);
const outcomes = {
  committed: "Row saved.",
  busy: "The copy is busy. Wait a moment before saving again.",
  validation: "Change rejected. Check field types, required values and table constraints.",
  stale: "The record or schema changed. Reload the row before editing again.",
  rolled_back: "Save rolled back. No changes were applied.",
  uncertain: "Save uncertain. Check the outcome before making another change.",
};

function action(text, onClick) {
  const button = element("button", { type: "button", className: "ui-button compact", text });
  button.addEventListener("click", onClick);
  return button;
}

// Keep independent receipts for simultaneous tabs. No draft, digest or field
// content goes into browser storage. Only an authorized read can supply current values.
const prefix = copy => `schemii.working.${copy.actorId}.${copy.id}.`;
function receipts(copy) {
  const pending = [];
  for (const name of Object.keys(localStorage)) {
    if (!name.startsWith(prefix(copy))) continue;
    try {
      const { operationId, revision, table, key } = JSON.parse(localStorage.getItem(name));
      if (typeof operationId === "string" && name === prefix(copy) + operationId && revision === copy.revision && typeof table === "string"
          && key?.storageClass === "integer" && validInteger(key.value)) pending.push({ operationId, table, key });
    } catch { /* Ignore damaged entries; never send their contents to the server. */ }
  }
  return pending;
}

function validInteger(text) {
  if (typeof text !== "string" || !/^(0|-?[1-9]\d{0,18})$/.test(text)) return false;
  const value = BigInt(text);
  return value >= -(2n ** 63n) && value < 2n ** 63n;
}

function readOnlyField(column, cell, editing = false) {
  const label = element("div", {}, [element("strong", { text: column })]);
  if (editing) label.append(element("small", { text: "Read only" }));
  return element("div", { className: "working-field" }, [label, cellNode(cell, "div")]);
}

function editableField(column, original, { kind, nullable }, update) {
  const text = kind === "text";
  const input = element(text ? "textarea" : "input", { attrs: {
    "aria-label": column, autocomplete: "off", autocapitalize: "off", spellcheck: false,
    placeholder: text ? "Empty text" : "Whole number", rows: text ? 2 : null,
  } });
  input.value = original.value ?? "";
  const initial = input.value; // Textareas normalize line endings. Leave untouched columns out of the patch.
  const nil = element("input", { type: "checkbox", attrs: { "aria-label": `Set ${column} to NULL` } });
  nil.checked = input.disabled = original.storageClass === "null";
  const changed = element("span", { text: "Changed", hidden: true });
  const label = element("div", { className: "working-label" }, [
    element("strong", { text: column }), element("small", { text: kind }), changed,
  ]);
  if (nullable) label.append(element("label", {}, [nil, "NULL"]));
  const field = element("div", { className: "working-field" }, [label, input]);
  const notice = text && original.value?.includes("\r") &&
    element("p", { text: "Editing this text converts line endings to LF.", hidden: true });
  if (notice) field.append(notice);
  function sync() {
    input.disabled = nil.checked;
    const dirty = nil.checked ? original.storageClass !== "null" : original.value === null || input.value !== initial;
    const invalid = !nil.checked && !text && !validInteger(input.value);
    input.setCustomValidity(invalid ? "Enter a whole number from −9223372036854775808 to 9223372036854775807." : "");
    const value = nil.checked ? { storageClass: "null", value: null } : { storageClass: kind, value: input.value };
    field.classList.toggle("changed", dirty);
    changed.hidden = !dirty;
    if (notice) notice.hidden = !dirty || nil.checked;
    update(column, dirty ? value : null);
  }
  input.addEventListener("input", sync);
  nil.addEventListener("change", sync);
  return field;
}

export function bindWorkingData({ openDialog, askConfirmation }) {
  const get = id => document.getElementById(`working-${id}`);
  const manager = document.getElementById("workspaces-dialog");
  const entry = document.getElementById("open-working");
  const dialog = get("dialog");
  const list = get("list");
  const grid = get("grid");
  const selector = get("table");
  const status = get("status");
  const fields = get("fields");
  const save = get("save");
  const changes = new Map();
  const requests = createLatestRequestController();
  const verification = createLatestRequestController();
  let copy = null;
  let offset = 0;
  let locator = null;
  let original = null;
  let saving = false;
  let confirming = false;
  let ended = false;

  function message(text, retry, label = "Retry") {
    delete status.dataset.outcome;
    replace(status, text, retry && action(label, retry));
  }

  function screen(selected = null, row = null) {
    requests.cancel();
    verification.cancel();
    get("check").hidden = true;
    get("content").hidden = false;
    changes.clear();
    original = null;
    copy = selected;
    locator = row;
    saving = false;
    if (!copy) replace(selector);
    replace(status);
    replace(list);
    replace(grid);
    replace(fields);
    replace(get("current"));
    get("heading").textContent = row ? `${row.table} · Key ${row.key.value}` : "";
    get("title").textContent = copy?.name ?? "Working copies";
    get("access").textContent = copy ? `SQLite · ${access(copy)}` : "SQLite";
    get("back").hidden = !copy;
    get("back").title = get("back").ariaLabel = row && selector.length ? "Back to rows" : "Back to working copies";
    get("reload").title = get("reload").ariaLabel = row ? "Reload row" : copy ? "Refresh rows" : "Refresh working copies";
    get("close").disabled = get("back").disabled = get("reload").disabled = false;
    get("record").hidden = get("actions").hidden = !row;
    get("toolbar").hidden = !copy || !!row || !selector.length;
    get("empty").hidden = get("paging").hidden = grid.hidden = list.hidden = save.hidden = true;
    get("cancel").disabled = false;
    get("cancel").textContent = "Back";
    get("count").textContent = get("range").textContent = "";
    dialog.classList.toggle("browsing", !!copy && !row);
    get("record").scrollTop = 0;
  }

  function revoke() {
    clear();
    message("Access changed. Reload your available working copies.", refresh, "Reload");
    get("title").focus();
  }

  async function run(request, accept, fail) {
    const current = requests.begin();
    try {
      const result = await request(current.signal);
      if (current.isCurrent()) accept(result);
    } catch (error) {
      if (!current.isCurrent()) return;
      if (denied(error)) revoke();
      else fail(error);
    } finally {
      current.finish();
    }
  }

  const refresh = () => loadCopies();
  function loadCopies(sources) {
    if (ended) return;
    screen();
    message("Loading working copies…");
    entry.hidden = !dialog.open;
    return run(signal => sources ?? discoverConnections({ signal }), discovery => {
      if (!discovery) throw new Error("Working copies unavailable");
      list.hidden = false;
      message("");
      const label = sourceLabels(discovery.working);
      for (const item of discovery.working) {
        let pending = [];
        try { if (item.canCheckOutcome) pending = receipts(item); }
        catch { message("Browser storage is unavailable. You can browse but cannot save."); }
        if (!item.canBrowse && !pending.length) continue;
        const title = label(item);
        const icon = createIconElement("database");
        icon.classList.add("ui-leading-icon");
        const card = element("article", { className: "workspace-row" }, [
          icon, element("div", { className: "workspace-summary" }, [
            element("strong", { text: title }), element("span", { text: access(item) }),
          ]),
        ]);
        if (item.canBrowse) {
          const open = action("Browse", () => openCopy(item));
          open.ariaLabel = `Browse ${title}`;
          card.append(open);
        }
        for (const receipt of pending) {
          const check = action("Check outcome", () => {
            screen(item, { table: receipt.table, key: receipt.key });
            resolveSave(receipt.operationId);
          });
          card.append(element("div", { className: "working-pending" }, [
            element("code", { text: `Save · ${receipt.operationId}` }), check,
          ]));
        }
        list.append(card);
      }
      entry.hidden = !list.childElementCount && !dialog.open;
      if (!list.childElementCount) message("No working copies are shared with you.");
      if (dialog.open) get("title").focus();
    }, () => {
      entry.hidden = false;
      message("Working copies unavailable.", refresh);
    });
  }

  function openCopy(item) {
    screen(item);
    replace(selector);
    get("toolbar").hidden = true;
    message("Loading tables…");
    run(signal => workingApi.catalog(copy, signal), ({ tables, allowRowUpdates }) => {
      copy.allowRowUpdates &&= allowRowUpdates;
      if (!tables.length) return message("This working copy has no tables to browse.");
      replace(selector, ...tables.map(name => new Option(name, name)));
      browse(0);
      selector.focus();
    }, () => message("Could not load tables.", () => openCopy(item)));
  }

  function browse(start, focusKey) {
    screen(copy);
    offset = start;
    const table = selector.value;
    message("Loading rows…");
    run(signal => workingApi.browse(copy, { table, offset, limit: pageSize }, signal), page => {
      copy.allowRowUpdates &&= page.allowRowUpdates;
      get("access").textContent = `SQLite · ${access(copy)}`;
      const editable = copy.allowRowUpdates && Number.isInteger(page.keyIndex) && !page.readOnlyReason;
      let target;
      function rowAction(row, index) {
        if (page.rowReasons[index]) return element("small", { text: page.rowReasons[index] });
        const key = { storageClass: "integer", value: row[page.keyIndex].value };
        const button = action("Edit", () => edit({ table, key }));
        button.ariaLabel = `Edit row ${offset + index + 1}`;
        if (key.value === focusKey) target = button;
        return button;
      }
      grid.hidden = !page.rows.length;
      if (page.rows.length) renderSnapshotPage(grid, page, { compact: true, rowAction: editable ? rowAction : null });
      const empty = !page.rows.length && !offset;
      get("empty").hidden = !empty;
      get("paging").hidden = empty;
      get("range").textContent = page.rows.length ? `Rows ${offset + 1}–${offset + page.rows.length}` : "0 rows";
      get("previous").hidden = get("next").hidden = !page.stableKey;
      get("previous").disabled = !offset;
      get("next").disabled = !page.hasMore;
      message([
        !page.stableKey && "Preview only. Without a stable key, pages could repeat or skip rows.",
        !page.rows.length && offset > 0 && "No rows left on this page.",
        page.readOnlyReason,
        page.rows.some(row => row.some(cell => cell.truncated)) && "Some values are previews.",
      ].filter(Boolean).join(" "));
      if (document.activeElement !== selector) (target ?? (grid.hidden ? selector : grid)).focus();
    }, error => message(error.status === 409 ? "The table changed. Reopen the copy to refresh the table list."
      : "Rows unavailable. Try again or choose another table.", () => browse(start)));
  }

  function update(column, value) {
    if (value) changes.set(column, value);
    else changes.delete(column);
    get("count").textContent = changes.size ? `${changes.size} changed` : "";
    save.disabled = !changes.size;
  }

  function edit(row) {
    screen(copy, row);
    message("Loading complete row…");
    run(signal => workingApi.row(copy, row, signal), data => {
      const editable = !data.readOnlyReason && data.fields.some(Boolean);
      fields.disabled = false;
      original = data;
      message(editable ? "" : data.readOnlyReason || "This row has no editable fields.");
      replace(fields, ...data.columns.map((column, i) => editable && data.fields[i]
        ? editableField(column, data.row[i], data.fields[i], update)
        : readOnlyField(column, data.row[i], editable)));
      save.hidden = !editable;
      save.disabled = true;
      get("cancel").textContent = editable ? "Cancel" : "Back";
      get("heading").focus();
    }, error => message(error.code === "working_limit" ? "Read only. This row exceeds the 65,536-byte editing limit."
      : error.status === 409 ? "This row has changed or is no longer available." : "Could not load the complete row.", () => edit(row)));
  }

  function submit() {
    if (saving || get("content").hidden || !original || !changes.size || fields.disabled || save.disabled || save.hidden) return;
    const invalid = fields.querySelector(":invalid");
    if (invalid) return invalid.reportValidity();
    let operationId;
    try {
      operationId = crypto.randomUUID();
      localStorage.setItem(prefix(copy) + operationId, JSON.stringify({ operationId, revision: copy.revision, ...locator }));
    } catch {
      message("Could not remember this save. Enable browser storage and try again. Nothing was sent.");
      return;
    }
    resolveSave(operationId, {
      ...locator, operationId, rowDigest: original.rowDigest, schemaFingerprint: original.schemaFingerprint,
      changes: Array.from(changes, ([column, value]) => ({ column, value })),
    });
  }

  // Only an explicit Save carries a patch. Checking an interrupted operation
  // always reads status, even if the current values happen to match the draft.
  function resolveSave(operationId, patch) {
    saving = true;
    fields.disabled = save.disabled = get("reload").disabled = true;
    get("back").disabled = get("cancel").disabled = get("close").disabled = true;
    message(patch ? "Saving…" : "Checking save…");
    replace(get("current"));
    run(signal => patch ? workingApi.save(copy, patch, signal) : workingApi.status(copy, operationId, signal),
      result => {
        if (result?.operationId !== operationId) return showOutcome(operationId, "uncertain");
        if (result.outcome === "revoked") return revoke();
        showOutcome(operationId, Object.hasOwn(outcomes, result.outcome) ? result.outcome : "uncertain");
      },
      error => showOutcome(operationId, patch && error.status === 422 ? "validation" : "uncertain"));
  }

  function forget(operationId) {
    try { localStorage.removeItem(prefix(copy) + operationId); }
    catch { status.append(" Could not remove the saved operation ID."); }
  }

  function showOutcome(operationId, outcome) {
    saving = false;
    get("cancel").disabled = get("back").disabled = get("close").disabled = false;
    const uncertain = outcome === "uncertain";
    const committed = outcome === "committed";
    fields.disabled = save.disabled = uncertain || committed || outcome === "stale";
    get("reload").disabled = uncertain || !copy.allowRowUpdates;
    message(outcomes[outcome], uncertain && (() => resolveSave(operationId)), "Check outcome");
    if (outcome === "stale" && copy.allowRowUpdates) status.append(action("Reload row", () => leave(() => edit(locator))));
    const receipt = element("code", { text: operationId });
    if (committed) status.append(element("details", {}, [element("summary", { text: "Operation ID" }), receipt]));
    else status.append("Operation ID", receipt);
    status.dataset.outcome = outcome;
    if (committed) {
      changes.clear();
      original = null;
      replace(fields);
      save.hidden = true;
      get("count").textContent = "";
    } else if (!uncertain) forget(operationId);
    if (original && !fields.disabled) return save.focus();
    if (!original) get("cancel").textContent = selector.length ? "Back to rows" : "Back to copies";
    get("record").scrollTop = 0;
    get("heading").focus();
    if (copy.allowRowUpdates) refreshValues(committed ? operationId : null);
  }

  function refreshValues(committedId) {
    const current = get("current");
    replace(current, "Refreshing current values…");
    run(signal => workingApi.row(copy, locator, signal), data => {
      const group = element(original ? "details" : "section", {}, [
        element(original ? "summary" : "h4", { text: "Current values" }),
        ...data.columns.map((column, i) => readOnlyField(column, data.row[i])),
      ]);
      replace(current, group);
      if (committedId) forget(committedId);
    }, () => replace(current, "Could not refresh current values. ", action("Retry", () => refreshValues(committedId))));
  }

  function leave(callback) {
    if (saving || confirming) return;
    if (!changes.size) return callback();
    confirming = true;
    askConfirmation({
      title: "Discard row changes?", message: "Your draft will be cleared. Any pending save can still be checked from Working copies.",
      label: "Discard changes", cancelLabel: "Keep editing",
      onCancel() { confirming = false; },
      callback() { confirming = false; callback(); },
    });
  }

  function back() {
    leave(() => locator && selector.length ? browse(offset, locator.key.value) : refresh());
  }

  function close() {
    leave(() => {
      if (copy) screen();
      dialog.close();
    });
  }

  function checkAccess() {
    verification.cancel();
    const check = get("check");
    check.hidden = !dialog.open || !copy;
    get("content").hidden = !check.hidden;
    if (check.hidden) {
      if (dialog.open && !document.hidden) refresh();
      return;
    }
    replace(check, "Checking access…");
    if (document.hidden) return;
    const request = verification.begin();
    discoverConnections({ signal: request.signal }).then(({ working }) => {
      if (!request.isCurrent()) return;
      const active = working.find(item => item.id === copy?.id && item.revision === copy.revision && item.database === copy.database);
      if (!active || active.actorId !== copy.actorId || active.allowRowUpdates !== copy.allowRowUpdates
          || active.canBrowse !== copy.canBrowse || active.canCheckOutcome !== copy.canCheckOutcome) revoke();
    }).catch(error => {
      if (!request.isCurrent()) return;
      if (denied(error)) revoke();
      else {
        verification.cancel();
        replace(check, "Access could not be verified. ", action("Retry", checkAccess));
      }
    }).finally(() => {
      if (request.isCurrent()) {
        check.hidden = true;
        get("content").hidden = false;
      }
      request.finish();
    });
  }

  function clear() {
    if (confirming) document.getElementById("confirm-dialog").close();
    screen();
  }

  function endSession() {
    ended = true;
    clear();
    entry.hidden = true;
    dialog.close();
  }

  entry.addEventListener("click", () => {
    if (ended) return;
    openDialog(dialog);
    get("title").focus();
  });
  selector.addEventListener("change", () => browse(0));
  get("previous").addEventListener("click", () => browse(offset - pageSize));
  get("next").addEventListener("click", () => browse(offset + pageSize));
  get("reload").addEventListener("click", () => leave(() => {
    if (!get("check").hidden) checkAccess();
    else if (locator) edit(locator);
    else if (selector.length) browse(offset);
    else if (copy) openCopy(copy);
    else refresh();
  }));
  save.addEventListener("click", submit);
  get("cancel").addEventListener("click", back);
  get("back").addEventListener("click", back);
  get("close").addEventListener("click", close);
  dialog.addEventListener("keydown", event => {
    if (locator && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      submit();
    }
  });
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    if (locator) back();
    else close();
  });
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    if (!manager.open || document.hidden) clear();
    else if (list.hidden) refresh();
  });
  manager.addEventListener("close", () => { if (!manager.open && !dialog.open) clear(); });
  document.addEventListener("visibilitychange", checkAccess);
  window.addEventListener("schemii:sessionchange", endSession);
  window.addEventListener("schemii:logout", endSession);
  window.addEventListener("pagehide", () => { clear(); dialog.close(); });
  return {
    refresh(sources) { if (!dialog.open) return loadCopies(sources); },
    close,
    get isOpen() { return dialog.open; },
    get hasDraft() { return changes.size > 0; },
  };
}
