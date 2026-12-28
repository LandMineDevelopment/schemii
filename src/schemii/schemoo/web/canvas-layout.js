export const WIDTH = 286, HEADER = 60, CARD_GAP = 24;

export function inlineType(type = "") {
  return type.replace("character varying", "varchar")
    .replace(/^timestamp(\(\d+\))? with time zone$/i, "timestamptz$1")
    .replace(/^timestamp(\(\d+\))? without time zone$/i, "timestamp$1");
}

// Search the nearby card edges so a new or displaced card moves only as far
// as needed. The same geometry is used for drawing, Fit, and placement.
export function openPosition(node, desired, occupied, height) {
  const nodeHeight = height(node);
  const clear = candidate => occupied.every(other =>
    candidate.x + WIDTH + CARD_GAP <= other.x || other.x + WIDTH + CARD_GAP <= candidate.x ||
    candidate.y + nodeHeight + CARD_GAP <= other.y || other.y + height(other) + CARD_GAP <= candidate.y);
  if (clear(desired)) return desired;
  const xOptions = new Set([desired.x]), yOptions = new Set([desired.y]);
  for (const other of occupied) {
    xOptions.add(other.x - WIDTH - CARD_GAP);
    xOptions.add(other.x + WIDTH + CARD_GAP);
    yOptions.add(other.y - nodeHeight - CARD_GAP);
    yOptions.add(other.y + height(other) + CARD_GAP);
  }
  let best;
  for (const x of xOptions) for (const y of yOptions) {
    const distance = (x - desired.x) ** 2 + (y - desired.y) ** 2;
    if (best && (distance > best.distance || (distance === best.distance && (y > best.y || (y === best.y && x >= best.x))))) continue;
    if (clear({ x, y })) best = { x, y, distance };
  }
  const selected = best || desired;
  return { x: selected.x, y: selected.y };
}
