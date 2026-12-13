import { createLinkLayer, svgNode } from "./canvas-links.js";
import { PREVIEW_OUTPUT_LIMIT } from "./preview-state.js";
import { comparableTypes, validateLogicalRelationship } from "./logical-relationships.js";
import { GraphViewport } from "#common/graph-viewport.js";
import { isAlias } from "./alias-model.js";
import { setFieldExposure } from "./model-state.js";
import { nodeColumns } from "./model-columns.js";
import { indexColumnBindings } from "./model-filter-links.js";
import { createIconElement } from "/assets/common/ui.js";

const WIDTH = 286, HEADER = 60, CARD_GAP = 24;
const el = (tag, className, text) => {
  const node = document.createElement(tag);
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};

/** A model-specific rendering surface backed by the shared product viewport. */
export function createModelCanvas({ host, catalog, getDraft, onChange, onSelect, onCreateConnection, connectionButton, zoomOutput }) {
  const touch = matchMedia("(pointer: coarse)").matches;
  const ROW = touch ? 36 : 30, VISIBLE_ROWS = touch ? 8 : 10;
  host.style.setProperty("--field-height", `${ROW}px`);
  host.style.setProperty("--fields-height", `${ROW * VISIBLE_ROWS}px`);
  host.classList.add("sc-canvas");
  host.tabIndex = 0;
  host.setAttribute("aria-label", "Semantic model canvas. Drag background or focus the canvas and use arrow keys to pan; focus a source and use arrow keys to move it; scroll to zoom.");
  const stage = el("div", "sc-stage"), cards = el("div", "sc-cards");
  const edges = svgNode("svg", { class: "sc-edges", "aria-label": "Model relationships" });
  stage.append(edges, cards);
  host.append(stage);
  let connecting=false, connectionSource=null;
  const controls=el("div","sc-connection-tools"), connect=connectionButton, notice=el("span","sc-connection-status");
  connect.disabled=false;notice.setAttribute("role","status");
  controls.append(notice);host.append(controls);
  function connectionMode(enabled) {
    connecting = enabled;
    connectionSource = null;
    connect.title = enabled ? "Cancel connection" : "Draw connection";
    connect.setAttribute("aria-label", connect.title);
    connect.setAttribute("aria-pressed", String(enabled));
    notice.textContent = enabled ? "Choose the first column, then a compatible column. Query direction follows the starting object." : "";
    syncConnection();
  }

  function syncConnection() {
    const focused = document.activeElement?.closest(".sc-column");
    let focusTarget;
    const compatibleTypes = new Map();
    for (const view of fieldViews.values()) {
      const { row, node, column, input, quick, label } = view;
      if (input.disabled !== connecting) {
        input.disabled = connecting;
        quick.hidden = connecting || !input.checked;
        if (connecting) {
          row.tabIndex = 0;
          row.setAttribute("role", "button");
        } else {
          row.classList.remove("sc-connection-source", "sc-connection-target", "sc-connection-invalid");
          for (const attr of ["role", "tabindex", "aria-disabled", "aria-pressed", "aria-label"]) row.removeAttribute(attr);
        }
      }
      if (connecting) {
        const chosen = connectionSource?.node.id === node.id && connectionSource.column.name === column.name;
        const type = column.dataType;
        if (!compatibleTypes.has(type)) compatibleTypes.set(type, comparableTypes(connectionSource ? connectionSource.column.dataType : type, type));
        const compatible = !node.derivation && compatibleTypes.get(type);
        row.classList.toggle("sc-connection-source", chosen);
        row.classList.toggle("sc-connection-target", !!connectionSource && compatible && !chosen);
        row.classList.toggle("sc-connection-invalid", !compatible);
        if (row.getAttribute("aria-disabled") !== String(!compatible)) {
          row.setAttribute("aria-disabled", String(!compatible));
        }
        if (row.getAttribute("aria-pressed") !== String(chosen)) row.setAttribute("aria-pressed", String(chosen));
        const action = `Connect ${label}${compatible ? "" : " · incompatible type"}`;
        if (row.getAttribute("aria-label") !== action) row.setAttribute("aria-label", action);
      }
      if (row === focused) focusTarget = connecting ? row : input;
    }
    focusTarget?.focus({ preventScroll: true });
  }

  function activateColumn(event) {
    if (!connecting || (event.type === "keydown" && !["Enter", " "].includes(event.key))) return;
    const row = event.target.closest(".sc-column");
    if (!row) return;
    event.preventDefault();
    event.stopPropagation();
    if (row.getAttribute("aria-disabled") === "true") return;
    const view = fieldViews.get(JSON.stringify([row.closest(".sc-node").dataset.nodeId, row.dataset.columnName]));
    chooseColumn(view.node, view.column);
  }
  cards.addEventListener("click", activateColumn);
  cards.addEventListener("keydown", activateColumn);
  connect.onclick=()=>connectionMode(!connecting);
  function chooseColumn(node,column) {
    if (!connectionSource) {
      connectionSource = { node, column };
      notice.textContent = `${node.label}.${column.name} selected. Choose a highlighted column.`;
      syncConnection();
      return;
    }
    const edge={id:`logical_${crypto.randomUUID().replaceAll("-","")}`,kind:"logical",source:connectionSource.node.id,sourceColumn:connectionSource.column.name,target:node.id,targetColumn:column.name,enabled:true};
    const error=validateLogicalRelationship(edge,getDraft(),catalog);
    if(error){notice.textContent=error;return;}
    connectionMode(false);onCreateConnection(edge);
  }
  const viewport = new GraphViewport({ host, stage, zoomOutput, minZoom: 0.08, maxZoom: 1.8,
    canStartPan: event => !event.target.closest(".sc-node, .sc-edge, .sc-connection-tools") });
  viewport.handleWheel = event => {
    if (event.target.closest(".sc-node-fields") && !event.ctrlKey && !event.metaKey) return;
    event.preventDefault();
    const zoom = viewport.getView().zoom;
    viewport.zoomAt(zoom * (Math.exp(-event.deltaY * 0.0015) - 1), event.clientX, event.clientY);
  };
  let cycleEdges = new Set(), usedEdges = new Set(), selection = null;
  let filterNodes = new Set(), sourceIssueNodes = new Set(), sourceIssueEdges = new Set();
  let destroyed = false, initialFit = true, fitFrame;
  const columns = node => nodeColumns(getDraft(), catalog, node);
  const height = node => HEADER + Math.min(columns(node).length, VISIBLE_ROWS) * ROW + 2;
  const fieldLists = new Map(), portIndexes = new Map(), cardViews = new Map();
  const fieldViews = new Map();
  // Reuse the parsed SVG for the icons repeated across all field rows.
  const fieldIcons = new Map();
  function fieldIcon(name) {
    if (!fieldIcons.has(name)) fieldIcons.set(name, createIconElement(name));
    return fieldIcons.get(name).cloneNode(true);
  }
  const scrollOffsets = new Map();
  const port = (node, column) => {
    const index = portIndexes.get(node.id)?.get(column) ?? -1;
    if (index < 0) return HEADER / 2;
    const offset = scrollOffsets.get(node.id) || 0;
    return Math.max(HEADER + ROW / 2, Math.min(HEADER + Math.min(portIndexes.get(node.id).size, VISIBLE_ROWS) * ROW - ROW / 2, HEADER + (index + .5) * ROW - offset));
  };
  const position = node => viewport.dragPosition(node.id) || { x: node.x, y: node.y };

  const links = createLinkLayer({ host: edges, catalog, width: WIDTH, position, port, onSelect });

  function select(next) {
    selection = next;
    for (const [id, view] of cardViews) view.card.classList.toggle("sc-selected", id === next?.node);
    links.select(next?.edge);
  }

  // Search the nearby card edges so a new or displaced card moves only as far
  // as needed. The same geometry is used for drawing, Fit, and placement.
  function openPosition(node, desired, occupied) {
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

  function repairOverlaps() {
    const nodes = getDraft().nodes;
    // Preserve original source locations first. Aliases are appended later and
    // remain the movable party even when a saved draft has a different order.
    const ordered = [...nodes].sort((a, b) => Number(isAlias(a)) - Number(isAlias(b)));
    const occupied = [];
    let changed = false;
    for (const node of ordered) {
      const next = openPosition(node, { x: node.x, y: node.y }, occupied);
      if (next.x !== node.x || next.y !== node.y) {
        node.x = next.x; node.y = next.y;
        const card = cardViews.get(node.id)?.card;
        links.reposition(node.id);
        if (card) { card.style.left = `${node.x}px`; card.style.top = `${node.y}px`; }
        changed = true;
      }
      occupied.push(node);
    }
    if (changed) onChange?.({ layoutOnly: true });
  }

  function ensureLayout() {
    const nodes = getDraft().nodes;
    const count = Math.max(1, Math.ceil(Math.sqrt(nodes.length)));
    const bottoms = Array(count).fill(40);
    nodes.forEach((node, index) => {
      const col = index % count;
      if (!Number.isFinite(node.x) || !Number.isFinite(node.y)) {
        node.x = 50 + col * (WIDTH + 130);
        node.y = bottoms[col];
      }
      bottoms[col] = Math.max(bottoms[col], node.y + height(node) + 110);
    });
  }

  let previousOutputs, atLimit;
  function updatePreview() {
    const draft = getDraft();
    const plain = new Set(), included = new Set();
    for (const field of draft.fields) {
      const key = JSON.stringify([field.table, field.column]);
      included.add(key);
      if (!field.aggregate || field.aggregate === "none") plain.add(key);
    }
    for (const [id, { card, root }] of cardViews) {
      const isRoot = id === draft.root;
      card.classList.toggle("sc-root", isRoot);
      if (root.hidden === isRoot) root.hidden = !isRoot;
    }
    const full = draft.fields.length >= PREVIEW_OUTPUT_LIMIT;
    const keys = !previousOutputs || full !== atLimit ? fieldViews.keys() : new Set([...previousOutputs, ...included]);
    previousOutputs = included;
    atLimit = full;
    for (const key of keys) {
      const view = fieldViews.get(key);
      if (!view) continue;
      const { row, quick, label } = view;
      row.classList.toggle("sc-output", included.has(key));
      const selected = plain.has(key);
      const disabled = !selected && full;
      if (quick.disabled !== disabled) quick.disabled = disabled;
      const action = selected ? `Remove ${label} from preview` : `Add ${label} to preview`;
      if (quick.title === action) continue;
      quick.title = action;
      quick.setAttribute("aria-label", action);
      quick.replaceChildren(fieldIcon(selected ? "check" : "add"));
    }
  }

  function update(options) {
    if (options.cycleEdges !== undefined) cycleEdges = new Set(options.cycleEdges);
    if (options.usedEdges !== undefined) usedEdges = new Set(options.usedEdges);
    if (options.sourceIssues !== undefined) {
      sourceIssueNodes = new Set(); sourceIssueEdges = new Set();
      for (const issue of options.sourceIssues) {
        if (issue.nodeId) sourceIssueNodes.add(issue.nodeId);
        if (issue.edgeId) sourceIssueEdges.add(issue.edgeId);
        for (const id of issue.nodeIds || []) sourceIssueNodes.add(id);
        for (const id of issue.edgeIds || []) sourceIssueEdges.add(id);
        if (issue.table) for (const node of getDraft().nodes) if (node.table === issue.table) sourceIssueNodes.add(node.id);
      }
      for (const [id, view] of cardViews) {
        view.card.classList.toggle("sc-source-changed", sourceIssueNodes.has(id));
        if (view.issue.hidden === sourceIssueNodes.has(id)) view.issue.hidden = !sourceIssueNodes.has(id);
      }
    }
    links.update(cycleEdges, usedEdges, sourceIssueEdges);
  }

  function setBadge({ badges, primary }, bindings) {
    const description = bindings.length ? `Model filters: ${[...new Set(bindings.map(binding => binding.scope.label))].join(", ")}` : "";
    if (badges.title === (description || (primary ? "Primary key" : ""))) return;
    badges.replaceChildren();
    badges.title = description || (primary ? "Primary key" : "");
    if (description) {
      const marker = el("span", "sc-column-filter");
      marker.title = description;
      marker.setAttribute("aria-label", description);
      marker.append(fieldIcon("filter"));
      badges.append(marker);
    } else if (primary) badges.append(fieldIcon("key"));
  }

  function syncBindings() {
    const bindingsFor = indexColumnBindings(getDraft());
    for (const view of fieldViews.values()) setBadge(view, bindingsFor(view.node.id, view.column.name));
  }

  function rename(node) {
    const { card, title } = cardViews.get(node.id);
    const fields = fieldLists.get(node.id);
    fields.setAttribute("aria-label", `${node.label} fields; scroll to see all ${fields.childElementCount} fields`);
    title.title = title.textContent = node.label;
    card.setAttribute("aria-label", `${node.label} model source`);
    for (const derived of getDraft().nodes) {
      if (derived.derivation?.source !== node.id) continue;
      const detail = cardViews.get(derived.id).source;
      detail.title = detail.textContent = node.label;
    }
    for (const view of fieldViews.values()) {
      if (view.node !== node) continue;
      view.label = `${node.label}.${view.column.name}`;
      view.input.setAttribute("aria-label", `Expose ${view.label}`);
    }
    previousOutputs = null;
    updatePreview();
    if (connecting) syncConnection();
  }

  function render() {
    if (destroyed) return;
    // Redrawing cards detaches node drag handles, but the host stays mounted.
    // Keep host pan and pinch gestures active while validation refreshes.
    if (viewport.drag) viewport.cancelInteractions();
    ensureLayout();
    const scrollPositions = new Map([...fieldLists].map(([id, list]) => [id, list.scrollTop]));
    const focusedRow = document.activeElement?.closest?.(".sc-column");
    const focusKey = focusedRow && [focusedRow.closest(".sc-node")?.dataset.nodeId, focusedRow.dataset.columnName];
    fieldLists.clear(); portIndexes.clear(); cardViews.clear(); fieldViews.clear();
    previousOutputs = null;
    scrollOffsets.clear();
    const fragment = document.createDocumentFragment();
    const draft = getDraft();
    if (connectionSource && !draft.nodes.includes(connectionSource.node)) connectionMode(false);
    const bindingsFor = indexColumnBindings(draft);
    const exposed = draft.exposedFields && new Set(draft.exposedFields.map(field => JSON.stringify([field.table, field.column])));
    for (const node of draft.nodes) {
      const card = el("section", `sc-node${isAlias(node) ? " sc-alias" : ""}${node.derivation ? " sc-derived" : ""}${filterNodes.has(node.id) ? " sc-filter-bound" : ""}`);
      const table = catalog.tables.find(table => table.name === node.table);
      const nodeFields = columns(node);
      portIndexes.set(node.id, new Map(nodeFields.map((column, index) => [column.name, index])));
      card.dataset.nodeId = node.id;
      card.style.left = `${node.x}px`; card.style.top = `${node.y}px`;
      card.setAttribute("aria-label", `${node.label || node.table} model source`);
      const header = el("button", "sc-node-header"); header.type = "button";
      header.title = "Select source to inspect. Drag to move; arrow keys move the source.";
      const root = el("span", "sc-root-label", "ROOT"), issue = el("span", "sc-source-badge", "SOURCE CHANGED");
      issue.hidden = !sourceIssueNodes.has(node.id);
      card.classList.toggle("sc-source-changed", !issue.hidden);
      const detail = node.derivation ? draft.nodes.find(n => n.id === node.derivation.source)?.label || node.table : node.table;
      const source = el("small", "sc-node-detail", detail);
      source.title = detail;
      const title = el("strong", "sc-node-name", node.label || node.table);
      title.title = title.textContent;
      const flags = el("span", "sc-node-flags");
      if (isAlias(node)) flags.append(el("span", "sc-alias-badge", "ALIAS"));
      if (node.derivation) flags.append(el("span", "sc-alias-badge", node.derivation.kind === "row" ? "CALC" : "SUMMARY"));
      flags.append(root, issue);
      header.append(createIconElement(node.derivation ? "schemas" : "tables"), title, source, flags);
      cardViews.set(node.id, { card, root, issue, title, source });
      let moved = false;
      header.addEventListener("pointerdown", event => {
        event.stopPropagation(); moved = false;
        viewport.beginNodeDrag(event, { key: node.id, element: card, position: node,
          onFrame: () => { moved = true; links.reposition(node.id); },
          onCommit: next => { Object.assign(node, next); onChange?.({ layoutOnly: true }); },
          onCancel: () => links.reposition(node.id),
        });
      });
      header.addEventListener("click", () => {
        if (moved) { moved = false; return; }
        onSelect({ node: node.id });
      });
      header.addEventListener("keydown", event => {
        const delta = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
        if (!delta) return;
        event.preventDefault(); const distance = event.shiftKey ? 50 : 10;
        node.x += delta[0] * distance; node.y += delta[1] * distance;
        card.style.left = `${node.x}px`; card.style.top = `${node.y}px`;
        links.reposition(node.id); reveal(header); onChange?.({ layoutOnly: true });
      });
      card.append(header);
      const fields = el("div", "sc-node-fields");
      fields.tabIndex = 0;
      fields.setAttribute("role", "group");
      fields.setAttribute("aria-label", `${node.label || node.table} fields; scroll to see all ${nodeFields.length} fields`);
      fields.addEventListener("scroll", () => {
        scrollOffsets.set(node.id, fields.scrollTop);
        links.reposition(node.id);
      }, { passive: true });
      for (const column of nodeFields) {
        const row = el("div", "sc-column"), input = document.createElement("input");
        const field = el("label", "sc-field");
        row.dataset.columnName = column.name;
        input.type = "checkbox";
        const key = JSON.stringify([node.id, column.name]);
        input.checked = !exposed || exposed.has(key);
        input.setAttribute("aria-label", `Expose ${node.label || node.table}.${column.name}`);
        input.title = "Expose this field to reports";
        input.addEventListener("change", () => {
          const current = getDraft();
          setFieldExposure(current, catalog, node.id, column.name, input.checked);
          onChange?.({ exposure: true, key, checked: input.checked });
        });
        const name = el("span", "sc-column-name", column.label || column.name), type = el("small", "sc-column-type", column.dataType?.replace("character varying", "varchar"));
        name.title = column.label || column.name; type.title = column.dataType;
        const badges = el("span", "sc-column-badges");
        field.append(input, badges, name, type);
        row.append(field);
        const label = `${node.label || node.table}.${column.name}`;
        const quick = el("button", "sc-quick");
        quick.type = "button";
        quick.hidden = !input.checked;
        quick.onclick = () => {
          const { fields } = getDraft();
          const index = fields.findIndex(f => f.table === node.id && f.column === column.name && (!f.aggregate || f.aggregate === "none"));
          if (index >= 0) fields.splice(index, 1);
          else if (fields.length < PREVIEW_OUTPUT_LIMIT) fields.push({ table: node.id, column: column.name, aggregate: "none" });
          onChange({ outputs: true });
        };
        row.append(quick);
        const view = { row, quick, input, label, badges, node, column, primary: !node.derivation && table?.primaryKey?.includes(column.name) };
        fieldViews.set(key, view);
        setBadge(view, bindingsFor(node.id, column.name));
        fields.append(row);
      }
      card.append(fields);
      fieldLists.set(node.id, fields);
      fragment.append(card);
    }
    cards.replaceChildren(fragment);
    for (const [id, offset] of scrollPositions) {
      if (!offset || !fieldLists.has(id)) continue;
      const list = fieldLists.get(id);
      list.scrollTop = offset;
      scrollOffsets.set(id, list.scrollTop);
    }
    if (connecting) syncConnection();
    if (focusKey) {
      const row = [...fieldLists.get(focusKey[0])?.children || []].find(candidate => candidate.dataset.columnName === focusKey[1]);
      (connecting ? row : row?.querySelector("input"))?.focus({ preventScroll: true });
    }
    links.rebuild(draft);
    links.update(cycleEdges, usedEdges, sourceIssueEdges);
    select(selection);
    updatePreview();
    if (initialFit) { initialFit = false; fitFrame = requestAnimationFrame(fitInitial); }
  }

  function fit() {
    if (destroyed) return;
    ensureLayout(); const nodes = getDraft().nodes;
    if (!nodes.length) return;
    repairOverlaps();
    viewport.fitBounds({ minX: Math.min(...nodes.map(n => n.x)), minY: Math.min(...nodes.map(n => n.y)),
      maxX: Math.max(...nodes.map(n => n.x + WIDTH)) + (getDraft().edges.some(e => e.source === e.target) ? 100 : 0), maxY: Math.max(...nodes.map(n => n.y + height(n))) }, { maxZoom: 1, paddingScale: .98 });
  }
  function fitInitial() {
    fit();
    if (viewport.getView().zoom >= .82) return;
    const draft = getDraft();
    const root = draft.nodes.find(node => node.id === (draft.defaultRoot || draft.root)) || draft.nodes[0];
    if (!root) return;
    viewport.setView({
      x: host.clientWidth / 2 - root.x - WIDTH / 2,
      y: host.clientHeight / 2 - root.y - height(root) / 2,
      zoom: 1,
    });
  }
  // Pan the shared viewport instead of letting native focus scroll the
  // transformed stage. For a long link, reveal its midpoint on the curve.
  function reveal(target) {
    const bounds = host.getBoundingClientRect();
    if (!bounds.width || !bounds.height) return;
    const path = target.closest(".sc-edge")?.querySelector(".sc-edge-line");
    let rect;
    if (path) {
      const point = path.getPointAtLength(path.getTotalLength() / 2).matrixTransform(path.getScreenCTM());
      rect = { left: point.x, right: point.x, top: point.y, bottom: point.y };
    } else {
      const card = target.closest(".sc-node");
      if (!card) return;
      const box = card.getBoundingClientRect();
      rect = box.width + 24 <= bounds.width && box.height + 24 <= bounds.height ? box : target.getBoundingClientRect();
    }
    const dx = rect.left < bounds.left + 12 ? bounds.left + 12 - rect.left : Math.min(0, bounds.right - 12 - rect.right);
    const dy = rect.top < bounds.top + 12 ? bounds.top + 12 - rect.top : Math.min(0, bounds.bottom - 12 - rect.bottom);
    if (dx || dy) {
      const view = viewport.getView();
      viewport.setView({ ...view, x: view.x + dx, y: view.y + dy });
    }
  }
  stage.addEventListener("focusin", event => reveal(event.target));

  // Keep the same point in view as the results dock opens or closes.
  let previousHeight = host.clientHeight;
  const resize = new ResizeObserver(() => {
    const height = host.clientHeight;
    if (!height) return;
    if (!initialFit && previousHeight && previousHeight !== height) {
      const view = viewport.getView();
      viewport.setView({ ...view, y: view.y + (height - previousHeight) / 2 });
    }
    previousHeight = height;
  });
  resize.observe(host);
  const keyboard = event => {
    if(event.key === "Escape" && connecting){event.preventDefault();connectionMode(false);return;}
    if (event.target === host && event.key.toLowerCase() === "f") { event.preventDefault(); fit(); }
  };
  host.addEventListener("keydown", keyboard);
  return { render, fit, update, updatePreview, select, syncBindings, rename,
    rebuildLinks() { links.rebuild(getDraft()); links.select(selection?.edge); },
    syncExposure(key, checked) {
      const view = fieldViews.get(key);
      if (view) {
        view.input.checked = checked;
        view.quick.hidden = connecting || !view.input.checked;
      }
      updatePreview();
    },
    focusSelection() {
      const target = selection?.edge
        ? edges.querySelector(`[data-edge-id="${CSS.escape(selection.edge)}"]`)
        : cardViews.get(selection?.node)?.card.querySelector(".sc-node-header");
      (target || host).focus({ preventScroll: true });
    },
    center(id) {
      const node = getDraft().nodes.find(node => node.id === id);
      if (node) viewport.setView({ zoom: 1, x: (host.clientWidth - WIDTH) / 2 - node.x, y: (host.clientHeight - height(node)) / 2 - node.y });
    },
    placeNode(node, source) {
      ensureLayout();
      const desired = { x: (source?.x ?? 0) + WIDTH + CARD_GAP, y: source?.y ?? 0 };
      Object.assign(node, openPosition(node, desired, getDraft().nodes));
    },
    startConnection:()=>connectionMode(true), highlightFilters(ids) {
      filterNodes=new Set(ids);
      for(const card of cards.children)card.classList.toggle("sc-filter-bound",filterNodes.has(card.dataset.nodeId));
    }, zoomBy: factor => viewport.zoomBy(viewport.getView().zoom * (factor - 1)),
    destroy() { resize.disconnect(); connect.onclick=null;connect.disabled=true;connect.setAttribute("aria-pressed","false");connect.title="Draw connection";connect.setAttribute("aria-label","Draw connection"); destroyed = true; cancelAnimationFrame(fitFrame); viewport.destroy(); host.removeEventListener("keydown", keyboard); stage.remove(); controls.remove(); } };
}
