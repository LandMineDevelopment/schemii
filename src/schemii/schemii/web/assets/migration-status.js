import { element, formatTimestamp } from "#common/dom.js";
import { sourceLabels } from "./workspace-state.js";
import { quoteSqlIdentifier } from "./sql-identifier.js";

export function sentence(value) {
  return String(value || "")
    .replaceAll("_", " ")
    .replace(/^./, first => first.toUpperCase());
}

export function badge(text, tone = "") {
  return element("span", { className: `migration-badge${tone ? ` ${tone}` : ""}`, text });
}

export function reviewSection(title, count, children, className = "", action = null) {
  const section = element("section", { className: `migration-section${className ? ` ${className}` : ""}` });
  const header = element("header");
  header.append(element("h3", { text: title }));
  if (action) {
    const actions = element("div", { className: "migration-section-actions" });
    if (count !== null) actions.append(element("span", { text: count }));
    actions.append(action);
    header.append(actions);
  } else if (count !== null) {
    header.append(element("span", { text: count }));
  }
  section.append(header, ...children);
  return section;
}

export function migrationDestination({ workspace, connections = [] }) {
  const profile = connections.find(item => item.id === workspace.connectionId);
  const connection = profile ? sourceLabels(connections)(profile) : workspace.connectionId;
  const identifier = name => /^[a-z_][a-z0-9_]*$/.test(name) ? name : quoteSqlIdentifier(name);
  return `${connection} · ${identifier(workspace.database)}.${identifier(workspace.namespace)}`;
}

export function migrationConfirmation(plan) {
  const risks = [
    plan.destructive && "destructive changes",
    plan.requiresExternalChangeAcknowledgement && "preserved external changes",
    plan.columnOrderRebuilds?.some(rebuild => rebuild.selected) && "physical column reconstruction",
  ].filter(Boolean);
  return [
    `Apply to ${plan.destination}?`,
    changeLabel(plan),
    risks.length && `Includes ${risks.join(" and ")}.`,
    "PostgreSQL will run the exact displayed SQL in one managed transaction.",
  ].filter(Boolean).join("\n");
}

function changeLabel(plan) {
  const [step] = plan.steps;
  return plan.steps.length === 1
    ? `${sentence(step.operation)} ${step.objectKind.replaceAll("_", " ")} · ${step.objectPath}`
    : `${plan.steps.length} reviewed changes`;
}

// A receipt deliberately retains neither executable SQL nor approval data.
export function migrationReceipt(plan, execution) {
  if (!plan || plan.id !== execution.planId || execution.commitOutcome !== "committed") return null;
  return { id: execution.id, change: changeLabel(plan), destination: plan.destination };
}

export function renderOverview(plan) {
  const overview = element("section", { className: "migration-overview" });
  overview.append(
    element("div", {}, [
      element("span", { className: "migration-overview-status" }),
      element("h3"),
      element("strong", { className: "migration-destination", text: plan.destination }),
      element("p", { text: `Compared design revision ${plan.designRevision} with baseline ${plan.baselineRevision} and the current PostgreSQL catalog.` }),
    ]),
    element("dl", {}, [
      element("div", {}, [element("dt", { text: "Drift" }), element("dd", { text: sentence(plan.driftStatus) })]),
      element("div", {}, [element("dt", { text: "Expires" }), element("dd", { text: formatTimestamp(plan.expiresAt) })]),
    ]),
  );
  return overview;
}

function hasLiveChanges(plan) {
  return plan.adoption || plan.driftStatus === "compatible" || plan.externalChanges?.length;
}

export function comparisonStatus(plan, submitting, execution) {
  const count = `${plan.steps.length} ${plan.steps.length === 1 ? "change" : "changes"}`;
  if (plan.status === "claimed" || (execution && execution.planId === plan.id)) {
    return ["Submitted", `${count} submitted for execution`, "active"];
  }
  if (plan.status === "blocked" || plan.conflicts?.length || plan.blockingDifferences?.length) {
    return ["Blocked", "Resolve blockers before applying", "warning"];
  }
  if (plan.status !== "reviewable") return [sentence(plan.status), "Refresh to review the latest changes", "warning"];
  if (!plan.steps.length && hasLiveChanges(plan)) {
    if (submitting) return ["Saving", "Updating the workspace in Schemii", "active"];
    return plan.adoption
      ? ["Live changes", "Review changes to this workspace", "external"]
      : ["Live changes", "PostgreSQL has changes outside Schemii", "warning"];
  }
  if (submitting) return ["Submitting", `Submitting ${count}`, "active"];
  if (!plan.steps.length && plan.complete) {
    return plan.columnOrderRebuilds?.length
      ? ["Optional", "App order saved. Physical reorder is optional.", ""]
      : ["No changes", "PostgreSQL is up to date", ""];
  }
  return [sentence(plan.status), `${count} ready for review`, "success"];
}

