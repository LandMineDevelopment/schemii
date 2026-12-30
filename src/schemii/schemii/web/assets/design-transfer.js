import { element, errorPanel, formatTimestamp, replace } from "#common/dom.js";
import { changeSection, completeChanges } from "./migration-adoption.js";
import {
  badge, migrationDestination, renderExternalChanges, renderMessages, reviewSection, sentence,
} from "./migration-status.js";
import { createLatestRequestController } from "./request-coordinator.js";
import { serverAddress, sourceDescriptions } from "./workspace-sources.js";

const revision = value => Number.isSafeInteger(value) && value >= 0;
const text = value => typeof value === "string" && Boolean(value.trim());

function sameDestination(value, target) {
  return value?.connectionId === target.connectionId && value.database === target.database
    && value.namespace === target.namespace;
}

function verifyTarget(workspace, design, destination, sourceId, expectedId) {
  if (!text(workspace?.id) || workspace.id === sourceId || (expectedId && workspace.id !== expectedId)
      || !sameDestination(workspace, destination) || !revision(workspace.revision) || !workspace.revision
      || design?.workspaceId !== workspace.id || !revision(design.revision)) {
    throw new Error("The workspace does not match the selected destination.");
  }
}

function matchesReceipt(design, receipt) {
  return design?.workspaceId === receipt.workspaceId && design.revision === receipt.designRevision
    && design.fingerprint === receipt.designFingerprint;
}

function validateReview(plan, source, target, request) {
  const items = (list, valid) => Array.isArray(list) && list.every(valid);
  if (plan?.sourceWorkspaceId !== source.id || plan.sourceDesignRevision !== request.expectedDesignRevision
      || !sameDestination(plan, target) || plan.targetWorkspaceId !== request.targetWorkspaceId
      || plan.targetWorkspaceRevision !== request.expectedTargetWorkspaceRevision
      || plan.targetDesignRevision !== request.expectedTargetDesignRevision
      || !completeChanges(plan.existingChanges) || !completeChanges(plan.copyChanges)
      || !items(plan.permissions, text) || !items(plan.sourceWarnings, text)
      || !items(plan.warnings, item => text(item?.message)) || !items(plan.blockingDifferences, item => text(item?.message))
      || ![plan.externalChanges, plan.conflicts].every(list => items(list, item => text(item?.objectPath) && text(item.summary)))
      || !items(plan.steps, step => text(step?.objectPath) && text(step.operation) && Number.isSafeInteger(step.index))
      || !["none", "compatible", "conflicting"].includes(plan.driftStatus)
      || typeof plan.canConfirm !== "boolean" || !text(plan.reviewDigest) || !Number.isFinite(Date.parse(plan.expiresAt))) {
    throw new Error("The review is incomplete or the destination changed. Check the target and review again.");
  }
}

function conflicts(items) {
  if (!items.length) return null;
  const values = [["Baseline", "baselineValue"], ["Proposed design", "designValue"], ["Live schema", "liveValue"]];
  const rows = items.map(item => element("article", { className: "migration-conflict" }, [
    element("header", {}, [element("code", { text: item.objectPath })]),
    element("p", { text: item.summary }),
    element("div", { className: "migration-conflict-values" }, values.map(([label, key]) =>
      Object.hasOwn(item, key) ? element("details", { className: "migration-conflict-value" }, [
        element("summary", { text: label }),
        element("pre", { text: JSON.stringify(item[key], null, 2) }),
      ]) : null)),
  ]));
  return reviewSection("Live conflicts", String(rows.length), rows, "conflicts");
}

function overview(plan, target, destination, created) {
  const row = (label, value) => element("div", {}, [element("dt", { text: label }), element("dd", { text: value })]);
  return element("section", { className: "migration-overview" }, [
    element("div", {}, [
      element("h3", { text: destination }),
      element("strong", { className: "migration-destination", text: `${created ? "New" : "Saved"} workspace · ${target.name}` }),
      element("p", { text: `Permissions · ${plan.permissions.map(sentence).join(" · ") || "None"}` }),
    ]),
    element("dl", {}, [
      row("Target design", `Revision ${plan.targetDesignRevision}`),
      row("Live drift", sentence(plan.driftStatus)),
      row("Expires", formatTimestamp(plan.expiresAt)),
    ]),
  ]);
}

