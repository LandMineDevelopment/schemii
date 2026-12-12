import assert from "node:assert/strict";
import test from "node:test";

import {
  clearAppliedMigrationReview,
  createMigrationReviewController,
  migrationCanApply,
  migrationConflictsResolved,
  migrationExecutionNeedsPolling,
  migrationExecutionNeedsReconciliation,
  migrationStepRisk,
  migrationWorkspaceEligible,
  retainedConversionChoices,
  hasUnreviewedConversions,
} from "../../src/schemii/schemii/web/assets/migration-review.js";

const workspace = {
  id: "ws_demo",
  connectionId: "pg_demo",
  database: "demo",
  namespace: "public",
};
const design = { revision: 4 };

test("migration review is available only for database-backed designs", () => {
  assert.equal(migrationWorkspaceEligible(workspace, design), true);
  assert.equal(migrationWorkspaceEligible({ ...workspace, connectionId: null }, design), false);
  assert.equal(migrationWorkspaceEligible(workspace, null), false);
});

test("migration steps expose their strongest operational risk", () => {
  assert.equal(migrationStepRisk({ destructive: true, dataMovement: true, requiresLock: true }), "destructive");
  assert.equal(migrationStepRisk({ destructive: false, dataMovement: true, requiresLock: true }), "data");
  assert.equal(migrationStepRisk({ destructive: false, dataMovement: false, requiresLock: true }), "lock");
  assert.equal(migrationStepRisk({ destructive: false, dataMovement: false, requiresLock: false }), "standard");
});

test("every server conflict requires one allowed explicit resolution", () => {
  const plan = {
    conflicts: [
      { id: "one", allowedResolutions: ["pull_live", "keep_design"] },
      { id: "two", allowedResolutions: ["pull_live"] },
    ],
  };
  const resolutions = new Map([["one", "keep_design"]]);
  assert.equal(migrationConflictsResolved(plan, resolutions), false);
  resolutions.set("two", "keep_design");
  assert.equal(migrationConflictsResolved(plan, resolutions), false);
  resolutions.set("two", "pull_live");
  assert.equal(migrationConflictsResolved(plan, resolutions), true);
});

test("apply remains gated by plan authority and required acknowledgements", () => {
  const plan = {
    status: "reviewable",
    applyCapable: true,
    destructive: true,
    requiresExternalChangeAcknowledgement: true,
    steps: [{ index: 1 }],
  };
  const candidate = {
    plan,
    execution: null,
    busy: false,
    allowDestructive: false,
    confirmExternalChanges: false,
  };
  assert.equal(migrationCanApply(candidate), false);
  assert.equal(migrationCanApply({ ...candidate, allowDestructive: true }), false);
  assert.equal(migrationCanApply({ ...candidate, allowDestructive: true, confirmExternalChanges: true }), true);
  assert.equal(migrationCanApply({ ...candidate, allowDestructive: true, confirmExternalChanges: true, unreviewedConversions: true }), false);
  assert.equal(migrationCanApply({ ...candidate, allowDestructive: true, confirmExternalChanges: true, execution: { status: "failed" } }), true);
  assert.equal(migrationCanApply({ ...candidate, allowDestructive: true, confirmExternalChanges: true, execution: { status: "applying" } }), false);
  assert.equal(migrationCanApply({ ...candidate, allowDestructive: true, confirmExternalChanges: true, execution: { status: "reconciliation_required" } }), false);
});

test("execution state distinguishes polling from explicit reconciliation", () => {
  assert.equal(migrationExecutionNeedsPolling({ status: "reserved" }), true);
  assert.equal(migrationExecutionNeedsPolling({ status: "applying" }), true);
  assert.equal(migrationExecutionNeedsPolling({ status: "failed" }), false);
  assert.equal(migrationExecutionNeedsReconciliation({ status: "uncertain" }), true);
  assert.equal(migrationExecutionNeedsReconciliation({ status: "reconciliation_required" }), true);
  assert.equal(migrationExecutionNeedsReconciliation({ status: "succeeded" }), false);
  const plan = { status: "reviewable", applyCapable: true, steps: [{}] };
  for (const syncStatus of [null, "pending", "failed", "succeeded", "conflict"]) {
    const execution = { status: "succeeded", commitOutcome: "committed", syncStatus };
    const blocked = syncStatus === "pending" || syncStatus === "failed";
    assert.equal(migrationCanApply({ plan, execution }), !blocked);
    assert.equal(migrationExecutionNeedsReconciliation(execution), blocked);
    assert.equal(migrationCanApply({ plan, execution: { ...execution, commitOutcome: null } }), true);
  }
});