export function updateOverview(overview, plan, submitting, execution) {
  const [label, title, tone] = comparisonStatus(plan, submitting, execution);
  const heading = overview.querySelector("h3");
  if (heading.textContent === title) return;
  heading.textContent = title;
  overview.querySelector(".migration-overview-status").replaceChildren(badge(label, tone));
}

export function renderMessages(title, messages, tone = "") {
  if (!messages?.length) return null;
  const items = messages.map(message => {
    const item = element("article", { className: "migration-message" });
    item.append(
      element("strong", { text: message.message }),
      element("code", { text: message.objectPath || "schema" }),
    );
    return item;
  });
  return reviewSection(title, String(messages.length), items, tone);
}

export function renderExternalChanges(plan) {
  if (plan.adoption || !plan.externalChanges.length) return null;
  const changes = plan.externalChanges.map(change => {
    const item = element("article", { className: "migration-external-change" });
    item.append(
      element("span", {}, [badge(sentence(change.operation), "external"), element("code", { text: change.objectPath })]),
      element("p", { text: change.summary }),
    );
    return item;
  });
  return reviewSection(plan.steps.length ? "External changes preserved" : "Live changes", String(changes.length), changes, "external");
}

export function renderNoSteps(plan) {
  let copy = "The saved design already matches the current PostgreSQL target.";
  if (plan.conflicts.length) copy = "Resolve every conflict above before the server can derive executable PostgreSQL changes.";
  else if (!plan.complete || plan.blockingDifferences.length) copy = "Address the blocking differences above before the server can derive executable PostgreSQL changes.";
  else if (hasLiveChanges(plan)) copy = "This review cannot update the workspace. Refresh the review to check again.";
  else if (plan.columnOrderRebuilds?.length) copy = "No physical reorder is selected. The saved app order remains available without changing PostgreSQL.";
  return reviewSection("Planned changes", "0", [
    element("p", { className: "migration-section-copy", text: copy }),
  ]);
}

export function renderExecution(execution, receipt, recovery) {
  const syncing = execution.status === "succeeded" && (Boolean(recovery) || execution.syncStatus === "conflict");
  const status = syncing ? `Workspace sync ${execution.syncStatus}` : sentence(execution.status);
  const tone = syncing || recovery === "sync" || recovery === "check"
    ? "warning"
    : execution.status === "succeeded" ? "success"
      : execution.status === "failed" ? "danger" : "active";
  const section = reviewSection("Migration execution", null, [], `execution ${tone}`);
  const summary = element("div", { className: "migration-execution-summary" });
  summary.append(
    badge(status, tone),
    element("strong", { text: `${execution.completedStepCount} completed ${execution.completedStepCount === 1 ? "step" : "steps"}` }),
    element("small", { text: `Updated ${formatTimestamp(execution.updatedAt)}` }),
  );
  if (execution.errorCode) summary.append(element("code", { text: execution.errorCode }));
  if (execution.errorMessage) summary.append(element("p", { text: execution.errorMessage }));
  if (execution.commitOutcome) summary.append(element("span", { text: `Transaction: ${sentence(execution.commitOutcome)}` }));
  if (execution.errorCode === "migration_result_mismatch") {
    summary.append(element("p", {
      text: "PostgreSQL was rolled back because its inspected result did not match the reviewed design. A fresh review is shown below.",
    }));
  }
  section.append(summary);
  if (execution.commitOutcome === "committed") {
    const details = element("div", { className: "migration-receipt" });
    if (receipt?.id === execution.id) {
      details.append(element("strong", { text: receipt.change }), element("span", { text: receipt.destination }));
    }
    if (execution.syncStatus === "succeeded") {
      details.append(element("span", { text: "Migration committed and the workspace baseline was refreshed." }));
    } else if (execution.syncStatus === "conflict") {
      details.append(element("span", { text: "Migration committed. Review the workspace synchronization conflict." }));
    }
    if (details.childElementCount) section.append(details);
  }
  return section;
}
