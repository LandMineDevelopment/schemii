import { element } from "#common/dom.js";
import { previewGraphStatus, previewOutputs, measurePlanIssue } from "./preview-state.js";
import { renderMeasurePlan } from "./measure-preview.js";
import { validateModel } from "./model-api.js";
import { repetitionDiagnostics, repetitionNotice, summarySeed } from "./repetition.js";

const $ = id => document.getElementById(id);

export async function checkPreview(model, draft, signal, definitionDirty = false) {
  if (draft.measure) {
    if (definitionDirty) return { message: "Save model changes before using a saved measure." };
    const { issue } = previewOutputs(draft, model);
    if (issue) return { message: issue };
  } else if (!draft.fields.length) return { message: "Select at least one preview output in Explore." };
  try {
    const plan = await validateModel(model, draft, signal);
    const message = measurePlanIssue(draft, plan);
    return message ? { message } : { plan };
  } catch (error) {
    if (!error.status || error.status >= 500 || error.status === 429 || error.retryable) {
      return { message: `Preview validation unavailable. ${error.message}`, retry: true };
    }
    return { message: error.message, diagnostics: error.details };
  }
}

function renderPlan(next, { draft, editDerived, sourceIssueNotice }) {
  $("plan-status").className = "valid";
  $("sql").textContent = next.sql;
  const count = next.usedRelationships.length;
  $("plan-status").textContent = `${count} required connection${count === 1 ? "" : "s"} · ${next.grain}`;
  const repetitionMessages = new Set(repetitionDiagnostics(next).map(item => item.message));
  const sourceIssues = next.sourceIssues || [];
  const warnings = next.warnings.filter(text => !repetitionMessages.has(text) && !sourceIssues.some(issue => issue.message === text));
  $("warnings").replaceChildren(...sourceIssues.map(sourceIssueNotice), ...warnings.map(text => element("p", {
    className: text.startsWith("Preview is limited to ") ? "hint" : "warning", text,
  })));
  if (next.measure) $("warnings").prepend(renderMeasurePlan(next.measure, draft));
  const repetition = repetitionNotice(next, { draft,
    onCreateSummary: measure => { const initial = summarySeed(draft, measure); if (initial) editDerived(null, null, initial); },
    onEditSummary: summary => editDerived(null, summary),
  });
  if (repetition) $("warnings").prepend(repetition);
}

function renderProblem({ message, retry }, { draft, diagnostics, sourceIssueNotice, onRoot, onRetry }) {
  $("plan-status").className = "invalid";
  $("plan-status").textContent = $("sql").textContent = message;
  const warnings = (diagnostics.issues || []).map(sourceIssueNotice);
  const root = diagnostics.suggestedRoot;
  if (retry) {
    const button = element("button", { type: "button", className: "ui-button", text: "Recheck preview" });
    button.onclick = onRetry;
    warnings.unshift(button);
  } else if (!draft.measure && root && draft.nodes.some(node => node.id === root.id && !node.derivation)) {
    const button = element("button", { type: "button", className: "ui-button", text: `Use ${root.label}` });
    button.onclick = () => onRoot(root.id);
    warnings.unshift(button);
  }
  $("warnings").replaceChildren(...warnings);
}

export function renderValidation(result, options) {
  const { diagnostics, draft } = options;
  if (result.plan) renderPlan(result.plan, options);
  else renderProblem(result, options);
  const count = diagnostics.cycleEdges?.length || 0;
  const changes = (diagnostics.issues || diagnostics.sourceIssues || []).length;
  $("show-explore").classList.toggle("has-warning", !result.plan);
  const notice = result.retry ? "Validation unavailable · Recheck preview in Explore"
    : !draft.measure && !draft.fields.length ? result.message : "";
  $("graph-status").textContent = previewGraphStatus({
    issues: changes, cycles: count, notice, ready: Boolean(result.plan), objects: draft.nodes.length,
  });
  $("graph-status").classList.toggle("has-cycles", count > 0 || changes > 0);
}

// Only the current draft may update the plan, even if the transport delivers
// a cancelled request. A layout-only edit never enters this pipeline.
export function createPreviewValidation(onResult) {
  let plan, diagnostics = {}, request, timer;
  function cancel() {
    clearTimeout(timer);
    request?.abort();
    request = null;
  }
  function clear() {
    cancel();
    plan = null;
    diagnostics = {};
  }
  function schedule(model, draft, immediate = false, definitionDirty = false) {
    cancel();
    plan = null;
    diagnostics = { ...diagnostics, activeScopes: undefined };
    const owner = request = new AbortController();
    async function run() {
      const result = await checkPreview(model, draft, owner.signal, definitionDirty);
      if (request !== owner) return;
      request = null;
      plan = result.plan ?? null;
      diagnostics = plan ?? result.diagnostics ?? {};
      onResult(result);
    }
    if (immediate || (!draft.measure && !draft.fields.length)) return run();
    timer = setTimeout(run, 300);
  }
  return {
    schedule, cancel, clear,
    get plan() { return plan; },
    get diagnostics() { return diagnostics; },
    get pending() { return !!request; },
    get issues() { return diagnostics.issues || diagnostics.sourceIssues || []; },
  };
}