test("successful execution clears choices that belong to the applied plan", () => {
  const state = {
    plan: { id: "applied" },
    rebuildTableIds: new Set(["table_applied"]),
    columnTypeConversions: new Map([["column", { strategy: "strict" }]]),
    conversionDrafts: new Map([["column", "value::integer"]]),
    allowDestructive: true,
    confirmExternalChanges: true,
    resolutions: new Map([["conflict", "keep_design"]]),
  };

  clearAppliedMigrationReview(state);

  assert.equal(state.plan, null);
  assert.equal(state.rebuildTableIds, null);
  assert.equal(state.columnTypeConversions.size, 0);
  assert.equal(state.conversionDrafts.size, 0);
  assert.equal(state.allowDestructive, false);
  assert.equal(state.confirmExternalChanges, false);
  assert.equal(state.resolutions.size, 0);
});

test("conversion acceptance follows stable column IDs and expires when a change disappears", () => {
  const choices = new Map([
    ["retained", { columnId: "retained", strategy: "custom", expression: "renamed::integer" }],
    ["reverted", { columnId: "reverted", strategy: "strict" }],
  ]);
  const retained = retainedConversionChoices([{ columnId: "retained", columnName: "renamed" }], choices);
  assert.deepEqual([...retained.keys()], ["retained"]);
  assert.equal(retained.get("retained").expression, "renamed::integer");
  assert.equal(retainedConversionChoices([], choices).size, 0);
});

test("editing a custom expression requires a new review before apply", () => {
  const choices = new Map([["column", { strategy: "custom", expression: "value::integer" }]]);
  assert.equal(hasUnreviewedConversions(choices, new Map()), false);
  assert.equal(hasUnreviewedConversions(choices, new Map([["column", " value::integer "]])), false);
  assert.equal(hasUnreviewedConversions(choices, new Map([["column", "round(value)::integer"]])), true);
  assert.equal(hasUnreviewedConversions(new Map(), new Map([["column", "value::integer"]])), true);
});

// Run the controller's real input and retry handlers without a browser or target.
function reviewFixture(t, api, callbacks = {}) {
  class Control extends EventTarget {
    children = [];
    classList = { add() {} };
    dataset = {};
    constructor(tag) {
      super();
      this.tag = tag;
      if (tag === "template") this.content = { firstElementChild: new Control("svg") };
    }
    showModal() { this.open = true; }
    setAttribute() {}
    cloneNode() { return new Control(this.tag); }
    append(...nodes) { this.children.push(...nodes); }
    prepend(node) { node.parentElement = this; this.children.unshift(node); }
    remove() { this.parentElement.children = this.parentElement.children.filter(node => node !== this); }
    replaceChildren(...nodes) { this.children = nodes; }
    querySelectorAll(tag) {
      return this.children.flatMap(node => [
        ...(node.tag === tag ? [node] : []), ...node.querySelectorAll(tag),
      ]);
    }
    click() { this.dispatchEvent(new Event("click")); }
  }
  const document = {
    createElement: tag => new Control(tag),
    createDocumentFragment: () => new Control("fragment"),
  };
  for (const [key, value] of Object.entries({ Node: Control, document })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    globalThis[key] = value;
    t.after(() => {
      if (original) Object.defineProperty(globalThis, key, original);
      else delete globalThis[key];
    });
  }
  const elements = Object.fromEntries(
    ["body", "dialog", "status", "apply", "refresh", "resolve", "rebuildHelp"].map(key => [key, new Control(key)]),
  );
  elements.rebuildHelp.parentElement = new Control("shell");
  const controller = createMigrationReviewController({
    api, elements, getContext: () => ({ workspace, design }), notify() {}, ...callbacks,
  });
  t.after(controller.close);
  const click = async (root, label) => {
    root.querySelectorAll("button").find(button => button.textContent === label).click();
    await new Promise(resolve => setImmediate(resolve));
  };
  return { controller, ...elements, click };
}

