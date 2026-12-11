/** Browser-side statement targeting for every Schemii SQL editor.
 *
 * This only decides which source text the user asked to submit. PostgreSQL
 * parsing and execution policy remain server-authoritative.
 */

// PostgreSQL accepts high-bit bytes in names. Scan UTF-16 code units so
// offsets still match textarea selections, including after a surrogate pair.
const nameStart = /[a-zA-Z_\u0080-\uffff]/;
const space = /[ \t\r\n\f\v]/;

function nameEnd(sql, start, allowDollar) {
  if (start >= sql.length || !nameStart.test(sql[start])) return start;
  let end = start + 1;
  while (end < sql.length) {
    const character = sql[end];
    if (!nameStart.test(character) && !/[0-9]/.test(character) && !(allowDollar && character === "$")) break;
    end += 1;
  }
  return end;
}

function lineCommentEnd(sql, start) {
  let end = start + 2;
  while (end < sql.length && sql[end] !== "\r" && sql[end] !== "\n") end += 1;
  return end;
}

// E'...' keeps its escape mode across newline-separated string fragments.
function escapeContinuation(sql, start) {
  let newline = false;
  let index = start;
  while (index < sql.length) {
    if (sql.startsWith("--", index)) index = lineCommentEnd(sql, index);
    else if (space.test(sql[index])) {
      if (sql[index] === "\r" || sql[index] === "\n") newline = true;
      index += 1;
    } else break;
  }
  return newline && sql[index] === "'" ? index : -1;
}

function trimmedRange(source, start, end) {
  let first = start;
  let last = end;
  while (first < last && space.test(source[first])) first += 1;
  while (last > first && space.test(source[last - 1])) last -= 1;
  return first < last ? { start: first, end: last, sql: source.slice(first, last) } : null;
}

export function sqlStatementRanges(source) {
  const sql = String(source ?? "");
  const ranges = [];
  let start = 0;
  let quote = null;
  let escapeString = false;
  let dollarQuote = null;
  let blockDepth = 0;

  const append = end => {
    const range = trimmedRange(sql, start, end);
    if (range) ranges.push(range);
  };

  for (let index = 0; index < sql.length; index += 1) {
    const character = sql[index];
    const next = sql[index + 1] || "";
    if (dollarQuote) {
      if (sql.startsWith(dollarQuote, index)) {
        index += dollarQuote.length - 1;
        dollarQuote = null;
      }
      continue;
    }
    if (quote) {
      if (character === quote) {
        if (next === quote) index += 1;
        else {
          const continuation = escapeString ? escapeContinuation(sql, index + 1) : -1;
          if (continuation !== -1) {
            index = continuation;
            continue;
          }
          quote = null;
          escapeString = false;
        }
      } else if (character === "\\" && quote === "'" && escapeString && next) {
        index += 1;
      }
      continue;
    }
    if (blockDepth) {
      if (character === "/" && next === "*") {
        blockDepth += 1;
        index += 1;
      } else if (character === "*" && next === "/") {
        blockDepth -= 1;
        index += 1;
      }
      continue;
    }
    if (character === "-" && next === "-") {
      index = lineCommentEnd(sql, index);
      continue;
    }
    if (character === "/" && next === "*") {
      blockDepth = 1;
      index += 1;
      continue;
    }
    if ((character === "e" || character === "E") && next === "'") {
      quote = "'";
      escapeString = true;
      index += 1;
      continue;
    }
    // Consume the whole identifier before checking for a dollar delimiter
    // or an E prefix. Tags follow the same name rules except for embedded $.
    if (nameStart.test(character)) {
      index = nameEnd(sql, index, true) - 1;
      continue;
    }
    if (character === "'" || character === '"') {
      quote = character;
      continue;
    }
    if (character === "$") {
      const end = nameEnd(sql, index + 1, false);
      if (sql[end] === "$") {
        dollarQuote = sql.slice(index, end + 1);
        index = end;
        continue;
      }
    }
    if (character === ";") {
      append(index);
      start = index + 1;
    }
  }
  append(sql.length);
  return ranges;
}

export function sqlForRun(source, selectionStart, selectionEnd, { all = false } = {}) {
  const sql = String(source ?? "");
  if (all) return sql.trim();
  const start = Number.isInteger(selectionStart) ? selectionStart : 0;
  const end = Number.isInteger(selectionEnd) ? selectionEnd : start;
  if (start !== end) return sql.slice(Math.min(start, end), Math.max(start, end)).trim();

  const ranges = sqlStatementRanges(sql);
  const containing = ranges.find(range => start >= range.start && start <= range.end);
  if (containing) return containing.sql;
  const preceding = ranges.filter(range => range.end <= start).at(-1);
  return (preceding ?? ranges.find(range => range.start >= start))?.sql ?? "";
}

export function transactionTerminalAction(source) {
  const statements = sqlStatementRanges(source);
  if (!statements.length) return { sql: "", action: null };
  const final = statements.at(-1);
  const normalized = final.sql.replace(/\s+/g, " ").trim();
  const action = /^(?:COMMIT|END)(?: (?:WORK|TRANSACTION))?$/i.test(normalized)
    ? "commit"
    : /^ROLLBACK(?: (?:WORK|TRANSACTION))?$/i.test(normalized)
      ? "rollback"
      : null;
  if (!action) return { sql: source.trim(), action: null };
  return {
    sql: source.slice(0, final.start).replace(/;\s*$/, "").trim(),
    action,
  };
}
