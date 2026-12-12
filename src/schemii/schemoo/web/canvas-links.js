import { edgeRelationship } from "./logical-relationships.js";

export function svgNode(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

// Topology changes rebuild the index. Moving a source (or scrolling its ports)
// only touches the geometry of its adjacent links, including calculated sources.
export function createLinkLayer({ host, catalog, width, position, port, onSelect }) {
  const adjacent = new Map();
  const links = [];

  function move({ source, target, from, to, line, hit, start, end, caption }) {
    const a = position(source), b = position(target);
    const self = source === target, right = self || b.x >= a.x;
    const x1 = a.x + (right ? width : 0), x2 = b.x + (right && !self ? 0 : width);
    const y1 = a.y + port(source, from), y2 = b.y + port(target, to);
    const bend = (right ? 1 : -1) * Math.min(160, Math.max(32, Math.abs(x2 - x1) * .5));
    const d = self
      ? `M ${x1} ${y1} C ${x1 + 115} ${y1 - 65}, ${x2 + 115} ${y2 + 65}, ${x2} ${y2}`
      : `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
    if (line.getAttribute("d") === d) return;
    line.setAttribute("d", d);
    hit.setAttribute("d", d);
    start.setAttribute("cx", x1); start.setAttribute("cy", y1);
    end.setAttribute("cx", x2); end.setAttribute("cy", y2);
    caption.setAttribute("x", self ? x1 + 76 : (x1 + x2) / 2);
    caption.setAttribute("y", (y1 + y2) / 2 - 7);
  }

  function add(source, target, from, to, edge) {
    if (!source || !target) return;
    const group = svgNode("g", { class: edge ? "sc-edge" : "sc-edge sc-derived-edge", tabindex: 0, role: "button" });
    const title = svgNode("title"), hit = svgNode("path", { class: "sc-edge-hit" });
    const line = svgNode("path", { class: "sc-edge-line" }), caption = svgNode("text", { class: "sc-edge-label" });
    const start = svgNode("circle", { r: 4 }), end = svgNode("circle", { r: 4 });
    if (edge) group.dataset.edgeId = edge.id;
    const select = () => onSelect(edge ? { edge: edge.id } : { node: target.id });
    group.addEventListener("click", select);
    group.addEventListener("keydown", event => {
      if (["Enter", " "].includes(event.key)) { event.preventDefault(); select(); }
    });
    group.append(title, hit, line, start, end, caption);
    host.append(group);
    const link = { source, target, from, to, edge, group, title, hit, line, start, end, caption };
    links.push(link);
    for (const id of new Set([source.id, target.id])) {
      if (!adjacent.has(id)) adjacent.set(id, []);
      adjacent.get(id).push(link);
    }
    move(link);
  }

  function rebuild(draft) {
    adjacent.clear();
    links.length = 0;
    host.replaceChildren();
    const nodes = new Map(draft.nodes.map(node => [node.id, node]));
    for (const target of draft.nodes) {
      if (!target.derivation) continue;
      const { source, connection } = target.derivation;
      const pair = connection?.columns[0];
      add(nodes.get(connection?.target || source), target, pair?.target, pair?.source);
    }
    for (const edge of draft.edges) {
      const relation = edgeRelationship(edge, catalog);
      if (relation) add(nodes.get(edge.source), nodes.get(edge.target), relation.sourceColumn, relation.targetColumn, edge);
    }
  }

  function update(cycles, used, changed) {
    for (const { edge, source, target, from, to, title, group, caption } of links) {
      let label;
      if (edge) {
        const cycle = edge.enabled && cycles.has(edge.id);
        const state = !edge.enabled ? "disabled" : cycle ? "cycle" : used.has(edge.id) ? "current preview path" : "enabled · not in current preview";
        label = `${source.label || source.table}.${from} to ${target.label || target.table}.${to}${edge.kind === "logical" ? " · logical relationship" : ""} · ${state}`;
        group.classList.toggle("sc-disabled", !edge.enabled);
        group.classList.toggle("sc-cycle", cycle);
        group.classList.toggle("sc-used", edge.enabled && used.has(edge.id));
        group.classList.toggle("sc-source-changed", changed.has(edge.id));
        const text = cycle ? "CYCLE" : "";
        if (caption.textContent !== text) caption.textContent = text;
      } else {
        label = from ? `${target.label}.${to} connects to ${source.label}.${from}` : `${target.label} calculated from ${source.label}`;
      }
      if (label !== title.textContent) {
        title.textContent = label;
        group.setAttribute("aria-label", label);
      }
    }
  }

  return {
    rebuild, update,
    reposition(id) { adjacent.get(id)?.forEach(move); },
    select(id) {
      for (const { group, edge } of links) group.classList.toggle("sc-selected", Boolean(edge && edge.id === id));
    },
  };
}
