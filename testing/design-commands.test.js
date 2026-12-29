import assert from "node:assert/strict";
import { test } from "node:test";
import { createDesignCommands } from "../src/schemii/schemii/web/assets/design-commands.js";
import { createDesignImpactController } from "../src/schemii/schemii/web/assets/workspace-impact.js";
import { createWorkspaceOperationController } from "../src/schemii/schemii/web/assets/request-coordinator.js";

function editor({ syncTableRevision = () => {} } = {}) {
  const state = {
    activeWorkspace: { id: "one" }, selectedTableId: "t", activeLayer: "tables",
    design: { workspaceId: "one", revision: 7, content: { tables: [{ id: "t", name: "orders" }] } },
    designHistory: { undo: { title: "Rename", crossesBaseline: true, delta: [{ path: ["tables"] }] } },
  };
  const preview = { designRevision: 7, reviewDigest: "review", baseline: { id: "base", revision: 2, label: "saved" },
    summary: { changeCount: 1, changes: [{ operation: "rename", kind: "table", name: "orders" }] } };
  const writes = [], errors = [], confirmations = [];
  const operation = createWorkspaceOperationController();
  const write = (workspace, body) => {
    writes.push({ workspace, body });
    return { design: { revision: 8, content: { tables: [] } }, history: {} };
  };
  const hooks = {
    state,
    api: { previewDesignBaselineReset: () => preview, resetDesignToBaseline: write, undoDesign: write,
      replaceDesign(workspaceId, body) {
        writes.push({ workspace: workspaceId, body });
        return { workspaceId, revision: 8, fingerprint: "edited", content: body.content };
      },
      getDesignDeletionImpact: () => ({ designRevision: 7, target: { objectId: "t", name: "orders", kind: "table" } }) },
    workspaceLayout: { restore: () => [], flush: () => true },
    changes: { clear() {}, show() {}, prepare: () => ({ finish() {}, restore() {} }) },
    beginWorkspaceMutation: operation.beginMutation, syncTableRevision,
    commitWorkspaceState: patch => Object.assign(state, patch),
    askConfirmation: options => confirmations.push(options.callback),
    errorToast: error => errors.push(error), hasTableDraft: () => false,
    setLayer() {}, cancelAuthoring() {}, updateHeader() {}, showToast() {},
  };
  const commands = createDesignCommands(hooks);
  const impact = createDesignImpactController({
    ...hooks, ...commands, elements: { dependencyImpactDialog: new EventTarget() },
  });
  return { state, hooks, operation, commands, impact, writes, confirmations, errors };
}

for (const key of ["reset", "undo", "delete"]) {
  test(`${key} requires consent for the originating workspace, including when the revision matches`, async () => {
    const { state, commands, impact, confirmations, writes, errors } = editor();
    if (key === "reset") await commands.reset();
    if (key === "undo") await commands.move("undo");
    if (key === "delete") await impact.requestDesignObjectDeletion("t");
    assert.equal(confirmations.length, 1);
    assert.equal(writes.length, 0);
    state.activeWorkspace = { id: "other" };
    await confirmations[0]();
    assert.deepEqual({ writes, errors }, { writes: [], errors: [] });
  });
}

test("a reviewed reset submits exact baseline evidence and installs its confirmed snapshot", async () => {
  const { state, commands, confirmations, writes } = editor();
  await commands.reset();
  await confirmations[0]();
  assert.deepEqual(writes, [{ workspace: "one", body: {
    expectedDesignRevision: 7, baselineId: "base", baselineRevision: 2, reviewDigest: "review",
  } }]);
  assert.equal(state.design.revision, 8);
});

test("flushing the layout cannot retarget an edit to a newer design", async () => {
  const { state, hooks, commands, writes } = editor();
  hooks.workspaceLayout.flush = () => { state.design = { ...state.design, revision: 8 }; return true; };
  await assert.rejects(commands.replaceActiveDesign({ tables: [] }), /design changed/);
  assert.deepEqual(writes, []);
});

