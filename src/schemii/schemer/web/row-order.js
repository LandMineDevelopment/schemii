// PostgreSQL sends exact decimals as strings. Compare the decimal point
// position, then significant digits, without rounding through a JS number.
function decimalKey(value) {
  const match = /^([+-]?)(\d*)\.?(\d*)(?:e([+-]?\d+))?$/i.exec(value);
  if (!match || !(match[2] || match[3])) return null;
  const [, sign, integer, fraction, exponent] = match;
  const digits = integer + fraction;
  const first = digits.search(/[1-9]/);
  if (first === -1) return { sign: 0 };
  return { sign: sign === '-' ? -1 : 1, position: integer.length - first + Number(exponent || 0),
    digits: digits.slice(first).replace(/0+$/, '') };
}

function compareDecimals(a, b) {
  if (a.sign !== b.sign) return a.sign - b.sign;
  if (!a.sign) return 0;
  const difference = a.position - b.position || (a.digits === b.digits ? 0 : a.digits < b.digits ? -1 : 1);
  return a.sign * difference;
}

export function rowOrder(rows, column, type, ascending) {
  const numeric = /^(?:smallint|integer|bigint|int[248]?|numeric|decimal|real|double precision|float[48]?)\b/i.test(type);
  const keys = numeric && rows.map(row => decimalKey(row[column]));
  const collator = new Intl.Collator(undefined, { numeric: true });
  return rows.map((_, i) => i).sort((left, right) => {
    const a = rows[left][column], b = rows[right][column];
    if (a === null || b === null) return Number(a === null) - Number(b === null);
    const comparison = keys[left] && keys[right] ? compareDecimals(keys[left], keys[right])
      : typeof a === 'number' && typeof b === 'number' ? a - b : collator.compare(a, b);
    return ascending ? comparison : -comparison;
  });
}