function differences(plan) {
  const changes = plan.steps.map(step => {
    const risks = [step.destructive && "Data loss", step.dataMovement && "Data movement", step.requiresLock && "Lock"];
    return element("article", { className: "migration-external-change" }, [
      element("span", {}, [
        element("strong", { text: `${step.index}. ${sentence(step.operation)}` }),
        element("code", { text: step.objectPath }),
        ...risks.filter(Boolean).map(risk => badge(risk, step.destructive ? "danger" : "warning")),
      ]),
    ]);
  });
  return [
    renderMessages("Blocking differences", plan.blockingDifferences, "blocking"),
    conflicts(plan.conflicts),
    plan.sourceWarnings.length && reviewSection("Local design warnings", String(plan.sourceWarnings.length),
      plan.sourceWarnings.map(text => element("p", { className: "migration-section-copy", text })), "confirmations"),
    renderMessages("Review notes", plan.warnings, "confirmations"),
    changeSection("Existing edits in the target design", plan.existingChanges),
    changeSection("Changes this copy would save", plan.copyChanges),
    renderExternalChanges(plan),
    changes.length && reviewSection("Potential migration steps", String(changes.length), changes),
  ];
}

function button(label, onClick, primary = false) {
  const node = element("button", { type: "button", className: "ui-button compact" + (primary ? " primary" : ""), text: label });
  node.addEventListener("click", () => { if (node.isConnected && !node.disabled) onClick(); });
  return node;
}

