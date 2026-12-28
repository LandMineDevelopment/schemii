import { element } from "#common/dom.js";
import { cellNode, validInteger } from "./snapshot-results.js";

const maxSize = 65_536;
const utf8 = new TextEncoder();

// Match the working-copy adapter's charge for the complete record, including
// unchanged fields, the key, and the original byte length of each BLOB.
export function workingRowError({ columns, row }, changes) {
  let bytes = 0;
  for (const [index, column] of columns.entries()) {
    const cell = changes.get(column) ?? row[index];
    if (cell.storageClass === "text") bytes += utf8.encode(cell.value).length;
    else if (cell.storageClass === "blob") bytes += cell.byteLength;
    else bytes += 8;
  }
  return bytes > maxSize
    ? `The complete row exceeds 65,536 bytes by ${bytes - maxSize}. Shorten the text before saving.` : "";
}

export function readOnlyField(column, cell, editing = false) {
  const label = element("div", {}, [element("strong", { text: column })]);
  if (editing) label.append(element("small", { text: "Read only" }));
  return element("div", { className: "working-field" }, [label, cellNode(cell, "div")]);
}

// The API counts Unicode code points. HTML maxlength counts UTF-16 units
// and would silently truncate a pasted draft before it can be corrected.
function workingTextError(column, value) {
  if (value.length <= maxSize) return "";
  let count = 0;
  for (const character of value) {
    if (++count > maxSize) return `Shorten “${column}” to 65,536 characters or fewer.`;
  }
  return "";
}

export function editableField(column, original, { kind, nullable }, update) {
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
  const warning = element("p", { attrs: { role: "alert" }, hidden: true });
  field.append(warning);
  function sync() {
    input.disabled = nil.checked;
    const dirty = nil.checked ? original.storageClass !== "null" : original.value === null || input.value !== initial;
    const error = nil.checked ? "" : text ? workingTextError(column, input.value)
      : validInteger(input.value) ? "" : "Enter a whole number from −9223372036854775808 to 9223372036854775807.";
    input.setCustomValidity(error);
    warning.hidden = !error;
    warning.textContent = error;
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
