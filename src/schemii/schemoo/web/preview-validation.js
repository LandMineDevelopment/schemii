import { element } from "#common/dom.js";
import { validateModel } from "./model-api.js";
import { repetitionDiagnostics, repetitionNotice, summarySeed } from "./repetition.js";

const $ = id => document.getElementById(id);

export async function checkPreview(model, draft, signal) {
  if (!draft.fields.length) return { message: "Select at least one preview output in Explore." };
  try {
    return { plan: await validateModel(model, draft, signal) };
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
  } else if (root && draft.nodes.some(node => node.id === root.id && !node.derivation)) {
    const button = element("button", { type: "button", className: "ui-button", text: `Use ${root.label}` });
    button.onclick = () => onRoot(root.id);
    warnings.unshift(button);
  }
  $("warnings").replaceChildren(...warnings);
}

export function renderValidation(result, options) {
  const { diagnostics, draft, additions } = options;
  if (result.plan) renderPlan(result.plan, options);
  else renderProblem(result, options);
  const count = diagnostics.cycleEdges?.length || 0;
  const changes = (diagnostics.issues || diagnostics.sourceIssues || []).length;
  $("show-explore").classList.toggle("has-warning", !result.plan);
  $("graph-status").textContent = changes ? `${changes} source change${changes === 1 ? "" : "s"} need${changes === 1 ? "s" : ""} review`
    : count ? `${count} connections belong to cycles · resolve before running`
    : result.retry ? "Validation unavailable · Recheck preview in Explore"
    : !draft.fields.length ? result.message
    : additions || (result.plan ? `${draft.nodes.length} object${draft.nodes.length === 1 ? "" : "s"} · cycle-free model` : "Check Explore for preview requirements");
  $("graph-status").classList.toggle("has-cycles", count > 0 || changes > 0);
}
