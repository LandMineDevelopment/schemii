import assert from "node:assert/strict";
import { createSqlConsole } from "../src/schemii/schemii/web/assets/sql-console.js";

// Exercise the actual click, input, submit and stream handlers without an app instance.
export class Control extends EventTarget {
  children = [];
  style = {};
  dataset = {};
  classList = { add() {}, toggle() {} };
  value = "";
  textContent = "";
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  prepend(...nodes) { this.children.unshift(...nodes); }
  before(node) { this.previous = node; }
  closest() { return null; }
  contains(node) { return !!this.find(child => child === node); }
  querySelectorAll() { return []; }
  remove() { this.isConnected = false; }
  focus() { document.activeElement = this; }
  select() {}
  setSelectionRange() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.emit("close"); }
  reportValidity() { return true; }
  setAttribute(key, value) { this[key] = value; }
  removeAttribute(key) { delete this[key]; }
  emit(name) { this.dispatchEvent(new Event(name, { cancelable: true })); }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const match = child?.find?.(predicate);
      if (match) return match;
    }
  }
}

export function install(t, name, value) {
  const original = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { configurable: true, value });
  t.after(() => original ? Object.defineProperty(globalThis, name, original) : delete globalThis[name]);
}

export function controls(t) {
  const body = new Control();
  install(t, "Node", Control);
  install(t, "ResizeObserver", class { observe() {} disconnect() {} });
  install(t, "document", {
    body, createElement: tag => Object.assign(new Control(), { tag, content: { firstElementChild: new Control() } }),
    createTextNode: text => Object.assign(new Control(), { textContent: text }),
    createDocumentFragment: () => new Control(),
  });
  install(t, "requestAnimationFrame", callback => callback());
  return body;
}

export function library(t, api, optionsOverride = {}) {
  const body = controls(t);
  const bulk = new Control();
  document.getElementById = id => id === "bulk-jobs-tool" ? bulk : null;
  const events = new EventTarget();
  install(t, "addEventListener", events.addEventListener.bind(events));
  const workspace = { id: "work", database: "example", namespace: "main", connectionId: "db" };
  const saved = { id: "copy", name: "Draft only", sql: "SELECT 1", revision: 7 };
  const filter = new Control(), nameError = new Control(), notices = [];
  const options = {
    api: { listConsoleSavedQueries: async () => [saved], listConsoleHistory: async () => [], ...api },
    getWorkspace: () => workspace, showToast: message => notices.push(message), onError: assert.fail,
    draft: new Control(), runButton: new Control(), cancelButton: new Control(),
    editorStatus: new Control(), results: new Control(), queryTabs: new Control(),
    queryDrawer: new Control(), queryDrawerClose: new Control(), queryDrawerToggle: new Control(),
    savedQueries: new Control(), queryHistory: new Control(), saveQueryButton: new Control(),
    saveDialog: new Control(), saveForm: new Control(), saveName: new Control(), ...optionsOverride,
  };
  options.queryDrawer.querySelector = () => filter;
  options.saveForm.querySelector = () => nameError;
  const editor = createSqlConsole(options);
  editor.syncWorkspace(workspace);
  editor.setDraft(saved.sql);
  const remove = () => options.savedQueries.find(node => node.dataset.uiIcon === "delete");
  return { ...options, events, bulk, nameError, notices, workspace, editor, remove, modal: () => body.children.at(-1) };
}
