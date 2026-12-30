import { element } from "#common/dom.js";
import { reviewSection } from "./migration-status.js";

export function completeChanges(changes) {
  return Array.isArray(changes) && changes.every(change =>
    change?.objectPath && Object.hasOwn(change, "before") && Object.hasOwn(change, "after"));
}

// The server supplies an adoption only for a compatible metadata-only review.
// External change summaries on their own also occur on ordinary SQL plans.
export function reviewAdoption(plan, context) {
  const adoption = plan.adoption;
  if (!adoption || plan.status !== "reviewable" || !plan.complete || plan.steps.length || plan.destructive
      || plan.conflicts.length || plan.blockingDifferences.length || plan.driftStatus !== "compatible") return null;
  const { designChanges, baselineChanges } = adoption;
  if (!plan.reviewDigest || !plan.id || !completeChanges(designChanges) || !completeChanges(baselineChanges)
      || !(designChanges.length || baselineChanges.length)) return null;
  assertAdoptionCurrent(plan, context);
  return adoption;
}

export function assertAdoptionCurrent(plan, context) {
  if (!(Date.parse(plan.expiresAt) > Date.now())) throw new Error("This review expired. Review the latest live changes.");
  const { workspace, design } = context || {};
  const target = plan.adoption;
  if (!workspace || !design || workspace.id !== plan.workspaceId || design.revision !== plan.designRevision
      || design.fingerprint !== plan.designFingerprint
      || workspace.revision !== plan.workspaceRevision || workspace.connectionId !== target.connectionId
      || workspace.database !== target.database || workspace.namespace !== target.namespace) {
    throw new Error("The design or workspace changed. Reopen the workspace and review the latest changes.");
  }
}

function value(label, data) {
  return element("div", {}, [
    element("dt", { text: label }),
    element("dd", {}, [
      data === null ? element("span", { className: "sr-only", text: "JSON " }) : null,
      element("code", { text: JSON.stringify(data, null, 2) }),
    ]),
  ]);
}

export function changeSection(title, changes) {
  const rows = changes.map(({ objectPath, before, after }) => element("article", { className: "migration-adoption" }, [
    element("h4", { text: objectPath }),
    element("dl", {}, [value("Before", before), value("After", after)]),
  ]));
  if (!rows.length) rows.push(element("p", { className: "migration-section-copy", text: "No changes." }));
  return reviewSection(title, String(changes.length), rows, "external");
}

export function renderAdoption({ designChanges, baselineChanges }) {
  const fragment = document.createDocumentFragment();
  fragment.append(changeSection("Saved design", designChanges), changeSection("Baseline", baselineChanges));
  return fragment;
}

function externalAcknowledgement(plan, state, updateActions) {
  if (!plan.adoption && !(plan.steps.length && plan.requiresExternalChangeAcknowledgement)) return null;
  const input = element("input", { type: "checkbox" });
  input.checked = state.confirmExternalChanges;
  input.addEventListener("change", () => {
    if (plan !== state.plan || state.loading || state.submitting) return;
    state.confirmExternalChanges = input.checked;
    updateActions();
  });
  return element("label", { className: "migration-confirmation" }, [
    input,
    element("span", {}, [
      element("strong", { text: plan.adoption
        ? "I reviewed these changes to the saved design and baseline."
        : "Acknowledge compatible external changes" }),
      element("small", { text: plan.adoption
        ? "Schemii will update this workspace only. No changes will be written to PostgreSQL."
        : "These PostgreSQL changes do not collide with the design and will be preserved." }),
    ]),
  ]);
}

export function renderConfirmations(plan, state, refresh, updateActions) {
  const rows = [];
  if (plan.destructive) {
    const input = element("input", { type: "checkbox" });
    input.checked = state.allowDestructive;
    input.disabled = state.loading || state.submitting;
    input.addEventListener("change", () => {
      state.allowDestructive = input.checked;
      state.confirmExternalChanges = false;
      void refresh();
    });
    rows.push(element("label", { className: "migration-confirmation danger" }, [
      input,
      element("span", {}, [
        element("strong", { text: "Include destructive changes" }),
        element("small", { text: "Review operations that may permanently remove stored data or database objects." }),
      ]),
    ]));
  }
  const acknowledgement = externalAcknowledgement(plan, state, updateActions);
  if (acknowledgement) rows.push(acknowledgement);
  const title = plan.adoption ? "Confirm workspace update" : "Required confirmations";
  return rows.length ? reviewSection(title, null, rows, "confirmations") : null;
}

export async function saveAdoption(api, plan, signal) {
  let result;
  try {
    result = await api.adoptMigrationChanges(plan.id, {
      expectedDesignRevision: plan.designRevision,
      reviewDigest: plan.reviewDigest,
      confirmExternalChanges: true,
    }, { signal });
  } catch (error) {
    if (error?.status !== 409 || error.code !== "migration_adoption_committed_reload_required"
        || error.details?.committed !== true) throw error;
    return "Live changes adopted. Access changed before the saved details could be shown.";
  }
  if (!result || result.workspaceId !== plan.workspaceId || result.planId !== plan.id
      || result.catalogFingerprint !== plan.catalogFingerprint
      || !Number.isInteger(result.designRevision) || !Number.isInteger(result.baselineRevision)) {
    throw new Error("Could not confirm the save. Reload the workspace to check its current state.");
  }
  return `Live changes adopted in design revision ${result.designRevision} and baseline ${result.baselineRevision}. PostgreSQL was unchanged.`;
}