export function bindDesignTransfer({
  api, state, signal, openDialog, showToast, openWorkspace, migrationReview, remember, loadConnections, navigationIssue,
}) {
  const trigger = document.getElementById("design-transfer-button");
  const migration = document.getElementById("review-migration-button");
  let active;
  const local = () => state.activeWorkspace && !state.activeWorkspace.connectionId;
  const ready = () => local() && state.design?.workspaceId === state.activeWorkspace.id && revision(state.design.revision)
    && !state.catalogLoading && !state.catalogError && !state.designSubmitting && !state.historySubmitting;

  function update() {
    trigger.hidden = !local();
    migration.hidden = Boolean(local());
    trigger.disabled = !ready();
    active?.check();
  }

  trigger.addEventListener("click", () => {
    if (!ready() || active?.dialog.open) return;
    const issue = navigationIssue();
    if (issue) return showToast(issue);
    show(state.activeWorkspace, state.design);
  }, { signal });
  window.addEventListener("popstate", () => active?.leave(), { signal });
  signal.addEventListener("abort", () => active?.dialog.close(), { once: true });
  return { update };

  function show(source, design) {
    const dialog = element("dialog", { className: "ui-dialog migration-dialog design-transfer", attrs: { "aria-labelledby": "transfer-title" } });
    const title = element("h2", { attrs: { id: "transfer-title", tabindex: -1 } });
    const description = element("p");
    const body = element("div", { className: "migration-review-body" });
    const status = element("div", { className: "migration-status", attrs: { role: "status", tabindex: -1 } });
    const cancel = button("Cancel", () => dialog.close());
    const footer = element("footer", { className: "ui-dialog__actions" });
    dialog.append(element("article", { className: "ui-dialog__shell" }, [
      element("header", { className: "ui-dialog__head" }, [element("div", {}, [
        element("small", { text: `Local design · ${source.name} · Revision ${design.revision}` }),
        title, description,
      ])]),
      body, status, footer,
    ]));
    const requests = createLatestRequestController();
    const sourceRevision = design.revision;
    let timer, saving = false, leaving = false;
    const current = () => dialog.open && !signal.aborted;
    const unchanged = () => ready() && state.activeWorkspace === source && state.design === design
      && design.revision === sourceRevision && !navigationIssue();
    function leave() {
      if (saving) leaving = true;
      else dialog.close();
    }
    function check() {
      if (!current() || leaving || unchanged()) return;
      leave();
      if (!saving) showToast("Your local design changed. Start a new review before copying.");
    }
    active = { dialog, check, leave };
    dialog.addEventListener("cancel", event => { if (cancel.disabled) event.preventDefault(); });
    dialog.addEventListener("close", () => {
      if (active?.dialog === dialog) active = null;
      clearTimeout(timer);
      requests.cancel();
      dialog.remove();
    }, { once: true });
    document.body.append(dialog);
    openDialog(dialog);
    void choose();

    function screen(heading, content, ...actions) {
      clearTimeout(timer);
      title.textContent = heading;
      description.textContent = "Only the target design changes. Your local design stays intact. Running SQL requires a separate migration review.";
      replace(body, ...content);
      body.scrollTop = 0;
      replace(status);
      replace(footer, cancel, ...actions);
      title.focus();
    }

    async function choose() {
      const request = requests.begin();
      const connection = element("select");
      const namespace = element("select");
      const review = button("Review copy", () => preview(profile, namespace.value), true);
      let profile;
      const field = (label, control) => element("label", { className: "ui-named-action__label" }, [label, control]);
      const fields = element("div", { className: "transfer-fields" }, [field("Connection", connection), field("Namespace", namespace)]);
      const reload = button("Reload connections", choose);
      const hint = element("p", { className: "migration-section-copy",
        text: "Review uses your saved workspace or creates one from the live schema. If you cancel, it stays in Saved designs." });
      screen("Choose a target", [fields, hint], reload, review);
      connection.disabled = namespace.disabled = review.disabled = reload.disabled = true;
      connection.append(new Option("Loading connections…", ""));
      namespace.append(new Option("Choose a connection first", ""));
      try {
        const discovery = await loadConnections();
        if (!current() || !request.isCurrent()) return;
        if (!discovery) throw new Error("Could not load your connections. Reload to try again.");
        const profiles = discovery.connections.filter(item => item.mode === "server" && item.canInspect);
        const labels = sourceDescriptions(profiles);
        connection.replaceChildren(new Option(profiles.length ? "Choose a connection" : "No connections available", ""));
        for (const item of profiles) {
          const { name, engine, source } = labels.get(item.id);
          connection.append(new Option(`${name} · ${engine} · ${source}`, item.id));
        }
        connection.disabled = !profiles.length;
        if (!profiles.length) replace(status, "Add a server connection or ask for access to inspect a schema.");
        connection.addEventListener("change", () => {
          profile = profiles.find(item => item.id === connection.value);
          review.disabled = true;
          void loadNamespaces(profile, namespace);
        });
        namespace.addEventListener("change", () => { review.disabled = !namespace.value; });
      } catch (error) {
        if (!current() || !request.isCurrent()) return;
        connection.replaceChildren(new Option("Connections unavailable", ""));
        replace(status, errorPanel(error));
      } finally {
        request.finish();
        if (current() && request.isCurrent()) {
          reload.disabled = false;
          (connection.disabled ? reload : connection).focus();
        }
      }
    }

    async function loadNamespaces(profile, namespace) {
      const lookup = requests.begin();
      namespace.disabled = true;
      namespace.replaceChildren(new Option(profile ? "Loading namespaces…" : "Choose a connection first", ""));
      replace(status);
      try {
        if (!profile) return;
        const result = await api.listConnectionNamespaces(profile.id, { signal: lookup.signal });
        if (!current() || !lookup.isCurrent()) return;
        if (result.connectionId !== profile.id || result.connectionRevision !== profile.revision) {
          throw new Error("This connection changed. Reload connections and choose again.");
        }
        // Preserve case, whitespace and distinct names that differ only by case.
        namespace.replaceChildren(new Option("Choose a namespace", ""));
        for (const { name, system } of result.namespaces) namespace.append(new Option(system ? name + " · System" : name, name));
        namespace.disabled = !result.namespaces.length;
        if (namespace.disabled) replace(status, "No visible namespaces. Check access or choose another connection.");
      } catch (error) {
        if (!current() || !lookup.isCurrent()) return;
        namespace.replaceChildren(new Option("Namespaces unavailable", ""));
        replace(status, errorPanel(error));
      } finally { lookup.finish(); }
    }

    function reviewError(error, retry) {
      const again = button("Review again", retry);
      const hint = element("p", { className: "migration-section-copy",
        text: "Check access and both saved revisions. If the local design changed, cancel and refresh it first." });
      screen("Copy unavailable", [errorPanel(error), hint], button("Change target", choose), again);
      again.focus();
    }

    async function preview(profile, namespace, previous) {
      if (!unchanged()) return check();
      const request = requests.begin();
      const options = { signal: request.signal };
      const live = () => current() && request.isCurrent();
      const target = { connectionId: profile.id, database: profile.database, namespace };
      const authorized = (profiles = state.connections) => profiles.some(item => item.id === profile.id && item.canInspect
        && item.mode === "server" && item.revision === profile.revision && item.database === profile.database);
      const changed = () => screen("Connection changed", ["Choose the target again to check your access."], button("Change target", choose));
      let id = previous;
      const retry = () => preview(profile, namespace, id);
      screen("Review copy", ["Checking the target workspace…"]);
      try {
        if (!authorized()) return changed();
        const { workspace, design: saved, created } = id
          ? await readTarget(id, options)
          : await api.openSchemaWorkspace({ connectionId: profile.id, namespace }, options);
        if (!live()) return;
        verifyTarget(workspace, saved, target, source.id, id);
        id = workspace.id;
        remember(workspace);
        if (!unchanged()) return check();
        const body = { expectedDesignRevision: sourceRevision, targetWorkspaceId: id,
          expectedTargetWorkspaceRevision: workspace.revision, expectedTargetDesignRevision: saved.revision };
        const plan = await api.previewDesignTransfer(source.id, body, options);
        if (!live()) return;
        if (!unchanged()) return check();
        // A first open can bind a new workspace to a profile edited after namespace discovery.
        // Recheck the selected revision before showing the server-bound review.
        const { connections } = await api.discoverConnections(options);
        if (!live()) return;
        if (!unchanged()) return check();
        if (!authorized(connections) || !authorized()) return changed();
        validateReview(plan, source, target, body);
        const { name, engine } = sourceDescriptions(connections).get(profile.id);
        const label = [name, engine, serverAddress(profile)].filter(Boolean).join(" · ");
        const destination = migrationDestination({ workspace, connections: [{ id: profile.id, name: label }] });
        const change = button("Change target", choose);
        const summary = overview(plan, workspace, destination, created);
        const sections = [summary, ...differences(plan)];
        if (!plan.canConfirm) {
          screen("Copy blocked", sections, change, button("Review again", retry));
          return replace(status, "Resolve the reported issues or choose another target before copying.");
        }
        const ack = element("input", { type: "checkbox" });
        const copy = button("Copy design", () => {
          if (!current() || !ack.checked || saving) return;
          if (!unchanged()) return check();
          if (!authorized()) return changed();
          if (Date.parse(plan.expiresAt) <= Date.now()) return expire();
          void save(workspace, { ...body, reviewDigest: plan.reviewDigest, expiresAt: plan.expiresAt, confirmCopy: true }, retry);
        }, true);
        copy.disabled = true;
        ack.addEventListener("change", () => { copy.disabled = !ack.checked; });
        const consent = element("label", { className: "migration-confirmation" }, [ack, element("span", {}, [
          element("strong", { text: `Update the saved design in “${workspace.name}”.` }),
          element("small", { text: `I reviewed the changes to revision ${saved.revision} at ${destination}, including any existing edits.` }),
        ])]);
        ack.addEventListener("focus", () => {
          if (ack.matches(":focus-visible")) consent.scrollIntoView({ block: "nearest" });
        });
        screen("Review copy", [...sections, consent], change, copy);
        description.textContent = "Review the changes, then confirm at the bottom. Copying leaves the local design intact and runs no SQL.";
        const expire = () => reviewError(new Error("This review expired. Review both designs again."), retry);
        const remaining = Date.parse(plan.expiresAt) - Date.now();
        if (remaining <= 0) return expire();
        timer = setTimeout(expire, remaining);
      } catch (error) {
        if (live()) reviewError(error, retry);
      } finally { request.finish(); }
    }

    async function readTarget(id, options) {
      const [workspace, design] = await Promise.all([api.getWorkspace(id, options), api.getDesign(id, options)]);
      return { workspace, design };
    }

    async function save(target, body, retry) {
      saving = cancel.disabled = true;
      screen("Copying design…", ["Waiting for the saved revision. No SQL will run."]);
      let receipt, problem;
      try {
        receipt = await api.confirmDesignTransfer(source.id, body);
      } catch (error) {
        problem = error;
      } finally {
        saving = cancel.disabled = false;
      }
      if (!current()) return;
      const confirmed = receipt?.workspaceId === target.id && revision(receipt.designRevision) && text(receipt.designFingerprint);
      const committed = problem?.details?.committed === true;
      if (leaving || !unchanged()) {
        dialog.close();
        return showToast(`Check “${target.name}” in Saved designs for the copy outcome before copying again.`);
      }
      if (!committed && [400, 403, 404, 409, 422].includes(problem?.status) && problem.code !== "route_conflict") {
        return reviewError(problem, retry);
      }
      // Consume consent once. From here even an unreadable receipt can only lead to reads.
      cancel.textContent = "Close";
      const heading = confirmed || committed ? "Design copied" : "Copy unconfirmed";
      const note = confirmed ? `Saved revision ${receipt.designRevision} in “${target.name}”.`
        : committed ? "The design was saved, but its receipt was unavailable."
          : "The save may have succeeded. Inspect the target before starting another copy.";
      async function reload() {
        const request = requests.begin();
        screen(heading, [note, element("p", { text: "Checking the saved target…" })]);
        try {
          const { workspace, design: saved } = await readTarget(target.id, { signal: request.signal });
          if (!current() || !request.isCurrent()) return;
          verifyTarget(workspace, saved, target, source.id, target.id);
          remember(workspace);
          const exact = confirmed && matchesReceipt(saved, receipt);
          const action = button(exact ? "Review migration" : "Open target", () => enter(workspace, exact && receipt), true);
          screen(heading, [note, element("p", { text:
            `“${workspace.name}” is now at design revision ${saved.revision} (previously ${body.expectedTargetDesignRevision}). `
            + (exact ? "Review the live schema before applying changes." : "Check the current design in the target workspace.") })], action);
          action.focus();
        } catch (error) {
          if (current() && request.isCurrent()) screen(heading, [note, errorPanel(error)], button("Reload target", reload));
        } finally { request.finish(); }
      }
      await reload();
    }

    async function enter(workspace, receipt) {
      if (!unchanged()) return check();
      leaving = cancel.disabled = true;
      screen("Opening target…", [workspace.name]);
      try {
        const opened = await openWorkspace(workspace);
        if (!current()) return;
        dialog.close();
        if (!opened || state.activeWorkspace?.id !== workspace.id || state.catalogError) {
          return showToast("Could not load the saved design. Reload the target from Saved designs.", { error: true });
        }
        migration.focus();
        if (!receipt) return;
        if (!matchesReceipt(state.design, receipt)) {
          return showToast("The target has changed. Inspect the current design before reviewing its migration.");
        }
        void migrationReview.open();
      } catch (error) {
        if (!current()) return;
        dialog.close();
        showToast(`Open the saved target from Saved designs. ${error.message}`, { error: true });
      }
    }
  }
}
