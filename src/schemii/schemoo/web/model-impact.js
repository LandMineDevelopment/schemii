import { canAuthor, currentAccount } from "#common/accounts-session.js";
import { element } from "#common/dom.js";
import { modelImpact } from "./model-api.js";

const kinds = { repair: "Repair needed", rename: "Renamed", repin: "Reselect measure", review: "Review" };

function findings(issues) {
  if (!issues.length) return "";
  return element("ul", {}, issues.map(({ code, kind, path, message }) =>
    element("li", { dataset: { kind } }, [
      element("strong", { text: code === "model_revision" ? "Update dashboard" : kinds[kind] }),
      path && element("code", { text: path }),
      element("p", { text: message }),
    ])));
}

function dashboardSection(dashboard) {
  const link = element("a", { text: dashboard.name, attrs: {
    href: `/schemer?dashboard=${encodeURIComponent(dashboard.id)}`, target: "_blank", rel: "noopener",
    "aria-label": `Open ${dashboard.name} in Schemer (new tab)`,
  } });
  link.append(element("span", { text: " ↗", attrs: { "aria-hidden": "true" } }));
  const section = element("section", {}, [
    element("h3", {}, ["Dashboard · ", link]),
    element("p", { className: "hint", text: `Revision ${dashboard.revision} · Uses model revision ${dashboard.modelRevision}` }),
    findings(dashboard.issues),
  ]);
  for (const tile of dashboard.tiles) {
    section.append(element("h4", { text: `Tile · ${tile.title}` }), findings(tile.issues));
  }
  return section;
}

function impactDetails(result) {
  const { dashboardCoverage, previewCoverage } = result;
  const affected = item => item.issues.length > 0;
  const dashboards = dashboardCoverage === "unavailable" ? [] : result.dashboards
    .map(item => ({ ...item, tiles: item.tiles.filter(affected) }))
    .filter(item => affected(item) || item.tiles.length);
  const previews = previewCoverage === "unavailable" ? [] : result.previews.filter(affected);
  const content = [], gaps = [];
  for (const [label, coverage] of [["dashboards", dashboardCoverage], ["saved previews", previewCoverage]]) {
    if (coverage === "complete") continue;
    gaps.push(coverage === "partial" ? `Some ${label} could not be checked.` : `We couldn’t check ${label}.`);
  }
  const incomplete = gaps.length > 0;
  if (incomplete) content.push(element("p", { className: "warning", text: `${gaps.join(" ")} Unchecked items may need repairs.` }));
  const totals = [[dashboards.length, "dashboard"], [dashboards.reduce((n, d) => n + d.tiles.length, 0), "tile"],
    [previews.length, "saved preview"]];
  const summary = totals.filter(([n]) => n).map(([n, label]) => `${n} ${label}${n === 1 ? "" : "s"}`).join(" · ");
  for (const dashboard of dashboards) content.push(dashboardSection(dashboard));
  for (const preview of previews) {
    content.push(element("section", {}, [
      element("h3", { text: `Saved preview · ${preview.name}` }),
      element("p", { className: "hint", text: `Revision ${preview.revision} · Open in Explore` }),
      findings(preview.issues),
    ]));
  }
  return { content, summary, incomplete };
}

// Each save has a fresh review. A quick, complete check with no findings
// continues without a dialog. Slow checks can be cancelled before any write.
export function reviewModelImpact(model, definition, signal) {
  if (signal.aborted) return Promise.resolve(false);
  const controller = new AbortController();
  const status = element("p", { attrs: { id: "model-impact-summary", role: "status" } });
  const details = element("div", { className: "impact-details", attrs: { tabindex: 0, role: "region", "aria-label": "Impact details" } });
  const cancel = element("button", { type: "button", className: "ui-button", text: "Cancel", attrs: { autofocus: "" } });
  const retry = element("button", { type: "button", className: "ui-button", text: "Check again" });
  const save = element("button", { type: "button", className: "ui-button primary", text: "Save model" });
  const title = "Review before saving";
  const dialog = element("dialog", { className: "ui-dialog model-impact", attrs: { "aria-label": title, "aria-describedby": status.id } }, [
    element("header", { className: "ui-dialog__head" }, [element("div", {}, [
      element("small", { text: `Model revision ${model.revision} → ${model.revision + 1}` }),
      element("h2", { text: title }), status,
    ])]),
    details, element("footer", { className: "ui-dialog__actions" }, [retry, cancel, save]),
  ]);

  return new Promise((resolve, reject) => {
    const loading = setTimeout(show, 250);
    function show() {
      if (dialog.isConnected || controller.signal.aborted) return;
      document.body.append(dialog);
      dialog.showModal();
    }
    function finish(approved, error) {
      if (controller.signal.aborted) return;
      clearTimeout(loading);
      signal.removeEventListener("abort", dismiss);
      controller.abort();
      dialog.close();
      dialog.remove();
      if (error) reject(error);
      else resolve(approved);
    }
    function dismiss() { finish(false); }
    signal.addEventListener("abort", dismiss, { once: true });
    dialog.oncancel = dialog.onclose = cancel.onclick = dismiss;
    save.onclick = () => finish(true);
    retry.onclick = () => check(true);

    async function check(rechecking = false) {
      status.textContent = "Checking dashboards and saved previews…";
      details.replaceChildren();
      retry.hidden = save.hidden = true;
      if (dialog.open) cancel.focus();
      let result, failure;
      try {
        const account = await currentAccount();
        controller.signal.throwIfAborted();
        if (!canAuthor(account, "schemoo")) return finish(false, new Error("You no longer have access to Schemoo."));
        if (canAuthor(account)) {
          const impact = await modelImpact(model, definition, controller.signal);
          controller.signal.throwIfAborted();
          if (impact?.modelId !== model.id || impact.modelRevision !== model.revision || impact.targetRevision !== model.revision + 1) {
            throw new Error("The check did not match this model revision.");
          }
          result = impactDetails(impact);
        }
      } catch (error) {
        failure = error;
      }
      // A native close changes .open before its close event is delivered.
      if (controller.signal.aborted || (dialog.isConnected && !dialog.open)) return dismiss();
      // An expired placement for this read does not mean the model changed.
      const conflict = failure?.status === 409 && failure.code !== "route_conflict";
      if (failure?.status === 401 || conflict || failure?.status === 422) return finish(false, failure);
      if (!result) {
        status.textContent = "Dashboard and saved preview impact is unknown.";
        const reason = failure?.message || "Checking requires Schemer author access.";
        details.append(element("p", { className: "warning",
          text: `${reason} You can still save this model. Dashboards and saved previews may need repairs.` }));
        retry.hidden = !failure;
      } else {
        if (!result.content.length && !rechecking) return finish(true);
        status.textContent = result.incomplete
          ? (result.summary ? `Partial check · ${result.summary}` : "Impact is unknown.")
          : result.summary || "No affected dashboards or saved previews found.";
        details.append(element("p", { text: "Saving this model won’t update dashboards or saved previews. Review them separately in Schemer and Explore." }),
          ...result.content);
        retry.hidden = !result.incomplete;
      }
      save.hidden = false;
      show();
    }
    void check();
  });
}