test("retry after a stale conversion rediscovers candidates and preserves only unchanged drafts", async t => {
  const requests = [];
  const column = id => ({
    columnId: id, tableId: "t", tableName: "events", columnName: id,
    sourceType: "text", targetType: "integer", defaultExpression: id + "::integer",
  });
  const original = ["removed", "unchanged", "renamed", "retyped", "moved", "ambiguous"].map(column);
  const fresh = [
    column("unchanged"), { ...column("renamed"), columnName: "new_name" },
    { ...column("retyped"), targetType: "bigint" }, { ...column("moved"), tableId: "other" },
    column("ambiguous"), column("ambiguous"),
  ];
  const { controller, body, status, apply, click } = reviewFixture(t, {
    listMigrationExecutions: async () => [],
    async createMigrationPlan(_id, request) {
      requests.push(request.columnTypeConversions);
      if (requests.length === 2) throw Object.assign(new Error(), { code: "column_conversion_changed" });
      return {
        status: "blocked", steps: [], columnOrderRebuilds: [], conflicts: [], externalChanges: [],
        columnTypeConversions: requests.length === 1 ? original : fresh,
      };
    },
  });
  await controller.open();
  body.querySelectorAll("textarea").forEach((field, index) => {
    field.value = "  " + original[index].columnName + "::int  ";
    field.dispatchEvent(new Event("input"));
  });
  await click(body, "Review custom conversion");
  assert.equal(apply.disabled, true);
  await click(status, "Try again");
  assert.deepEqual(requests, [[], [{ columnId: "removed", strategy: "custom", expression: "removed::int" }], []]);
  assert.deepEqual(body.querySelectorAll("textarea").map(field => field.value), [
    "  unchanged::int  ", ...fresh.slice(1).map(item => item.defaultExpression),
  ]);
  assert.equal(apply.disabled, true);
  await click(body, "Review custom conversion");
  assert.deepEqual(requests[3], [{ columnId: "unchanged", strategy: "custom", expression: "unchanged::int" }]);
});

test("retry checks a newly active execution before planning and leaves reconciliation explicit", async t => {
  let lookups = 0;
  let plans = 0;
  let reconciliations = 0;
  const { controller, status, apply, refresh, click } = reviewFixture(t, {
    async listMigrationExecutions() {
      return ++lookups === 1 ? [] : [{ id: "active", status: "uncertain", completedStepCount: 1 }];
    },
    async createMigrationPlan() {
      plans++;
      throw Object.assign(new Error(), { code: "migration_execution_active" });
    },
    async reconcileMigrationExecution() { reconciliations++; },
  });
  await controller.open();
  assert.equal(apply.disabled, true);
  await click(status, "Try again");
  assert.equal(lookups, 2);
  assert.equal(plans, 1);
  assert.equal(reconciliations, 0);
  assert.equal(refresh.disabled, true);
  assert.equal(apply.textContent, "Check transaction outcome");
  assert.equal(apply.disabled, false);
});

const committed = { id: "execution", revision: 4, status: "succeeded", commitOutcome: "committed" };
const emptyPlan = { status: "reviewable", steps: [], columnOrderRebuilds: [], conflicts: [], externalChanges: [] };
const tick = () => new Promise(resolve => setImmediate(resolve));

