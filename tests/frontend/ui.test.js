import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  closeDetailsMenus,
  createDialogFocusController,
  createStatePanel,
  DockPane,
  ICONS,
  installDetailsMenu,
  installOverflowDisclosure,
  installVisualViewportSizing,
  initializeUi,
  isOverflowingText,
  renderStatePanel,
  setControlLoading,
  hydrateIconControls,
} from "../../src/schemii/common/web/assets/ui.js";

class ClassList {
  constructor() { this.values = new Set(); }
  add(...names) { names.forEach(name => this.values.add(name)); }
  remove(...names) { names.forEach(name => this.values.delete(name)); }
  contains(name) { return this.values.has(name); }
  toggle(name, force) {
    const present = force === undefined ? !this.values.has(name) : Boolean(force);
    if (present) this.values.add(name);
    else this.values.delete(name);
    return present;
  }
}

class Target {
  constructor(documentRef) {
    this.ownerDocument = documentRef;
    this.listeners = new Map();
    this.attributes = new Map();
    this.classList = new ClassList();
    this.dataset = {};
    this.disabled = false;
    this.hidden = false;
    this.inert = false;
    this.children = new Set();
    this.focused = false;
  }

  addEventListener(type, callback) {
    const callbacks = this.listeners.get(type) || new Set();
    callbacks.add(callback);
    this.listeners.set(type, callbacks);
  }

  removeEventListener(type, callback) { this.listeners.get(type)?.delete(callback); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  removeAttribute(name) { this.attributes.delete(name); }
  contains(target) { return target === this || this.children.has(target); }
  closest() { return null; }
  focus() { this.focused = true; this.ownerDocument.activeElement = this; }
  blur() { this.ownerDocument.activeElement = null; }
  click() { for (const callback of this.listeners.get("click") || []) callback({ target: this }); }
  dispatch(type, event = {}) {
    for (const callback of this.listeners.get(type) || []) callback({ type, target: this, ...event });
  }
}

class ElementTarget extends Target {
  constructor(documentRef, tagName) {
    super(documentRef);
    this.tagName = tagName.toUpperCase();
    this.childNodes = [];
    this.textContent = "";
    this.style = {};
  }

  append(...children) { this.childNodes.push(...children); }
  replaceChildren(...children) { this.childNodes = [...children]; }
  getBoundingClientRect() { return { left: 0, right: 80, top: 0, bottom: 24, width: 80, height: 24 }; }
  remove() { this.removed = true; }
}

function uiDocument() {
  const documentRef = new Target(null);
  documentRef.ownerDocument = documentRef;
  documentRef.createElement = tagName => tagName === "template"
    ? new TemplateTarget(documentRef)
    : new ElementTarget(documentRef, tagName);
  return documentRef;
}

class TemplateTarget {
  constructor(documentRef) {
    this.content = { firstElementChild: null };
    this.documentRef = documentRef;
  }

  set innerHTML(_markup) {
    this.content.firstElementChild = new ElementTarget(this.documentRef, "svg");
  }
}

class DialogTarget extends Target {
  constructor(documentRef) {
    super(documentRef);
    this.open = false;
  }

  showModal() {
    this.open = true;
    this.ownerDocument.activeElement = this;
  }

  close() {
    this.open = false;
    this.dispatch("close");
  }

