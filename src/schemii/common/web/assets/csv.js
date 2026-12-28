export function csvCell(value) {
  if (value == null) return "\\N";
  const text = typeof value === "object" ? JSON.stringify(value) : String(value);
  const escaped = /^\\+N$/.test(text) ? "\\" + text : text;
  return '"' + escaped.replaceAll('"', '""') + '"';
}

export function serializeCsv(columns, rows) {
  return [columns, ...rows].map(row => row.map(csvCell).join(",")).join("\r\n");
}
