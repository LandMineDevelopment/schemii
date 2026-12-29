import { element } from "#common/dom.js";
import { createDataGrid } from "#common/data-grid.js";
import { createQueryPlanView, parseQueryPlan } from "#common/query-plan.js";
import { confirmAction } from "#common/confirmation.js";
import { formatElapsed } from "#common/elapsed-time.js";
import { stopText } from "#common/query-control.js";
import { measurePlanIssue } from "./preview-state.js";
import { executePreview } from "./model-api.js";

const $ = id => document.getElementById(id);

export function createQueryPreview({ getContext, setBusy, showError, syncTools, signal }) {
  const stop = $("stop"), results = $("results"), status = $("result-status");
  let controller, comparisonPlan;
  signal?.addEventListener("abort", () => controller?.abort(), { once: true });

  function enable(ready) {
    const { access } = getContext();
    $("explain").hidden = !access?.canExplain;
    $("analyze").hidden = !access?.canAnalyze;
    for (const id of ["run", "explain", "analyze"]) $(id).disabled = !ready || !!controller || $(id).hidden;
  }

  function dock(tab) {
    $("query-dock").hidden = false;
    $("show-query").setAttribute("aria-pressed", "true");
    for (const id of ["sql", "results"]) {
      $(id).hidden = id !== tab;
      $(`${id}-tab`).classList.toggle("active", id === tab);
      $(`${id}-tab`).setAttribute("aria-pressed", String(id === tab));
    }
  }

  function maximize(maximized) {
    $("workbench").classList.toggle("query-maximized", maximized);
    const button = $("maximize-query"), label = maximized ? "Restore split view" : "Maximize query preview";
    button.setAttribute("aria-pressed", String(maximized));
    button.setAttribute("aria-label", label);
    button.dataset.uiTooltip = label;
    syncTools();
  }

  function showRows(result) {
    const grid = createDataGrid(result);
    grid.tabIndex = 0;
    grid.setAttribute("role", "region");
    grid.setAttribute("aria-label", "Preview rows");
    results.replaceChildren(grid);
    if (!result.rows.length) grid.append(element("p", {
      className: "empty", text: "No matching rows. Check the selected filters and dates, then run again.",
    }));
  }

  async function run(analyze = null) {
    const context = getContext();
    if (signal?.aborted || !context.ready || controller) return;
    if (analyze !== null && (!context.access?.canExplain || (analyze && !context.access.canAnalyze))) return;
    controller = new AbortController();
    enable(false);
    setBusy(true);
    stop.hidden = false;
    stop.disabled = false;
    stop.focus({ preventScroll: true });
    showError();
    dock("results");
    results.replaceChildren();
    results.setAttribute("aria-busy", "true");
    const started = Date.now();
    const progress = activity => {
      if (controller.signal.aborted) return;
      const waits = activity.waitEvent ? ` · waiting: ${activity.waitEvent}` : "";
      const blockers = activity.blockerPids?.length ? ` · blocked by ${activity.blockerPids.join(", ")}` : "";
      status.textContent = `${activity.phase || "Preparing query"} · ${formatElapsed(Date.now() - started)}${waits}${blockers}${activity.monitorUnavailable || activity.monitoringAvailable === false ? " · live details unavailable" : ""}`;
    };
    progress({});
    const timer = setInterval(() => progress({}), 100);
    try {
      const result = await executePreview(context, analyze, {
        signal: controller.signal, onActivity: progress, onReceipt: () => clearInterval(timer),
      });
      if (controller.signal.aborted) throw Object.assign(new Error(stopText("completed")), { stopped: true });
      const issue = measurePlanIssue(context.draft, result.plan);
      if (issue) throw new Error(issue);
      if (analyze === null) showRows(result);
      else {
        const record = { plan: parseQueryPlan(result, result.plan.engine), sql: result.plan.sql, analyze, capturedAt: new Date().toISOString() };
        results.replaceChildren(createQueryPlanView(record, { comparison: comparisonPlan, onCompare: value => { comparisonPlan = value; } }));
      }
      const measure = result.plan.measure;
      const label = measure ? [measure.label, measure.units, `revision ${measure.modelRevision}`].filter(Boolean).join(" · ") : "preview";
      const summary = analyze === null ? `${result.rows.length} row${result.rows.length === 1 ? "" : "s"} · ${label}`
        : analyze ? "Analyzed plan" : "Estimated plan";
      status.textContent = `${summary} · ${formatElapsed(Date.now() - started)}`;
      $("sql").textContent = result.plan.sql;
      if (result.cleanupWarning) showError(result.cleanupWarning);
    } catch (error) {
      comparisonPlan = null;
      showError(error.message);
      status.textContent = `${error.stopped ? error.message : "Query failed"} · ${formatElapsed(Date.now() - started)}`;
      results.replaceChildren(element("p", { className: "empty", text: error.message }));
    } finally {
      clearInterval(timer);
      results.removeAttribute("aria-busy");
      controller = null;
      const restoreFocus = document.activeElement === stop;
      stop.hidden = true;
      setBusy(false);
      enable(getContext().ready);
      if (restoreFocus) ($("query-dock").hidden ? $("show-query") : $("results-tab")).focus();
    }
  }

  enable(false);
  stop.onclick = () => { stop.disabled = true; controller?.abort(); status.textContent = "Stopping…"; };
  $("run").onclick = () => void run();
  $("explain").onclick = () => void run(false);
  $("analyze").onclick = async () => {
    const confirmed = await confirmAction({
      signal,
      title: "Run & Analyze", message: "Execute the full read-only query on a fresh snapshot to measure its plan? This can take as long as the query itself.",
      confirmLabel: "Run & Analyze", busyLabel: "Starting…", onConfirm: () => {},
    });
    // Stop can take focus only after the modal has closed.
    if (confirmed) await run(true);
  };
  for (const tab of ["sql", "results"]) $(`${tab}-tab`).onclick = () => dock(tab);
  $("show-query").onclick = () => dock("sql");
  $("close-query").onclick = () => {
    maximize(false);
    $("query-dock").hidden = true;
    $("show-query").setAttribute("aria-pressed", "false");
    $("show-query").focus();
  };
  const toggle = () => maximize(!$("workbench").classList.contains("query-maximized"));
  $("maximize-query").onclick = toggle;
  document.querySelector("#query-dock .dock-header").addEventListener("contextmenu", event => {
    if (event.target.closest("#query-actions")) return;
    event.preventDefault();
    toggle();
  }, { signal });

  return { enable, maximize, reset() {
    comparisonPlan = null;
    enable(false);
    results.replaceChildren(element("p", { className: "empty", text: "Run a read-only preview." }));
    status.textContent = "Nothing run yet";
  } };
}
