import { element } from "#common/dom.js";
import { createIconButton, decorateIconControl } from "#common/ui.js";
import { sourceLocation } from "./inspection-map.js";

function temporaryIconState(button, { icon, label, className }, reset, duration = 1_500) {
  window.clearTimeout(button.__resetIconTimer);
  button.classList.remove("copied", "copy-failed");
  if (className) button.classList.add(className);
  decorateIconControl(button, { icon, label, tooltip: label, placement: "left" });
  button.__resetIconTimer = window.setTimeout(reset, duration);
}

function copyButton(value, label = "Copy code") {
  const button = createIconButton({
    icon: "copy",
    label,
    placement: "left",
    className: "compact copy-code",
  });
  const reset = () => {
    button.classList.remove("copied", "copy-failed");
    decorateIconControl(button, { icon: "copy", label, tooltip: label, placement: "left" });
  };
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(value);
      temporaryIconState(button, { icon: "check", label: "Copied", className: "copied" }, reset);
    } catch {
      temporaryIconState(button, { icon: "close", label: "Copy failed", className: "copy-failed" }, reset, 2_000);
    }
  });
  return button;
}

function appendTokenSegments(code, segments) {
  for (const [kind, value] of segments) {
    if (kind === "plain") code.append(document.createTextNode(value));
    else code.append(element("span", { className: `token token-${kind}`, text: value }));
  }
}

function sourceSegmentSlice(segments, start, end) {
  const result = [];
  let cursor = 0;
  for (const [kind, value] of segments) {
    const segmentEnd = cursor + value.length;
    const overlapStart = Math.max(start, cursor);
    const overlapEnd = Math.min(end, segmentEnd);
    if (overlapStart < overlapEnd) result.push([kind, value.slice(overlapStart - cursor, overlapEnd - cursor)]);
    cursor = segmentEnd;
    if (cursor >= end) break;
  }
  return result;
}

export function pythonSourceExcerpt(object, absoluteLine, radius = 2, absoluteEndLine = absoluteLine) {
  const source = object?.source?.text || "";
  const sourceStartLine = object?.location?.sourceStartLine;
  const lines = source.match(/[^\n]*\n|[^\n]+$/g) || [];
  if (!source || !Number.isInteger(sourceStartLine) || !Number.isInteger(absoluteLine) || !lines.length) return null;
  const relativeLine = absoluteLine - sourceStartLine;
  const relativeEndLine = Number.isInteger(absoluteEndLine)
    ? absoluteEndLine - sourceStartLine
    : relativeLine;
  if (relativeLine < 0 || relativeLine >= lines.length || relativeEndLine < relativeLine) return null;
  const first = Math.max(0, relativeLine - radius);
  const last = Math.min(lines.length, relativeEndLine + radius + 1);
  const start = lines.slice(0, first).reduce((length, line) => length + line.length, 0);
  const excerpt = lines.slice(first, last);
  const indents = excerpt.filter(line => line.trim()).map(line => line.match(/^[ \t]*/)[0]);
  let common = indents[0] || "";
  for (const indent of indents) {
    while (!indent.startsWith(common)) common = common.slice(0, -1);
  }
  // Dedent only the presentation. Copy code keeps the original indentation and line breaks.
  let cursor = start;
  return {
    text: excerpt.join(""),
    lines: excerpt.map((line, index) => {
      const from = cursor + (line.startsWith(common) ? common.length : 0);
      cursor += line.length;
      return {
        number: sourceStartLine + first + index,
        tokens: sourceSegmentSlice(object.source.tokens, from, cursor - (line.endsWith("\n") ? 1 : 0)),
      };
    }),
    startLine: sourceStartLine + first,
    endLine: sourceStartLine + last - 1,
  };
}

function appendJsonTokens(code, sourceText) {
  const pattern = /"(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\b(?:true|false|null)\b/g;
  let cursor = 0;
  for (const match of sourceText.matchAll(pattern)) {
    code.append(document.createTextNode(sourceText.slice(cursor, match.index)));
    const value = match[0];
    const remainder = sourceText.slice(match.index + value.length);
    const kind = value.startsWith('"')
      ? /^\s*:/.test(remainder) ? "json-key" : "string"
      : value === "true" || value === "false" ? "boolean"
        : value === "null" ? "null" : "number";
    code.append(element("span", { className: `token token-${kind}`, text: value }));
    cursor = match.index + value.length;
  }
  code.append(document.createTextNode(sourceText.slice(cursor)));
}

function appendSqlTokens(code, sourceText) {
  const pattern = /\/\*[\s\S]*?\*\/|--[^\n]*|'(?:''|[^'])*'|%s|\b\d+(?:\.\d+)?\b|\b(?:SELECT|FROM|JOIN|LEFT|RIGHT|INNER|OUTER|CROSS|LATERAL|WHERE|AND|OR|AS|ON|IN|IS|NOT|NULL|CASE|WHEN|THEN|ELSE|END|ORDER|BY|LIMIT|EXISTS|BEGIN|TRANSACTION|ISOLATION|LEVEL|REPEATABLE|READ|ONLY|SET|LOCAL|DISTINCT|ARRAY|TRUE|FALSE)\b/gi;
  let cursor = 0;
  for (const match of sourceText.matchAll(pattern)) {
    code.append(document.createTextNode(sourceText.slice(cursor, match.index)));
    const value = match[0];
    const kind = value.startsWith("/*") || value.startsWith("--")
      ? "comment"
      : value.startsWith("'") ? "string"
        : value === "%s" ? "parameter"
          : /^\d/.test(value) ? "number" : "keyword";
    code.append(element("span", { className: `token token-${kind}`, text: value }));
    cursor = match.index + value.length;
  }
  code.append(document.createTextNode(sourceText.slice(cursor)));
}

export function codeBlock({ text: sourceText, tokens, lines, label, language = "python" }) {
  const wrapper = element("div", { className: `code-block code-${language}` });
  const toolbar = element("div", { className: "code-toolbar" });
  const toolbarActions = element("div", { className: "code-toolbar-actions ui-action-group" });
  toolbarActions.append(copyButton(sourceText));
  toolbar.append(element("span", { text: label }), toolbarActions);
  const pre = element("pre");
  const code = element("code", { attrs: { "data-language": language } });
  if (lines) {
    for (const { number, tokens } of lines) {
      const line = element("span", { className: "source-line", dataset: { line: number } });
      appendTokenSegments(line, tokens);
      code.append(line);
    }
  } else if (language === "python") appendTokenSegments(code, tokens?.length ? tokens : [["plain", sourceText]]);
  else if (language === "sql") appendSqlTokens(code, sourceText);
  else appendJsonTokens(code, sourceText);
  pre.append(code);
  wrapper.append(toolbar, pre);
  return wrapper;
}

export function sourceDefinitionContent(object) {
  const content = element("div", { className: "source-definition" });
  if (object.docstring) {
    content.append(element("p", {
      className: "source-docstring",
      text: `${object.docstring}${object.docstringTruncated ? "\n\nIntent excerpt truncated by the inspection limit." : ""}`,
    }));
  }
  if (!object.source.available) {
    content.append(element("p", { className: "none-reported", text: "Installed source is unavailable for this definition." }));
    return content;
  }
  content.append(codeBlock({
    text: object.source.text,
    tokens: object.source.tokens,
    label: sourceLocation(object),
  }));
  if (object.source.truncated) content.append(element("p", { className: "source-truncated", text: "Source excerpt truncated by the inspection limit." }));
  return content;
}