for (const committed of [false, true]) {
  test(committed ? "a failed redraw cannot roll back a confirmed undo" : "undo refusal restores the previous selection", async () => {
    const { state, hooks, commands, operation, confirmations, errors } = editor({
      syncTableRevision() { throw new Error("display interrupted"); },
    });
    hooks.changes.preview = () => {
      state.design = { ...state.design, content: { tables: [] } };
      state.selectedTableId = null;
      return {};
    };
    if (!committed) hooks.api.undoDesign = () => { throw new Error("undo refused"); };
    await commands.move("undo");
    await confirmations[0]();
    assert.equal(errors[0].message, committed ? "display interrupted" : "undo refused");
    assert.equal(state.design.revision, committed ? 8 : 7);
    assert.equal(state.selectedTableId, committed ? null : "t");
    assert.equal(operation.isMutating(), false);
    assert.equal(state.historySubmitting, false);
  });
}

test("a superseded reveal releases its transition without applying a late snapshot", async () => {
  const { state, hooks, commands, operation, confirmations } = editor();
  let restored = false;
  hooks.changes.prepare = () => {
    operation.invalidate();
    return { restore() { restored = true; } };
  };
  await commands.reset();
  await confirmations[0]();
  assert.equal(restored, true);
  assert.equal(state.design.revision, 7);
  assert.equal(operation.isMutating(), false);
});

for (const confirmed of [false, true]) {
  test(confirmed ? "a confirmed table snapshot releases the draft" : "an unavailable snapshot preserves the draft", async () => {
    const { state, hooks, commands, writes } = editor();
    const table = { id: "t", name: "sales" };
    let released = false;
    hooks.api.getDesignSnapshot = () => {
      if (!confirmed) throw new Error("offline");
      return { design: { workspaceId: "one", revision: 8, fingerprint: "edited", content: { tables: [table] } }, history: {} };
    };
    const save = commands.saveTable(table, () => { released = true; });
    if (confirmed) await save;
    else await assert.rejects(save, /offline/);
    assert.equal(released, confirmed);
    assert.equal(state.design.revision, confirmed ? 8 : 7);
    assert.equal(writes[0].body.expectedDesignRevision, 7);
    assert.deepEqual(writes[0].body.content.tables, [table]);
  });
}

test("only the acknowledged workspace and content can release a draft, even at the same revision", async () => {
  for (const mismatch of [{ workspaceId: "other" }, { fingerprint: "unrelated" }, { revision: 9 }]) {
    const { state, hooks, commands } = editor();
    const original = state.design;
    hooks.api.getDesignSnapshot = () => ({ design: { ...original, revision: 8, fingerprint: "edited", ...mismatch } });
    await assert.rejects(commands.saveTable({ id: "t", name: "sales" }, assert.fail), { code: "design_conflict" });
    assert.equal(state.design, original);
  }
});

test("a late save cannot resume after switching workspaces during its snapshot read", async () => {
  const { state, hooks, commands } = editor();
  hooks.api.getDesignSnapshot = () => {
    state.activeWorkspace = { id: "other" };
    return { design: { ...state.design, revision: 8, fingerprint: "edited" } };
  };
  assert.equal(await commands.saveTable({ id: "t", name: "sales" }, assert.fail), null);
});

test("a normalized no-op can acknowledge the original revision", async () => {
  const { state, hooks, commands } = editor();
  const saved = { ...state.design, fingerprint: "unchanged" };
  hooks.api.replaceDesign = () => saved;
  hooks.api.getDesignSnapshot = () => ({ design: structuredClone(saved) });
  const result = await commands.saveTable(saved.content.tables[0]);
  assert.equal(result.revision, 7);
  assert.equal(result, state.design);
});

test("a broken layout in a confirmed snapshot cannot release the draft", async () => {
  const { state, hooks, commands } = editor();
  hooks.api.getDesignSnapshot = () => ({ design: { ...state.design, revision: 8, fingerprint: "edited" } });
  hooks.workspaceLayout.restore = () => { throw new Error("Missing layout"); };
  await assert.rejects(commands.saveTable({ id: "t", name: "sales" }, assert.fail), /Missing layout/);
  assert.equal(state.design.revision, 7);
});
