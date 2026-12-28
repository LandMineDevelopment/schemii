import { requestJson } from "./http.js";
import { element } from "./dom.js";
import { aiStatusPath, availableModels, modelIssue } from "./ai-presentation.js";

export const creationPrompts = {
  title: "Create a semantic model",
  description: "Choose a source connection and describe the model you want to build.",
  prompts: ["Show me the tables and suggest a starting object.", "Help me build a model from this source’s relationships."],
};

export async function loadModelSources(select, current, hasDraft) {
  const { connections } = await requestJson("/api/v1/connections?product=schemoo");
  if (!current()) return;
  const previous = select.value;
  select.replaceChildren(element("option", { text: "Choose connection", attrs: { value: "" } }),
    ...connections.map(item => element("option", {
      text: [item.name, item.database].filter(Boolean).join(" · "), attrs: { value: item.id },
    })));
  select.value = connections.some(item => item.id === previous) ? previous
    : !hasDraft() && connections.length === 1 ? connections[0].id : "";
}

export async function offerAssistant(host, onAssistant, signal) {
  const hint = element("p", { className: "hint", text: "Checking assistant availability…", attrs: { role: "status" } });
  host.append(hint);
  try {
    const runtime = await requestJson(aiStatusPath(), { signal });
    if (signal.aborted || !hint.isConnected) return;
    const models = availableModels(runtime);
    const problem = modelIssue(runtime, models, models[0]);
    hint.textContent = problem ? problem.description : "You can also describe your model to the assistant.";
    if (problem?.retry) return;
    const assistant = element("button", { type: "button", className: "ui-button",
      text: problem ? "Set up model assistant" : "Create with model assistant" });
    assistant.onclick = onAssistant;
    hint.after(assistant);
  } catch {
    if (!signal.aborted) hint.textContent = "Couldn’t check the model assistant. Refresh models to try again.";
  }
}
