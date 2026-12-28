// For a link spanning one or more table columns, use a clear horizontal
// corridor between rows. The two bends stay in the gutters next to the ends.
function crossColumns(x1, y1, x2, y2, cards) {
  const left = Math.min(x1, x2), right = Math.max(x1, x2);
  const obstacles = cards.filter(card => card.left < right && card.right > left);
  if (!obstacles.some(card => card.top < Math.max(y1, y2) && card.bottom > Math.min(y1, y2))) return null;

  const middle = (y1 + y2) / 2;
  let above = middle, below = middle;
  // Sweep in both directions so overlapping ranges are skipped as a unit.
  for (const card of obstacles) {
    if (below > card.top - 16 && below < card.bottom + 16) below = card.bottom + 16;
  }
  for (let i = obstacles.length - 1; i >= 0; i--) {
    const card = obstacles[i];
    if (above > card.top - 16 && above < card.bottom + 16) above = card.top - 16;
  }
  const lane = middle - above < below - middle ? above : below;
  const direction = Math.sign(x2 - x1);
  const gutter = (x, y, sign) => {
    // Separate ascending and descending links sharing a pair of gutters.
    let width = y1 < y2 ? 26 : 46;
    for (const card of obstacles) {
      if (card.top > Math.max(lane, y) || card.bottom < Math.min(lane, y)) continue;
      width = Math.min(width, (sign > 0 ? card.left - x : x - card.right) - 6);
    }
    return width;
  };
  const start = gutter(x1, y1, direction);
  const end = gutter(x2, y2, -direction);
  // Overlapping custom layouts may have no usable gutter. Keep their original curve.
  if (start <= 0 || end <= 0) return null;
  const a = x1 + direction * start, b = x2 - direction * end;
  return `M ${x1} ${y1} C ${a} ${y1}, ${x1} ${lane}, ${a} ${lane} H ${b} C ${x2} ${lane}, ${b} ${y2}, ${x2} ${y2}`;
}

function directCurve(x1, y1, x2, y2, stacked) {
  const bend = Math.max(20, Math.abs(x2 - x1) * .48) * Math.sign(x2 - x1);
  const outside = Math.max(x1, x2) + 46;
  const c1 = stacked ? outside : x1 + bend;
  const c2 = stacked ? outside : x2 - bend;
  const loop = stacked && y1 === y2 ? 32 : 0;
  return `M ${x1} ${y1} C ${c1} ${y1 - loop}, ${c2} ${y2 + loop}, ${x2} ${y2}`;
}

// Bounds come from the model, with no layout reads during drag frames.
// Only a link with room for another card needs to build this ordered list.
export function createRelationshipRouter(width, getCards) {
  let bounds;
  return (sourceX, y1, targetX, y2) => {
    const stacked = Math.abs(sourceX - targetX) < width;
    const x1 = sourceX + (stacked || sourceX < targetX ? width : 0);
    const x2 = targetX + (stacked || sourceX > targetX ? width : 0);
    let data;
    if (!stacked && Math.abs(x2 - x1) > width) {
      bounds ||= getCards().map(({ x, y, height }) => ({
        left: x, right: x + width, top: y, bottom: y + height,
      })).sort((a, b) => a.top - b.top);
      data = crossColumns(x1, y1, x2, y2, bounds);
    }
    return { x1, x2, data: data || directCurve(x1, y1, x2, y2, stacked) };
  };
}
