import { element, emptyPanel, errorPanel, replace } from "#common/dom.js";
import { createStatePanel } from "#common/ui.js";

export function routineSignature(contract) {
  return `${contract.name}(${contract.identityArguments})`;
}

export function triggerIdentity(contract) {
  return `${contract.relationName}.${contract.name}`;
}

const empty = {
  type: ["TYPE", "Write the type source", "Its enum values or domain contract will appear here."],
  routine: ["FN", "Write the routine source", "Its callable signature and PostgreSQL contract will appear here."],
  trigger: ["TRG", "Write the trigger source", "Its target, activation rules, and function call will appear here."],
};

export function renderContract(kind, container, definition, { loading, result, error }, design) {
  replace(container);
  if (!definition) return container.append(emptyPanel(...empty[kind]));
  if (loading) return container.append(createStatePanel({
    mark: "…", title: "Deriving contract", message: "Parsing the PostgreSQL statement without contacting a database.", surface: true,
  }));
  if (error) return container.append(errorPanel(error));
  const contract = result?.analysis;
  if (!contract || result.definition !== definition) {
    return container.append(createStatePanel({
      mark: "SQL", title: "Waiting for valid source", message: "The preview updates after the statement can be parsed.", surface: true,
    }));
  }
  const preview = element("article", { className: "routine-contract" });
  const signature = element("div", { className: "routine-contract-signature" });
  const label = kind === "trigger" ? (contract.constraint ? "constraint trigger" : "trigger") : contract.kind;
  const name = kind === "trigger" ? triggerIdentity(contract) : kind === "routine" ? routineSignature(contract) : contract.name;
  signature.append(element("small", { text: label }), element("code", { text: name }));
  preview.append(signature);
  if (kind === "type" && contract.kind === "enum") {
    preview.append(element("div", { className: "type-enum-values" }, contract.enumValues.map(value => (
      element("code", { text: value, title: value })
    ))));
  } else {
    const details = element("dl");
    for (const [term, value] of fields(kind, contract, design)) {
      details.append(element("dt", { text: term }), element("dd", { text: value }));
    }
    preview.append(details);
    if (kind === "type" && contract.checks.length) {
      const checks = element("div", { className: "type-domain-checks" });
      checks.append(element("strong", { text: `Checks · ${contract.checks.length}` }));
      for (const check of contract.checks) {
        checks.append(element("code", { text: `${check.name ? `${check.name}: ` : ""}${check.expression}` }));
      }
      preview.append(checks);
    }
  }
  container.append(preview);
}

function fields(kind, contract, design) {
  if (kind === "type") return [
    ["Base type", contract.baseType],
    ["Default", contract.defaultExpression || "None"],
    ["Nullability", contract.notNull ? "NOT NULL" : "Nullable"],
    ["Collation", contract.collation || "Default"],
  ];
  if (kind === "routine") return [
    ["Arguments", contract.arguments || "None"],
    ["Returns", contract.returnType || "No return value"],
    ["Language", contract.language],
  ];
  const knownRelation = design.content.tables.some(table => table.name === contract.relationName)
    || design.content.views.some(view => view.name === contract.relationName);
  return [
    ["Target", knownRelation ? `${contract.relationName} · in this design` : `${contract.relationName} · not in this design`],
    ["Activation", `${contract.timing.replaceAll("_", " ")} ${contract.events.join(" or ")}`],
    ["Scope", `For each ${contract.orientation}`],
    ["Function", `${contract.functionName}(${contract.functionArguments.join(", ")})`],
    ["Columns", contract.referencedColumns.join(", ") || "No direct OLD/NEW column references"],
    ["Condition", contract.whenExpression || "Always"],
    ["Transition relations", contract.transitionRelations.join(", ") || "None"],
    ["Deferral", contract.deferrable ? (contract.initiallyDeferred ? "Deferrable · initially deferred" : "Deferrable · initially immediate") : "Not deferrable"],
  ];
}
