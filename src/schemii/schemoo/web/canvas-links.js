import { columnPairs, edgeRelationship, mappingLabel } from "./relationships.js";

export function svgNode(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

// A stacked pair needs both ports on the same side. Use the wider of
// the two clear gutters and stagger nested paths sharing the same port.
function stackedRoute(a, b, width, boxes, tier) {
  const left = Math.min(a.x, b.x), right = Math.max(a.x, b.x) + width;
  let before = 200, after = 200;
  for (const box of boxes) {
    if (box.bottom < Math.min(a.y, b.y) || box.top > Math.max(a.y, b.y)) continue;
    if (box.right <= left) before = Math.min(before, left - box.right);
    if (box.left >= right) after = Math.min(after, box.left - right);
  }
  const side = after >= before ? width : 0;
  const gap = Math.max(before, after);
  const x1 = a.x + side, x2 = b.x + side;
  const offset = Math.min(Math.max(gap / 2, gap - 26), 34 + tier * 24);
  const x = side ? right + offset : left - offset;
  if (a.y === b.y) {
    const control = x + (x - x1) / 3;
    return { x1, x2, x, y: a.y,
      d: `M ${x1} ${a.y} C ${control} ${a.y - 55} ${control} ${b.y + 55} ${x2} ${b.y}` };
  }
  return { x1, x2, x, y: (a.y + b.y) / 2,
    d: `M ${x1} ${a.y} H ${x} V ${b.y} H ${x2}` };
}

// Leave a direct curve between neighboring cards. For a long connection,
// cross intervening columns in the closest clear gap between their rows.
function acrossRoute(a, b, width, boxes, lanes) {
  const forward = a.x < b.x;
  const x1 = forward ? a.x + width : a.x, x2 = forward ? b.x : b.x + width;
  const x = (x1 + x2) / 2, y = (a.y + b.y) / 2;
  const left = Math.min(x1, x2), right = Math.max(x1, x2);
  const between = boxes.filter(box => box.left >= left && box.right <= right);
  if (between.some(box => box.top <= Math.max(a.y, b.y) && box.bottom >= Math.min(a.y, b.y))) {
    const nearby = lanes.filter(lane => lane.left < right && lane.right > left);
    const rows = [...between, ...nearby].sort((u, v) => u.top - v.top);
    let above = y, below = y;
    for (const row of rows) if (row.top - 18 < below && below < row.bottom + 18) below = row.bottom + 18;
    for (const row of rows.reverse()) if (row.top - 18 < above && above < row.bottom + 18) above = row.top - 18;
    const lane = y - above <= below - y ? above : below;
    lanes.push({ left, right, top: lane - 10, bottom: lane + 10 });
    const exit = left + Math.min(16, (Math.min(...between.map(row => row.left)) - left) / 2);
    const entry = right - Math.min(16, (right - Math.max(...between.map(row => row.right))) / 2);
    return { x1, x2, x, y: lane - 4,
      d: `M ${x1} ${a.y} H ${forward ? exit : entry} V ${lane} H ${forward ? entry : exit} V ${b.y} H ${x2}` };
  }
  const bend = Math.sign(x2 - x1) * Math.min(160, Math.abs(x2 - x1) / 2);
  return { x1, x2, x, y: y - 7, d: `M ${x1} ${a.y} C ${x1 + bend} ${a.y}, ${x2 - bend} ${b.y}, ${x2} ${b.y}` };
}

// Drag frames move adjacent links only. Drop and Fit recompute the shared gutters.
export function createLinkLayer({ host, catalog, width, position, height, port, onSelect }) {
  const adjacent = new Map();
  const links = [];
  let nodes, boxes;

  function layout() {
    boxes = [...nodes.values()].map(node => {
      const { x, y } = position(node);
      return { left: x, top: y, right: x + width, bottom: y + height(node) };
    });
    const lanes = [], extent = { left: Infinity, right: -Infinity, top: Infinity, bottom: -Infinity };
    for (const link of links) {
      move(link, lanes);
      extent.top = Math.min(extent.top, link.captionY - 18);
      extent.bottom = Math.max(extent.bottom, link.captionY + 18);
      extent.left = Math.min(extent.left, link.captionX - 30);
      extent.right = Math.max(extent.right, link.captionX + 30);
    }
    return extent;
  }

  function move(link, lanes = []) {
    const { source, target, parts, caption } = link;
    const a = position(source), b = position(target);
    const stacked = Math.abs(a.x - b.x) < width;
    for (const { sourceColumn, targetColumn, line, hit, start, end } of parts) {
      const y1 = a.y + port(source, sourceColumn), y2 = b.y + port(target, targetColumn);
      const from = { x: a.x, y: y1 }, to = { x: b.x, y: y2 };
      const tier = stacked ? boxes.filter(box => box.left === a.x && box.top > Math.min(a.y, b.y) && box.top < Math.max(a.y, b.y)).length : 0;
      const { x1, x2, x, y, d } = stacked
        ? stackedRoute(from, to, width, boxes, tier)
        : acrossRoute(from, to, width, boxes, lanes);
      if (line.getAttribute("d") === d) continue;
      line.setAttribute("d", d);
      hit.setAttribute("d", d);
      start.setAttribute("cx", x1); start.setAttribute("cy", y1);
      end.setAttribute("cx", x2); end.setAttribute("cy", y2);
      if (line === parts[0].line) {
        link.captionX = x;
        link.captionY = y;
        caption.setAttribute("x", x);
        caption.setAttribute("y", y);
      }
    }
  }

  function add(source, target, pairs, edge) {
    if (!source || !target) return;
    const group = svgNode("g", { class: edge ? "sc-edge" : "sc-edge sc-derived-edge", tabindex: 0, role: "button" });
    const title = svgNode("title"), caption = svgNode("text", { class: "sc-edge-label" });
    group.append(title);
    // One selectable relationship, with a port-to-port line for every pair.
    const parts = (pairs.length ? pairs : [{}]).map(pair => {
      const hit = svgNode("path", { class: "sc-edge-hit" }), line = svgNode("path", { class: "sc-edge-line" });
      const start = svgNode("circle", { r: 4 }), end = svgNode("circle", { r: 4 });
      group.append(hit, line, start, end);
      return { ...pair, hit, line, start, end };
    });
    if (edge) group.dataset.edgeId = edge.id;
    const select = () => onSelect(edge ? { edge: edge.id } : { node: target.id });
    group.addEventListener("click", select);
    group.addEventListener("keydown", event => {
      if (["Enter", " "].includes(event.key)) { event.preventDefault(); select(); }
    });
    group.append(caption);
    host.append(group);
    const link = { source, target, pairs, edge, group, title, parts, caption };
    links.push(link);
    for (const id of new Set([source.id, target.id])) {
      if (!adjacent.has(id)) adjacent.set(id, []);
      adjacent.get(id).push(link);
    }
  }

  function rebuild(draft) {
    adjacent.clear();
    links.length = 0;
    host.replaceChildren();
    nodes = new Map(draft.nodes.map(node => [node.id, node]));
    for (const target of draft.nodes) {
      if (!target.derivation) continue;
      const { source, connection } = target.derivation;
      const pairs = (connection?.columns || []).map(pair => ({ sourceColumn: pair.target, targetColumn: pair.source }));
      add(nodes.get(connection?.target || source), target, pairs);
    }
    for (const edge of draft.edges) {
      const source = nodes.get(edge.source), target = nodes.get(edge.target);
      const pairs = columnPairs(edgeRelationship(edge, catalog, source, target));
      if (pairs.length) add(source, target, pairs, edge);
    }
    layout();
  }

  function update(cycles, used, changed) {
    for (const { edge, source, target, pairs, title, group, caption } of links) {
      let label;
      if (edge) {
        const cycle = edge.enabled && cycles.has(edge.id);
        const state = !edge.enabled ? "disabled" : cycle ? "cycle" : used.has(edge.id) ? "current preview path" : "enabled · not in current preview";
        const mapping = mappingLabel(source.label || source.table, target.label || target.table, pairs);
        label = `${mapping}${edge.kind === "logical" ? " · logical relationship" : ""} · ${state}`;
        group.classList.toggle("sc-disabled", !edge.enabled);
        group.classList.toggle("sc-cycle", cycle);
        group.classList.toggle("sc-used", edge.enabled && used.has(edge.id));
        group.classList.toggle("sc-source-changed", changed.has(edge.id));
        const text = cycle ? "CYCLE" : "";
        if (caption.textContent !== text) caption.textContent = text;
      } else {
        label = pairs.length ? mappingLabel(source.label, target.label, pairs, true) : `${target.label} calculated from ${source.label}`;
      }
      if (label !== title.textContent) {
        title.textContent = label;
        group.setAttribute("aria-label", label);
      }
    }
  }

  return {
    rebuild, update, layout,
    reposition(id) { adjacent.get(id)?.forEach(link => move(link)); },
    select(id) {
      for (const { group, edge } of links) group.classList.toggle("sc-selected", Boolean(edge && edge.id === id));
    },
  };
}
