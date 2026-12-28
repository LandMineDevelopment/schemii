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
  return first < last ? { start: first, end: last } : null;
}

export function sqlStatementRanges(source) {
  const sql = String(source ?? "");
  return scan(sql, 0, []).map(({ start, end }) => ({ start, end, sql: sql.slice(start, end) }));
}

function scan(sql, start, ranges, onWord) {
  let depth = 0;
  let quote = null;
  let escapeString = false;
  let dollarQuote = null;
  let blockDepth = 0;

  const append = end => {
    const range = trimmedRange(sql, start, end);
    if (range) ranges.push(range);
  };

  for (let index = start; index < sql.length; index += 1) {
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
      const end = nameEnd(sql, index, true);
      if (onWord && depth === 0) onWord(sql.slice(index, end).toUpperCase(), ranges.length);
      index = end - 1;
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
    if (character === "(") depth++;
    if (character === ")") depth--;
    if (character === ";") {
      append(index);
      start = index + 1;
    }
  }
  append(sql.length);
  return ranges;
}

// A UI hint only. The provider validates the exact statement before transfer.
// Ignore nested SELECTs, literals, comments and quoted identifiers.
export function copyDirection(sql) {
  const words = [];
  let multiple = false;
  scan(sql, 0, [], (word, statement) => {
    if (statement) multiple = true;
    else words.push(word);
  });
  if (multiple || words[0] !== "COPY") return null;
  const marker = words.findIndex(word => word === "FROM" || word === "TO");
  if (words[marker] === "FROM" && words[marker + 1] === "STDIN") return "upload";
  if (words[marker] === "TO" && words[marker + 1] === "STDOUT") return "download";
  return null;
}

// A caret in whitespace belongs to the preceding statement, except before
// the first statement. Offsets and selections use native textarea code units.
function precedingIndex(ranges, cursor) {
  let low = 0, high = ranges.length;
  while (low < high) {
    const middle = (low + high) >>> 1;
    if (ranges[middle].start <= cursor) low = middle + 1;
    else high = middle;
  }
  return low - 1;
}

// Cache offsets only so slices cannot retain earlier versions of a large
// draft. Resume only after a previously parsed delimiter
// whose entire prefix is unchanged. An edit can change quoting to EOF.
export function createStatementIndex() {
  const ranges = [];
  let previous = "";
  return (source, cursor) => {
    if (source === previous) return ranges;
    let keep = precedingIndex(ranges, cursor) + 1;
    // When appending to an unterminated statement the new caret is past
    // its old end. Restart at the preceding delimiter in that case too.
    if (keep && ranges[keep - 1].end >= Math.min(cursor, previous.length)) keep--;
    const end = keep ? previous.indexOf(";", ranges[keep - 1].end) : -1;
    if (end < 0 || !source.startsWith(previous.slice(0, end + 1))) keep = 0;
    ranges.length = keep;
    previous = source;
    return scan(source, keep ? end + 1 : 0, ranges);
  };
}

export function sqlForRun(source, selectionStart, selectionEnd, { all = false, index } = {}) {
  const sql = String(source ?? "");
  if (all) return sql.trim();
  const start = Number.isInteger(selectionStart) ? selectionStart : 0;
  const end = Number.isInteger(selectionEnd) ? selectionEnd : start;
  if (start !== end) return sql.slice(Math.min(start, end), Math.max(start, end)).trim();

  const ranges = index ? index(sql, start) : scan(sql, 0, []);
  const range = ranges[Math.max(0, precedingIndex(ranges, start))];
  return range ? sql.slice(range.start, range.end) : "";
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
