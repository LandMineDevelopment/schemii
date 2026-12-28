import { requestJson } from "#common/http.js";

async function readProgress(current, snapshot, signal, timeline, sequence) {
  const chatId = current.id;
  const streamingResponse = timeline.stream;
  const cursor = streamingResponse?.streamId
    ? `&streamId=${encodeURIComponent(streamingResponse.streamId)}&offset=${streamingResponse.offset}` : "";
  // Ask for the receipt even if the action finished and the turn resumed
  // without a new event. An unchanged execution can omit the whole timeline.
  const approval = snapshot ? null : timeline.activeApproval();
  const execution = approval?.status === "executing" ? `&executingProposalId=${encodeURIComponent(approval.id)}` : "";
  const view = snapshot || execution || current.approvalInFlight ? "snapshot" : "progress";
  const page = await requestJson(`/api/v1/schemii/ai/chats/${chatId}/activity?after=${sequence}&view=${view}&revision=${current.revision}${cursor}${execution}`, { signal });
  if (page.status) return page;

  // Older servers return the original events-only page for an unknown view.
  // Observe status before requesting that server's committed transcript.
  const root = `/api/v1/schemii/ai/chats/${chatId}`;
  page.chat = await requestJson(root, { signal });
  page.status = page.chat.status;
  const full = view === "snapshot" || page.status !== "working";
  const actions = full || page.events.some(event => ["query", "analysis"].includes(event.payload?.stage));
  const [history, proposals, operations, transient, stream] = await Promise.all([
    full && requestJson(`${root}/messages`, { signal }),
    actions && requestJson(`${root}/proposals`, { signal }),
    actions && requestJson(`${root}/operations`, { signal }),
    full && requestJson(`${root}/transient-responses`, { signal }),
    page.status === "working" && requestJson(`/api/v1/schemii/ai/chats/${chatId}/stream`, { signal }),
  ]);
  return { ...page, messages: history?.messages, responses: transient?.responses,
    proposals: proposals?.proposals, operations: operations?.operations, stream };
}

// A single reader owns the sequence, scheduled poll and abort signal together.
// Responses belong to the conversation object that started the read, even if
// the user has switched away and reopened a conversation with the same id.
export function bindAssistantProgress({
  panel, getChat, timeline, canResume, refreshChangedDesign, publish, refreshProviders,
  onFailure, onReconnect, signal,
}) {
  let pollTimer = null;
  let sequence = 0;
  let failures = 0;
  let pending = null;
  let interrupted = false;
  const visible = () => panel.open && !document.hidden && !signal.aborted;

  function stop() {
    globalThis.clearTimeout(pollTimer);
    pollTimer = null;
    pending?.abort();
    pending = null;
  }

  function pause() {
    interrupted ||= Boolean(pending);
    stop();
    timeline.stopClock();
  }

  function reset() {
    stop();
    interrupted = false;
    failures = 0;
    sequence = 0;
    timeline.reset();
  }

  function resume() {
    if (!visible() || !getChat() || pending || pollTimer || !canResume()) return;
    if (interrupted || timeline.needsProgress()) void check();
  }

  function schedule(first) {
    if (!visible() || !timeline.needsProgress()) return;
    // One early check for the first token, then the normal active-turn cadence.
    const delay = failures ? Math.min(10000, 1000 * 2 ** failures) : first ? 200 : 700;
    pollTimer = globalThis.setTimeout(() => void check(false), delay);
  }

  async function check(snapshot = true) {
    const current = getChat();
    try {
      await refresh(snapshot);
    } catch (error) {
      if (getChat()?.id !== current?.id || !visible()) return;
      const denied = [401, 403, 404].includes(error.status);
      if (denied || !timeline.needsProgress()) return onFailure(denied);
      failures += 1;
      onReconnect();
      schedule(false);
    }
  }

  async function refresh(snapshot = true) {
    stop();
    const current = getChat();
    if (!current) return;
    if (!visible()) { interrupted = true; return; }
    const controller = new AbortController();
    pending = controller;
    interrupted = false;
    const stale = () => controller.signal.aborted || getChat() !== current;
    try {
      const page = await readProgress(current, snapshot, controller.signal, timeline, sequence);
      if (stale()) return;
      const proposalsChanged = timeline.retireStaleApprovals(page.proposals);
      // Between polls another tab can finish one turn and start the next.
      if (!page.messages && timeline.turnId && page.turnId && page.turnId !== timeline.turnId) {
        if (snapshot) throw new Error("Could not load the current answer.");
        return refresh();
      }
      if (page.messages) {
        await refreshChangedDesign(current, page.operations, controller.signal);
        if (stale()) return;
      }
      publish(page, { initial: sequence === 0, proposalsChanged, reconnected: failures > 0 });
      sequence = page.nextSequence;
      failures = 0;
      if (timeline.needsProgress()) schedule(page.status === "working" && snapshot && !timeline.stream);
      else if (!snapshot && page.status === "failed") await refreshProviders();
      return page.operations ?? [];
    } catch (error) {
      if (!controller.signal.aborted) throw error;
    } finally {
      if (pending === controller) pending = null;
    }
  }

  document.addEventListener("visibilitychange", () => document.hidden ? pause() : resume(), { signal });
  window.addEventListener("pagehide", pause, { signal });
  window.addEventListener("pageshow", resume, { signal });
  signal.addEventListener("abort", pause, { once: true });
  return { stop, pause, reset, refresh, check };
}
