import { catalogTableId } from "./workspace-state.js";

export const CARD_WIDTH = 302;
export const HEADER_HEIGHT = 42;
export const COLUMN_HEIGHT = 32;
export const MAX_CARD_COLUMNS = 40;
const coordinate = value => Math.min(1_000_000, Math.max(-1_000_000, value));

function bodyHeight(table) {
  const rows = Math.min(table.columns.length, MAX_CARD_COLUMNS + 1);
  return HEADER_HEIGHT + rows * COLUMN_HEIGHT;
}

export function cardHeight(table) {
  return bodyHeight(table) + 2;
}

// Do not repack imported positions. Even an overlapping saved pair is intentional.
// Use the same deterministic grid for unplaced cards as for an empty layout.
export function initialPositions(tables, saved) {
  const byName = new Map(saved.map(({ name, x, y }) => [name, { x, y }]));
  const positions = new Map();
  const count = Math.min(10, Math.max(3, Math.ceil(Math.sqrt(tables.length))));
  const heights = Array(count).fill(90);
  for (const table of tables) {
    const column = heights.indexOf(Math.min(...heights));
    positions.set(catalogTableId(table), byName.get(table.name) || {
      x: coordinate(90 + column * 350),
      y: coordinate(heights[column]),
    });
    heights[column] += bodyHeight(table) + 80;
  }
  return positions;
}

export function diagramBounds(tables, positions, width) {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const table of tables) {
    const { x, y } = positions.get(catalogTableId(table));
    minX = Math.min(minX, x);
    minY = Math.min(minY, y);
    maxX = Math.max(maxX, x + width);
    maxY = Math.max(maxY, y + cardHeight(table));
  }
  return { minX, minY, maxX, maxY };
}

export function revealOffset(bounds, viewport, { right = 0, bottom = 0 }) {
  const offset = (start, end, low, high) => {
    if (start < low || end - start > high - low) return low - start;
    return Math.min(0, high - end);
  };
  return {
    dx: offset(bounds.left, bounds.right, viewport.left + 12, viewport.right - right - 12),
    dy: offset(bounds.top, bounds.bottom, viewport.top + 12, viewport.bottom - bottom - 12),
  };
}

export function nudge(position, { key, shiftKey }) {
  const step = shiftKey ? 32 : 8;
  switch (key) {
    case "ArrowLeft": return { ...position, x: coordinate(position.x - step) };
    case "ArrowRight": return { ...position, x: coordinate(position.x + step) };
    case "ArrowUp": return { ...position, y: coordinate(position.y - step) };
    case "ArrowDown": return { ...position, y: coordinate(position.y + step) };
    default: return null;
  }
}