test("committed sync blocks review on open and after a plan conflict until it settles", async t => {
  const events = [];
  let active = { ...committed, syncStatus: "pending" };
  const { controller, apply, refresh, status, click } = reviewFixture(t, {
    async listMigrationExecutions() { return active ? [active] : []; },
    async createMigrationPlan() {
      events.push("plan");
      if (!active) {
        active = { ...committed, syncStatus: "failed" };
        throw Object.assign(new Error(), { code: "migration_execution_active" });
      }
      return emptyPlan;
    },
    async reconcileMigrationExecution(id, request) {
      events.push([id, request.expectedExecutionRevision]);
      return { ...active, revision: 5, syncStatus: "conflict" };
    },
  }, { reloadWorkspace: async () => events.push("reload") });
  await controller.open();
  assert.equal(refresh.disabled, true);
  assert.equal(apply.textContent, "Sync workspace");
  assert.deepEqual(events, []);
  controller.close();
  active = null;
  await controller.open();
  await click(status, "Try again");
  assert.equal(refresh.disabled, true);
  assert.equal(apply.textContent, "Sync workspace");
  assert.equal(apply.disabled, false);
  assert.deepEqual(events, ["plan"]);
  apply.click();
  await tick();
  assert.deepEqual(events, ["plan", ["execution", 4], "reload", "plan"]);
  assert.equal(refresh.disabled, false);
});

test("a stale reconciliation reads current evidence and never retries a write", async t => {
  const writes = [];
  const settled = [];
  let reads = 0;
  let poll;
  t.mock.method(globalThis, "setTimeout", callback => { poll = callback; });
  const { controller, apply, refresh, status, click } = reviewFixture(t, {
    async listMigrationExecutions() { return [{ id: "execution", status: "uncertain", revision: 3 }]; },
    async reconcileMigrationExecution(id, request) {
      writes.push([id, request.expectedExecutionRevision]);
      if (writes.length === 1) throw Object.assign(new Error(), {
        code: "migration_execution_changed", details: { currentExecutionRevision: 4 },
      });
      return { ...committed, revision: 5, syncStatus: "pending", recoveryAvailableAt: "2099-01-01T00:00:00Z" };
    },
    async getMigrationExecution(id) {
      assert.equal(id, "execution");
      if (++reads === 1) throw new Error("offline");
      if (reads === 2) return { id, status: "uncertain", revision: 3 };
      if (reads === 4) return { ...committed, revision: 6, syncStatus: "succeeded" };
      return { ...committed, syncStatus: "failed" };
    },
    async createMigrationPlan() { settled.push("plan"); return emptyPlan; },
  }, { reloadWorkspace: async () => settled.push("reload") });
  await controller.open();
  apply.click();
  await tick();
  assert.equal(reads, 1);
  assert.equal(apply.disabled, true);
  await click(status, "Try again");
  assert.equal(apply.disabled, true);
  await click(status, "Try again");
  assert.deepEqual(writes, [["execution", 3]]);
  assert.equal(reads, 3);
  assert.equal(apply.textContent, "Sync workspace");
  assert.equal(apply.disabled, false);
  apply.click();
  await tick();
  assert.deepEqual(writes, [["execution", 3], ["execution", 4]]);
  assert.equal(apply.textContent, "Syncing workspace…");
  assert.equal(apply.disabled, true);
  assert.equal(refresh.disabled, true);
  assert.deepEqual(settled, []);
  await poll();
  assert.deepEqual(settled, ["reload", "plan"]);
  assert.deepEqual(writes, [["execution", 3], ["execution", 4]]);
});

test("late evidence from an old reconciliation cannot replace a reopened review", async t => {
  let finishRead;
  let readSignal;
  let lookups = 0;
  let plans = 0;
  const { controller, apply, refresh } = reviewFixture(t, {
    async listMigrationExecutions() {
      return ++lookups === 1 ? [{ id: "old", status: "reconciliation_required", revision: 3 }] : [];
    },
    async reconcileMigrationExecution() {
      throw Object.assign(new Error(), { code: "migration_execution_changed" });
    },
    getMigrationExecution(_id, { signal }) {
      readSignal = signal;
      return new Promise(resolve => { finishRead = resolve; });
    },
    async createMigrationPlan() { plans++; return emptyPlan; },
  });
  await controller.open();
  apply.click();
  await tick();
  assert.equal(apply.disabled, true);
  controller.close();
  await controller.open();
  assert.equal(readSignal.aborted, true);
  finishRead({ ...committed, id: "old", syncStatus: "failed" });
  await tick();
  assert.equal(plans, 1);
  assert.equal(refresh.disabled, false);
  assert.equal(apply.textContent, "Apply migration");
});
