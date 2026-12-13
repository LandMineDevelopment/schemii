import { element } from "./dom.js";
import { createIconButton } from "./ui.js";

export function updateElapsed(card, run) {
  const started = typeof run.startedAt === "number" ? run.startedAt : Date.parse(run.startedAt);
  const finished = typeof run.finishedAt === "number" ? run.finishedAt : Date.parse(run.finishedAt);
  const ended = Number.isFinite(finished) ? finished : Number(card.dataset.finishedAt || Date.now());
  const seconds = Number.isFinite(started) ? Math.max(0, Math.round((ended - started) / 1000)) : 0;
  const time = card.querySelector(".ai-run-time");
  if (time.textContent !== `${seconds}s`) time.textContent = `${seconds}s`;
}

/** One tracker per turn. Timer ticks never rebuild steps or the Stop button. */
export function renderAiActivity(run, { existing, workingLabel = "Working with this workspace", onStop } = {}) {
  const card = existing || element("details");
  if (!existing) {
    card.open = true;
    card.append(element("summary", {}, [
      element("span", { className: "ai-run-indicator", attrs: { "aria-hidden": "true" } }),
      element("strong", { className: "ai-run-title" }),
      element("time", { className: "ai-run-time", attrs: { "aria-live": "off" } }),
    ]), element("div", { className: "ai-run-steps" }));
  }
  const running = run.state === "working";
  card.className = `ai-run ${run.state}`;
  const title = card.querySelector(".ai-run-title");
  const label = running ? workingLabel : ({ waiting_approval: "Waiting for action approval", failed: "Turn failed", cancelled: "Turn stopped" }[run.state] || "Response ready");
  if (title.textContent !== label) title.textContent = label;
  if (running) delete card.dataset.finishedAt;
  else if (!card.dataset.finishedAt) card.dataset.finishedAt = String(Date.now());
  updateElapsed(card, run);

  const steps = card.querySelector(".ai-run-steps");
  const stages = run.stages instanceof Map ? [...run.stages.values()] : [...(run.stages || [])];
  if (!stages.length && running) stages.push({ label: "Starting assistant", state: "running" });
  if (run.error) stages.push({ label: run.error, state: "failed" });
  for (const [index, stage] of stages.entries()) {
    let row = steps.children[index];
    if (!row) {
      row = element("div", {}, [element("span", { className: "ai-run-step-marker" }), element("span", { className: "ai-run-step-copy" })]);
      steps.append(row);
    }
    row.className = `ai-run-step ${stage.state}`;
    if (row.children[1].textContent !== stage.label) row.children[1].textContent = stage.label;
  }
  while (steps.children.length > stages.length) steps.children[stages.length].remove();
  let stop = card.querySelector(".ai-run-stop");
  if (running && run.turnId) {
    if (!stop) {
      stop = createIconButton({ icon: "stop", label: "Stop assistant turn", className: "ai-run-stop" });
      if (onStop) stop.onclick = onStop;
      card.append(stop);
    }
    stop.dataset.cancelTurn = run.turnId;
  } else stop?.remove();
  return card;
}
