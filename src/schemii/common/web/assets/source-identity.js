// A saved host is user input. Accept simple hostnames and IP literals, never parse a DSN for display.
export function serverAddress({ host, port }) {
  const literal = typeof host === "string" && (/^[\w.-]+$/.test(host) || /^\[?[0-9a-f:]*:[0-9a-f:]+\]?$/i.test(host));
  return literal && (Number.isInteger(port) ? `${host}:${port}` : host);
}

export function publicText(value) {
  return typeof value === "string" && !/[\p{C}\\=]|:\S|\S@\S|^\/|\/\//u.test(value) ? value : "";
}