  contains(target) { return target === this || target.dialog === this; }
}

function dockFixture() {
  const documentRef = { activeElement: null };
  const container = new Target(documentRef);
  const pane = new Target(documentRef);
  const body = new Target(documentRef);
  const toggle = new Target(documentRef);
  const dismiss = new Target(documentRef);
  const external = new Target(documentRef);
  pane.children.add(body);
  const states = [];
  const dock = new DockPane({
    container,
    pane,
    body,
    toggle,
    dismiss,
    expandedLabel: "Minimize inspector",
    minimizedLabel: "Expand inspector",
    getRestoreFocusTarget: () => external,
    onStateChange: state => states.push(state),
  });
  return { body, container, dismiss, dock, documentRef, external, pane, states, toggle };
}

test("shared icon registry preserves the legacy visual vocabulary", () => {
  for (const name of ["close", "sql", "database", "edit", "earlier", "later", "copy", "link", "check", "duplicate", "delete", "add", "refresh", "calendar", "schemas", "search", "more", "assistant", "history", "settings", "new-chat", "key", "rows", "migration", "pin", "pin-filled", "explain", "analyze", "transactions", "copy-file"]) {
    assert.match(ICONS[name], /^<svg viewBox="0 0 20 20" aria-hidden="true">/);
  }
  assert.equal(Object.isFrozen(ICONS), true);
});

test("editable field edges and the active option marker have 3:1 contrast on adjacent surfaces", async () => {
  const stylesheet = path => readFile(new URL(`../../src/schemii/${path}.css`, import.meta.url), "utf8");
  const ui = await stylesheet("common/web/assets/ui");
  const palette = new Map([...ui.matchAll(/--([\w-]+):\s*#([\da-f]{6});/gi)].map(([, key, hex]) => [key, hex]));
  function luminance(token) {
    assert.ok(palette.has(token), `Unknown color --${token}`);
    const [r, g, b] = Array.from(Buffer.from(palette.get(token), "hex"), byte => {
      const channel = byte / 255;
      return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }
  function checkContrast(cue, surfaces) {
    for (const surface of surfaces) {
      const a = luminance(cue), b = luminance(surface);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      assert.ok(ratio >= 3, `${cue} on ${surface} has only ${ratio.toFixed(2)}:1 contrast`);
    }
  }

  // Check both sides of each boundary, including the darker fill inside a field.
  checkContrast("line-strong", ["bg", "canvas", "panel", "panel-2", "panel-3"]);
  checkContrast("faint", ["line", "bg", "canvas", "panel", "panel-2", "panel-3"]);
  const options = await stylesheet("common/web/assets/searchable-select");
  assert.match(options, /\.ui-searchable-select__option\.active\s*\{[^}]*box-shadow:\s*inset [^;]*var\(--faint\)/);
  const studio = await stylesheet("schemer/web/studio");
  const model = await stylesheet("schemoo/web/prototype");
  const editor = await stylesheet("schemii/web/assets/design-editors");
  const browser = await stylesheet("schemii/web/assets/workspace-browser");
  assert.match(browser, /\.search-field input\s*\{[^}]*border: 1px solid var\(--line-strong\)/);
  assert.match(browser, /\.table-search\s*\{[^}]*border: 1px solid var\(--line-strong\)/);
  assert.match(browser, /\.table-search:focus-within,\s*\.search-field input:focus-visible\s*\{[^}]*outline: 2px solid var\(--faint\)/);
  assert.match(studio, /input, select, textarea\s*\{[^}]*border: 1px solid var\(--line-strong\)/);
  assert.match(studio, /\.ui-searchable-select input\s*\{\s*width: 100%;\s*\}/);
  assert.match(model, /input, select\s*\{[^}]*border: 1px solid var\(--line-strong\)/);
  assert.doesNotMatch(model, /\.pane-body [^{]*input[^{]*\{[^}]*border-color: var\(--control-line\)/);
  assert.match(editor, /\.design-column-row\) :is\(input[^{]+\{[^}]*border: 1px solid var\(--line-strong\)/);
});

test("icon controls have a text fallback before hydration and inherit tooltip placement", async () => {
  const css = await readFile(new URL("../../src/schemii/common/web/assets/ui.css", import.meta.url), "utf8");
  const html = await readFile(new URL("../../src/schemii/schemii/web/index.html", import.meta.url), "utf8");
  assert.match(css, /\[data-ui-icon\]:not\(\.ui-icon-hydrated\)::before[^}]*content:\s*attr\(aria-label\)/);
  assert.match(html, /class="tool-rail"[^>]*data-ui-tooltip-placement="bottom"/);

  const documentRef = uiDocument();
  const group = { dataset: { uiTooltipPlacement: "bottom" } };
  const inherited = new ElementTarget(documentRef, "button");
  inherited.dataset.uiIcon = "refresh";
  inherited.setAttribute("aria-label", "Refresh catalog");
  inherited.closest = selector => selector === "[data-ui-tooltip-placement]" ? group : null;
  const explicit = new ElementTarget(documentRef, "button");
  explicit.dataset.uiIcon = "close";
  explicit.dataset.uiTooltipPlacement = "left";
  explicit.setAttribute("aria-label", "Close inspector");
  explicit.closest = selector => selector === "[data-ui-tooltip-placement]" ? group : null;
  const root = {
    querySelectorAll(selector) {
      if (selector === "[data-ui-icon]") return [inherited, explicit];
      return [];
    },
  };

  hydrateIconControls(root);

  assert.equal(inherited.dataset.uiTooltipPlacement, "bottom");
  assert.equal(explicit.dataset.uiTooltipPlacement, "left");
  assert.equal(inherited.classList.contains("ui-icon-hydrated"), true);
  assert.equal(inherited.childNodes[0].tagName, "SVG");
  assert.equal(inherited.getAttribute("aria-label"), "Refresh catalog");
});

test("modal focus returns through nested and programmatic close paths", () => {
  const documentRef = uiDocument();
  const originalTrigger = new Target(documentRef);
  const editorTrigger = new Target(documentRef);
  const editor = new DialogTarget(documentRef);
  const confirmation = new DialogTarget(documentRef);
  editorTrigger.dialog = editor;
  documentRef.querySelectorAll = () => [editor, confirmation].filter(dialog => dialog.open);
  const focus = createDialogFocusController(documentRef);

  originalTrigger.focus();
  focus.open(editor);
  editorTrigger.focus();
  focus.open(confirmation);
  confirmation.close();
  assert.equal(documentRef.activeElement, editorTrigger);

  editor.close();
  assert.equal(documentRef.activeElement, originalTrigger);
});

test("modal focus restoration skips an invoking control removed before close", () => {
  const documentRef = uiDocument();
  const trigger = new Target(documentRef);
  const dialog = new DialogTarget(documentRef);
  documentRef.querySelectorAll = () => dialog.open ? [dialog] : [];
  const focus = createDialogFocusController(documentRef);

  trigger.focus();
  focus.open(dialog);
  trigger.isConnected = false;
  dialog.close();

  assert.equal(dialog.focused, false);
  assert.equal(documentRef.activeElement, dialog);
});

test("overflow detection covers clipped inline and wrapped text", () => {
  assert.equal(isOverflowingText({ clientWidth: 100, scrollWidth: 101, clientHeight: 20, scrollHeight: 20 }), true);
  assert.equal(isOverflowingText({ clientWidth: 100, scrollWidth: 100, clientHeight: 20, scrollHeight: 21 }), true);
  assert.equal(isOverflowingText({ clientWidth: 100, scrollWidth: 100, clientHeight: 20, scrollHeight: 20 }), false);
  assert.equal(isOverflowingText(null), false);
});

test("overflow disclosures activate only for clipped content and toggle full details", async () => {
  const documentRef = { activeElement: null };
  documentRef.defaultView = { requestAnimationFrame: callback => callback() };
  const control = new Target(documentRef);
  const clipped = { clientWidth: 80, scrollWidth: 120, clientHeight: 20, scrollHeight: 20 };
  const visible = { clientWidth: 80, scrollWidth: 80, clientHeight: 20, scrollHeight: 20 };
  const disclosure = installOverflowDisclosure(control, {
    targets: [visible, clipped],
    label: "column mapping source to result",
  });
  await Promise.resolve();

  assert.equal(control.classList.contains("ui-overflow-disclosure"), true);
  assert.equal(control.getAttribute("aria-expanded"), "false");
  assert.equal(control.getAttribute("role"), "button");
  assert.equal(control.getAttribute("aria-label"), "Expand column mapping source to result");
  assert.equal(control.tabIndex, 0);

  let keyboardDefaultPrevented = false;
  for (const callback of control.listeners.get("keydown")) {
    callback({ key: "Enter", preventDefault() { keyboardDefaultPrevented = true; } });
  }
  assert.equal(keyboardDefaultPrevented, true);
  assert.equal(disclosure.expanded, true);
  assert.equal(control.classList.contains("ui-overflow-disclosure-expanded"), true);
  assert.equal(control.getAttribute("aria-expanded"), "true");
  assert.equal(control.getAttribute("aria-label"), "Collapse column mapping source to result");

  for (const callback of control.listeners.get("keydown")) {
    callback({ key: " ", preventDefault() {} });
  }
  clipped.scrollWidth = 80;
  disclosure.measure();
  assert.equal(control.classList.contains("ui-overflow-disclosure"), false);
  assert.equal(control.getAttribute("aria-expanded"), null);
  assert.equal(control.getAttribute("aria-label"), null);
  assert.equal(control.getAttribute("tabindex"), null);
  assert.equal(control.getAttribute("role"), null);
  disclosure.destroy();
});

test("dialog viewport sizing follows the actually visible mobile viewport", () => {
  const listeners = new Map();
  const visualListeners = new Map();
  const values = new Map();
  const windowRef = {
    innerHeight: 800,
    addEventListener(type, callback) { listeners.set(type, callback); },
    removeEventListener(type) { listeners.delete(type); },
    visualViewport: {
      height: 620,
      offsetTop: 18,
      addEventListener(type, callback) { visualListeners.set(type, callback); },
      removeEventListener(type) { visualListeners.delete(type); },
    },
  };
  const documentRef = {
    defaultView: windowRef,
    documentElement: {
      style: {
        setProperty(name, value) { values.set(name, value); },
        removeProperty(name) { values.delete(name); },
      },
    },
  };

  const sizing = installVisualViewportSizing(documentRef);
  assert.equal(values.get("--ui-visual-viewport-height"), "620px");
  assert.equal(values.get("--ui-visual-viewport-center-y"), "328px");
  assert.equal(values.get("--ui-visual-viewport-bottom"), "162px");

  windowRef.visualViewport.height = 540;
  windowRef.visualViewport.offsetTop = 30;
  visualListeners.get("resize")();
  assert.equal(values.get("--ui-visual-viewport-height"), "540px");
  assert.equal(values.get("--ui-visual-viewport-center-y"), "300px");
  assert.equal(values.get("--ui-visual-viewport-bottom"), "230px");

  sizing.destroy();
  assert.equal(values.size, 0);
  assert.equal(listeners.size, 0);
  assert.equal(visualListeners.size, 0);
});

test("shared state panels own stable mark and variant markup", () => {
  const documentRef = uiDocument();
  const action = documentRef.createElement("button");
  const panel = createStatePanel({
    mark: "…",
    title: "Loading catalog",
    message: "Reading the active PostgreSQL catalog.",
    variant: "loading",
    surface: true,
    className: "catalog-state-card",
    action,
  }, documentRef);

  assert.equal(panel.classList.contains("ui-state"), true);
  assert.equal(panel.classList.contains("surface"), true);
  assert.equal(panel.classList.contains("loading"), true);
  assert.equal(panel.childNodes[0].classList.contains("ui-state__mark"), true);
  assert.equal(panel.childNodes[0].getAttribute("aria-hidden"), "true");
  assert.equal(panel.childNodes[1].textContent, "Loading catalog");
  assert.equal(panel.childNodes.at(-1), action);

  renderStatePanel(panel, {
    mark: "!",
    title: "Catalog unavailable",
    message: "The live request failed.",
    variant: "error",
  });
  assert.equal(panel.classList.contains("loading"), false);
  assert.equal(panel.classList.contains("error"), true);
  assert.equal(panel.childNodes[0].textContent, "!");
  assert.equal(panel.childNodes.length, 3);
});

test("shared menu lifecycle closes siblings and restores focus from hidden content", async () => {
  const documentRef = uiDocument();
  const first = new Target(documentRef);
  const second = new Target(documentRef);
  const summary = new Target(documentRef);
  const action = new Target(documentRef);
  first.children.add(summary);
  first.children.add(action);
  first.querySelector = selector => selector === "summary" ? summary : null;
  action.closest = () => action;
  first.setAttribute("open", "");
  second.setAttribute("open", "");
  first.open = true;
  second.open = true;
  documentRef.querySelectorAll = () => [first, second].filter(menu => menu.getAttribute("open") !== null);

  closeDetailsMenus(documentRef, { except: first });
  assert.equal(first.getAttribute("open"), "");
  assert.equal(second.getAttribute("open"), null);

  second.setAttribute("open", "");
  const removeFirstAttribute = first.removeAttribute.bind(first);
  first.removeAttribute = name => {
    removeFirstAttribute(name);
    if (name === "open" && first.contains(documentRef.activeElement)) documentRef.activeElement = documentRef;
  };
  const controller = installDetailsMenu(first);
  assert.equal(installDetailsMenu(first), controller);
  for (const callback of first.listeners.get("toggle")) callback({ target: first });
  assert.equal(second.getAttribute("open"), null);
  first.querySelectorAll = () => [action];
  action.getClientRects = () => [{}];
  documentRef.dispatch("keydown", { key: "ArrowDown", target: summary, preventDefault() {} });
  assert.equal(documentRef.activeElement, action);
  first.dispatch("click", { target: action, defaultPrevented: true });
  assert.equal(first.getAttribute("open"), "");
  for (const callback of first.listeners.get("click")) callback({ target: action });
  await Promise.resolve();
  assert.equal(summary.focused, true);
  controller.destroy();
  assert.equal(documentRef.listeners.get("keydown").size, 0);
});

test("dock panes expose expanded and minimized state without discarding content", () => {
  const { body, container, dock, pane, toggle } = dockFixture();

  assert.equal(container.dataset.rightPaneState, "expanded");
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  assert.equal(body.inert, false);

  toggle.click();
  assert.equal(dock.state, "minimized");
  assert.equal(pane.dataset.uiDockState, "minimized");
  assert.equal(toggle.getAttribute("aria-label"), "Expand inspector");
  assert.equal(body.getAttribute("aria-hidden"), "true");
  assert.equal(body.inert, true);

  toggle.click();
  assert.equal(dock.state, "expanded");
  assert.equal(body.inert, false);
});

test("dock panes can delegate header gestures without duplicating dock state", () => {
  const documentRef = { activeElement: null };
  const container = new Target(documentRef);
  const pane = new Target(documentRef);
  const body = new Target(documentRef);
  const toggle = new Target(documentRef);
  pane.children.add(body);
  let requested = 0;
  const dock = new DockPane({
    container,
    pane,
    body,
    toggle,
    onToggleRequest: controller => {
      requested += 1;
      assert.equal(controller.state, "expanded");
    },
  });

  toggle.click();

  assert.equal(requested, 1);
  assert.equal(dock.state, "expanded");
  assert.equal(body.inert, false);
});

test("dismissed panes restore external focus and reopen on selection", () => {
  const { container, dismiss, dock, documentRef, external, pane } = dockFixture();
  pane.children.add(dismiss);
  documentRef.activeElement = dismiss;

  dismiss.click();

  assert.equal(container.dataset.rightPaneState, "dismissed");
  assert.equal(external.focused, true);
  dock.reveal();
  assert.equal(dock.state, "expanded");
  assert.equal(container.dataset.rightPaneState, "expanded");
});

test("unavailable panes are removed from layout and reset for the next selection", () => {
  const { body, container, dock, pane } = dockFixture();
  dock.minimize();
  dock.setAvailable(false, { reset: true });

  assert.equal(container.dataset.rightPaneState, "unavailable");
  assert.equal(pane.hidden, true);
  assert.equal(body.inert, true);

  dock.reveal();
  assert.equal(pane.hidden, false);
  assert.equal(dock.state, "expanded");
});

test("unavailable panes do not move focus into controls they are about to hide", () => {
  const { dismiss, dock, documentRef, pane, toggle } = dockFixture();
  pane.children.add(dismiss);
  documentRef.activeElement = dismiss;
  dock.getRestoreFocusTarget = () => null;

  dock.setAvailable(false);

  assert.equal(documentRef.activeElement, null);
  assert.equal(toggle.focused, false);
});

test("loading controls restore their prior disabled and accessible state", () => {
  const documentRef = { activeElement: null };
  const control = new Target(documentRef);
  control.setAttribute("aria-label", "Refresh");
  control.dataset.uiTooltip = "Refresh contract";
  control.focus();

  setControlLoading(control, true, { loadingLabel: "Refreshing contract" });
  assert.equal(control.disabled, false);
  assert.equal(control.getAttribute("aria-disabled"), "true");
  assert.equal(control.getAttribute("aria-busy"), "true");
  assert.equal(control.getAttribute("aria-label"), "Refreshing contract");
  assert.equal(control.classList.contains("ui-control-loading"), true);
  assert.equal(documentRef.activeElement, control);

  setControlLoading(control, false);
  assert.equal(control.disabled, false);
  assert.equal(control.getAttribute("aria-disabled"), null);
  assert.equal(control.getAttribute("aria-label"), "Refresh");
  assert.equal(control.dataset.uiTooltip, "Refresh contract");
  assert.equal(control.classList.contains("ui-control-loading"), false);
});

test("activating an icon control immediately dismisses and suppresses its tooltip", () => {
  const documentRef = uiDocument();
  documentRef.body = documentRef.createElement("body");
  documentRef.documentElement = {
    style: { setProperty() {}, removeProperty() {} },
  };
  documentRef.querySelectorAll = () => [];
  documentRef.defaultView = {
    innerWidth: 400,
    innerHeight: 800,
    requestAnimationFrame: callback => callback(),
    addEventListener() {},
    removeEventListener() {},
  };
  const undo = new Target(documentRef);
  undo.dataset.uiTooltip = "Undo: change column type";
  undo.getBoundingClientRect = () => ({ left: 100, right: 140, top: 700, bottom: 740, width: 40, height: 40 });
  undo.closest = selector => selector.includes("data-ui-tooltip") ? undo : null;
  const ui = initializeUi(documentRef);
  const tooltip = documentRef.body.childNodes[0];

  for (const callback of documentRef.listeners.get("pointerover")) callback({ target: undo });
  assert.equal(tooltip.hidden, false);
  for (const callback of documentRef.listeners.get("pointerdown")) callback({ target: undo });
  assert.equal(tooltip.hidden, true);
  for (const callback of documentRef.listeners.get("focusin")) callback({ target: undo });
  assert.equal(tooltip.hidden, true);

  for (const callback of documentRef.listeners.get("pointerout")) callback({ target: undo, relatedTarget: null });
  for (const callback of documentRef.listeners.get("pointerover")) callback({ target: undo });
  assert.equal(tooltip.hidden, false);
  ui.destroy();
});
