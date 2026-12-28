import { element } from "#common/dom.js";
import { contractJsonShape } from "./api-map.js";
import { array, text } from "./inspection-map.js";
import { codeBlock, pythonSourceExcerpt } from "./source-inspection.js";
import { signatureFlow, uniqueObjects } from "./journey-evidence.js";

function tooltipOverflow(node, value) {
  if (!value) return node;
  node.dataset.uiTooltipOverflow = value;
  node.dataset.uiTooltipTouch = "true";
  return node;
}

function objectShapeJson(object) {
  const fields = array(object?.dataShape?.fields);
  const value = {};
  for (const field of fields) {
    value[field.name] = `<${field.annotation}${field.required ? "" : "; optional"}>`;
  }
  if (object?.dataShape?.truncated) value["…"] = "<additional fields omitted>";
  return JSON.stringify(value, null, 2);
}

function renderShapeBlocks(objects, label) {
  const container = element("div", { className: "data-shape-blocks" });
  for (const object of uniqueObjects(objects).filter(candidate => candidate.dataShape)) {
    container.append(codeBlock({
      text: objectShapeJson(object),
      tokens: [],
      label: `${object.name} ${label}`,
      language: "json",
    }));
  }
  return container;
}

function renderDataInputs(signature, argumentsPassed = [], {
  contract = null,
  contractLabel = "HTTP JSON shape",
  objects = [],
} = {}) {
  const section = element("section", { className: "data-flow-section data-flow-inputs" });
  section.append(element("h3", { text: "Inputs" }));
  const parameters = array(signature?.parameters);
  const argumentsByParameter = new Map();
  for (const argument of array(argumentsPassed)) {
    if (!argumentsByParameter.has(argument.parameter)) argumentsByParameter.set(argument.parameter, []);
    argumentsByParameter.get(argument.parameter).push(argument);
  }
  const mappings = element("div", { className: "data-mappings" });
  if (!parameters.length && !argumentsPassed.length) {
    mappings.append(element("p", { className: "data-empty", text: "No parameters" }));
  }
  for (const parameter of parameters) {
    const passed = argumentsByParameter.get(parameter.name)?.shift();
    const row = element("div", { className: "data-mapping" });
    const target = element("div", { className: "data-mapping-target" });
    target.append(
      tooltipOverflow(element("code", { text: parameter.name }), parameter.name),
      tooltipOverflow(element("span", { text: parameter.annotation }), parameter.annotation),
    );
    row.append(target, element("span", { className: "data-arrow", text: "←" }));
    const fallback = parameter.required ? "framework supplied" : "default value";
    row.append(tooltipOverflow(element("code", {
      className: `data-expression${passed ? "" : " framework"}`,
      text: passed?.expression || fallback,
    }), passed?.expression || (parameter.required
      ? "Supplied by the registered framework boundary"
      : "The call omits this optional parameter, so its declared default is used")));
    mappings.append(row);
  }
  for (const remaining of [...argumentsByParameter.values()].flat()) {
    const row = element("div", { className: "data-mapping" });
    const target = element("div", { className: "data-mapping-target" });
    target.append(element("code", { text: remaining.parameter }), element("span", { text: remaining.annotation }));
    row.append(target, element("span", { className: "data-arrow", text: "←" }), tooltipOverflow(element("code", {
      className: "data-expression",
      text: remaining.expression,
    }), remaining.expression));
    mappings.append(row);
  }
  section.append(mappings);
  if (contract) {
    section.append(codeBlock({
      text: contractJsonShape(contract),
      tokens: [],
      label: contractLabel,
      language: "json",
    }));
  }
  const shapeObjects = uniqueObjects([
    ...objects,
    ...parameters.flatMap(parameter => parameter.objects),
  ]);
  if (!contract && shapeObjects.some(object => object.dataShape)) section.append(renderShapeBlocks(shapeObjects, "input shape"));
  return section;
}

function transformationCode(node, withSource) {
  if (node?.query) {
    return codeBlock({
      text: node.query.sql,
      tokens: [],
      label: `${node.query.location.path}:${node.query.location.definitionLine || "?"}`,
      language: "sql",
    });
  }
  if (!node?.call) return null;
  const expression = () => codeBlock({
    text: node.call.expression,
    label: node.call.line ? `Call site · line ${node.call.line}` : "Call expression",
  });
  if (!node.callerObject || !node.call.line) return expression();
  return withSource(node.callerObject, caller => {
    const excerpt = pythonSourceExcerpt(caller, node.call.line, 0, node.call.endLine || node.call.line);
    if (!excerpt) return expression();
    const { startLine, endLine } = excerpt;
    const range = startLine === endLine ? startLine : `${startLine}–${endLine}`;
    return codeBlock({
      text: excerpt.text,
      label: `${caller.location.path}:${range}`,
      lines: excerpt.lines,
    });
  });
}

function renderTransformation(node, withSource, { text: textContent = "", label = "Derived signature" } = {}) {
  const section = element("section", { className: "data-flow-section data-flow-transformation" });
  section.append(element("h3", { text: "Transformation" }));
  const snippet = transformationCode(node, withSource);
  if (snippet) section.append(snippet);
  else section.append(codeBlock({
    text: textContent || "∅ → Any",
    tokens: [],
    label,
  }));
  return section;
}

function renderDataOutput(signature, {
  contract = null,
  objects = [],
  label = "Return shape",
} = {}) {
  const section = element("section", { className: "data-flow-section data-flow-output" });
  section.append(element("h3", { text: "Output" }));
  const annotation = text(signature?.returnAnnotation, objects[0]?.name || "Any");
  section.append(tooltipOverflow(element("code", { className: "data-return-type", text: annotation }), annotation));
  if (contract) {
    section.append(codeBlock({
      text: contractJsonShape(contract),
      tokens: [],
      label,
      language: "json",
    }));
  }
  const shapeObjects = uniqueObjects([...objects, ...array(signature?.returnObjects)]);
  if (!contract && shapeObjects.some(object => object.dataShape)) section.append(renderShapeBlocks(shapeObjects, "return shape"));
  return section;
}

export function renderDataFlow({
  signature,
  argumentsPassed = [],
  inputContract = null,
  inputObjects = [],
  outputContract = null,
  outputObjects = [],
  transformationNode = null,
  transformationText = "",
  transformationLabel = "Derived signature",
}, withSource) {
  const wrapper = element("div", { className: "data-flow" });
  wrapper.append(
    renderDataInputs(signature, argumentsPassed, { contract: inputContract, objects: inputObjects }),
    element("div", { className: "data-flow-direction", text: "↓" }),
    renderTransformation(transformationNode, withSource, {
      text: transformationText || signatureFlow(signature),
      label: transformationLabel,
    }),
    element("div", { className: "data-flow-direction", text: "↓" }),
    renderDataOutput(signature, { contract: outputContract, objects: outputObjects }),
  );
  return wrapper;
}
