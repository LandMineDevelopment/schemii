import { createIconElement } from "#common/ui.js";
import { createStatementIndex, sqlForRun } from "./sql-statements.js";
import { element } from "#common/dom.js";

// A cosmetic layer only. Native text editing, selection, and the statement
// scanner remain authoritative, including for scripts too large to decorate.
const tokens = /--[^\n]*|\/\*[\s\S]*?\*\/|'(?:''|[^'])*'|"(?:""|[^"])*"|\b(?:select|as|from|where|join|left|right|inner|outer|on|group|order|by|limit|offset|returning|with|and|or|not|null|true|false|case|when|then|else|end|insert|into|values|update|set|delete|create|table|drop|alter|begin|commit|rollback|copy|distinct|having|union|all|asc|desc|\d+(?:\.\d+)?)\b/gi;

function highlight(node, source) {
  const fragment = document.createDocumentFragment();
  let offset = 0;
  for (const match of source.matchAll(tokens)) {
    const text = match[0];
    const kind = /^--|^\/\*/.test(text) ? "comment" : /^['"]/.test(text) ? "quoted" : /^\d/.test(text) ? "number" : "keyword";
    fragment.append(source.slice(offset, match.index), element("span", { className: kind, text }));
    offset = match.index + text.length;
  }
  fragment.append(source.slice(offset) + "\n");
  node.replaceChildren(fragment);
}

function createEditorGuide(root, draft, results, onPaneRequest, signal) {
  if (!root) return () => {};
  const gutter = root.querySelector(".sql-lines");
  const code = root.querySelector(".sql-highlight");
  const position = root.querySelector("#sql-position");
  let previous, previousCursor;
  const lines = [];
  function scroll() {
    gutter.scrollTop = code.scrollTop = draft.scrollTop;
    code.scrollLeft = draft.scrollLeft;
  }
  draft.addEventListener("scroll", scroll, { passive: true, signal });
  root.addEventListener("keydown", event => {
    if (event.key !== "F6" || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    if (event.target.closest(".sql-results-panel")) onPaneRequest("editor");
    else {
      onPaneRequest("results");
      results.focus({ preventScroll: true });
    }
  }, { signal });

  return () => {
    const source = draft.value;
    const cursor = draft.selectionDirection === "backward" ? draft.selectionStart : draft.selectionEnd;
    if (source === previous && cursor === previousCursor) return;
    previousCursor = cursor;
    if (source !== previous) {
      previous = source;
      const count = lines.length;
      lines.length = 1;
      lines[0] = 0;
      for (let end = source.indexOf("\n"); end >= 0; end = source.indexOf("\n", end + 1)) {
        lines.push(end + 1);
      }
      if (lines.length !== count) gutter.textContent = lines.map((_, i) => i + 1).join("\n");
      code.hidden = !source || source.length > 32768;
      if (!code.hidden) highlight(code, source);
      scroll();
    }
    let line = 0, high = lines.length;
    while (line + 1 < high) {
      const middle = (line + high) >>> 1;
      if (lines[middle] <= cursor) line = middle;
      else high = middle;
    }
    position.textContent = `Ln ${line + 1}, Col ${cursor - lines[line] + 1}`;
  };
}

export function consoleProgress(activity, execution) {
  const done = activity.completedStatementIndexes?.length ?? activity.completedStatements ?? execution?.completedStatements;
  const rows = activity.fetchedRows;
  return [
    Number.isInteger(done) ? `${done} statement${done === 1 ? "" : "s"} completed` : null,
    rows == null ? null : `${rows} row${rows === 1 ? "" : "s"} ${activity.phase === "exporting" ? "exported" : "fetched"}`,
  ];
}

/** Keep focus through Run → Stop → Run only when it was on the departing
 * control. During submission no execution ID exists to cancel yet. */
export function createRunControls(run, runAll, stop, hints) {
  let returnTo = run;
  function disable(button, disabled, pending) {
    button.disabled = disabled && !pending;
    if (disabled && pending) button.setAttribute("aria-disabled", "true");
    else button.removeAttribute("aria-disabled");
  }
  return ({ active, busy, cancelling, check, runDisabled, allDisabled, selection }) => {
    if (hints) hints.hidden = busy || active || check;
    const label = check ? "Check session" : selection ? "Run selection" : "Run current statement";
    const icon = check ? "refresh" : "run";
    if (run.dataset.uiIcon !== icon && (check || run.dataset.uiIcon === "refresh")) {
      run.dataset.uiIcon = icon;
      run.dataset.label = check ? "Check session" : "Run";
      run.replaceChildren(createIconElement(icon));
    }
    const focused = document.activeElement;
    const fromRun = focused === run || (runAll && focused === runAll);
    if (active && fromRun) returnTo = focused;
    if (check) returnTo = run;
    const next = !active && focused === stop ? returnTo : focused;
    const waiting = busy && !active;
    run.hidden = active;
    run.setAttribute("aria-label", label);
    run.dataset.uiTooltip = label;
    disable(run, runDisabled, waiting && next === run);
    if (runAll) {
      runAll.hidden = active || check;
      disable(runAll, allDisabled, waiting && next === runAll);
    }
    stop.hidden = !active;
    disable(stop, cancelling, focused === stop);
    if (active && fromRun) stop.focus();
    if (!active && focused === stop) {
      if (!next.disabled && !next.hidden) next.focus();
      returnTo = run;
    }
  };
}

export function createEditorInput({ modeRoot, draft, results, editorSummary, onPaneRequest, updateEditor, run, signal }) {
  const updateGuide = createEditorGuide(modeRoot, draft, results, onPaneRequest, signal);
  const index = createStatementIndex();
  const selectedSource = (all = false) => sqlForRun(draft.value, draft.selectionStart, draft.selectionEnd, { all, index });
  for (const eventName of ["select", "selectionchange"]) {
    draft.addEventListener(eventName, updateEditor, { signal });
  }
  draft.addEventListener("keydown", event => {
    if (event.isComposing || event.key !== "Enter" || (!event.ctrlKey && !event.metaKey)) return;
    event.preventDefault();
    void run(event.shiftKey);
  }, { signal });

  let editorSource, hadSelection;
  function describe(event) {
    updateGuide();
    const source = draft.value;
    const selection = draft.selectionStart !== draft.selectionEnd;
    // Native input, select and selectionchange may describe the same edit.
    // A collapsed caret changes the guide but never the Run affordance.
    if (event && source === editorSource && !selection && !hadSelection) return;
    editorSource = source;
    hadSelection = selection;
    const hasText = Boolean(source.trim());
    const count = selection ? 0 : index(source, draft.selectionStart).length;
    const runnable = selection ? Boolean(selectedSource()) : count > 0;
    if (editorSummary) {
      const summary = !hasText ? "Empty draft"
        : selection ? (runnable ? "Selection ready" : "Selection is empty")
        : !count ? "No statement found" : `${count} statement${count === 1 ? "" : "s"}`;
      if (editorSummary.textContent !== summary) editorSummary.textContent = summary;
    }
    return { selection, hasText, runnable };
  }

  return { selectedSource, describe };
}
