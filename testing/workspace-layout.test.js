import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "#common/http.js";
import { createWorkspaceLayout } from "../src/schemii/schemii/web/assets/workspace-layout.js";

const view = { objectId: "view", layer: "views", x: 1, y: 2 };
const design = { revision: 3, content: { tables: [{ id: "t", name: "orders" }] } };

function editor(replaceDesignLayout, options = {}) {
  const state = {
    activeWorkspace: { id: "ws" }, design, catalog: { source: "design" },
    designLayout: { revision: 4, content: { objects: [view] } },
  };
  const card = { name: "orders", x: 100, y: 200 };
  const layout = createWorkspaceLayout({
    state, api: { replaceDesignLayout }, getPositions: () => [card],
    commitWorkspaceState(patch) { Object.assign(state, patch); },
    onChange() {}, showToast() {}, ...options,
  });
  return { state, card, layout };
}

test("navigation waits for every drag and writes the next positions against the acknowledged revision", async () => {
  const writes = [];
  const { state, card, layout } = editor((id, body) => new Promise(resolve => {
    writes.push({ id, ...body, resolve });
  }));
  layout.changed();
  const saved = layout.flush("other");
  card.x = 321;
  layout.changed();
  const concurrent = layout.flush("other");
  assert.equal(writes.length, 1);
  writes[0].resolve({ revision: 5, content: writes[0].content });
  await Promise.resolve();
  assert.deepEqual(writes.map(w => [w.id, w.expectedDesignRevision, w.expectedLayoutRevision, w.content.objects[1].x]),
    [["ws", 3, 4, 100], ["ws", 3, 5, 321]]);
  writes[1].resolve({ revision: 6, content: writes[1].content });
  assert.deepEqual(await Promise.all([saved, concurrent]), [true, true]);
  assert.deepEqual(state.designLayout.content.objects[0], view);
  assert.equal(layout.hasDraft(), false);
});

test("a failed save keeps the draft until an explicit retry succeeds", async () => {
  let offline = true;
  const { layout } = editor(async (_, { content }) => {
    if (offline) throw new Error("disconnected");
    return { revision: 5, content };
  });
  layout.changed();
  assert.equal(await layout.flush(), false);
  assert.equal(layout.status.layoutError.message, "disconnected");
  offline = false;
  assert.ok(await layout.save());
  assert.equal(layout.hasDraft(), false);
});

test("reloading the same workspace retains only matching IDs and ignores a late save", async () => {
  let finish;
  const { layout, state } = editor(() => new Promise(resolve => { finish = resolve; }), {
    askConfirmation: ({ onCancel }) => onCancel(),
  });
  const stale = layout.saveNow();
  layout.reset({ preserve: true });
  state.design = null;
  layout.reset({ preserve: true });
  assert.equal(await layout.flush("other"), false);
  assert.equal(await layout.flush("ws"), true);
  const renamed = { ...design, content: { tables: [{ id: "t", name: "renamed" }] } };
  assert.deepEqual(layout.restore(renamed, state.designLayout), [{ name: "renamed", x: 100, y: 200 }]);
  finish({ revision: 5 });
  assert.equal(await stale, false);
  assert.equal(state.designLayout.revision, 4);
  assert.equal(layout.conflict.kind, "review");
  assert.deepEqual(layout.restore(renamed, state.designLayout, { discardPositions: true }), []);
  assert.equal(layout.hasDraft(), false);
});

for (const code of ["design_layout_conflict", "workspace_conflict", "connection_conflict"]) {
  test(`${code} blocks navigation and only a connection review can keep positions`, async () => {
    let writes = 0, loads = 0;
    const { layout } = editor(async (_, { content }) => {
      if (!writes++) throw new ApiError("changed", { status: 409, code });
      return { revision: 5, content };
    }, { loadConnections() { loads++; } });
    layout.changed();
    assert.equal(await layout.flush(), false);
    assert.equal(await layout.flush(), false);
    assert.equal(writes, 1);
    assert.equal(layout.status.layoutConflict, true);
    await layout.apply();
    const review = code === "connection_conflict";
    assert.equal(loads, Number(review));
    assert.equal(writes, review ? 2 : 1);
    assert.equal(layout.hasDraft(), !review);
  });
}
