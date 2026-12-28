import { browserIdentifier, tabName } from "./console-tabs.js";
import { copyDirection } from "./sql-statements.js";
import { element } from "#common/dom.js";
import { QueryControl, controlledDownload, stopText, transferRequest } from "#common/query-control.js";
import { ApiError, requestJson } from "#common/http.js";
import { createElapsedTimer, formatElapsed } from "#common/elapsed-time.js";

export function sessionSettled(session) {
  return session?.status === "open" && ["idle", "intrans", "inerror"].includes(session.transactionStatus);
}

export function canStartCopy(session) {
  return sessionSettled(session) && session.transactionStatus !== "inerror";
}

export function copyUploadTab(query, receipt) {
  return {
    id: browserIdentifier("rtab"), kind: "copy",
    label: tabName(query.resultTabs, "COPY upload", null, true),
    meta: receipt.command || "Uploaded",
    message: receipt.transactionStatus === "intrans"
      ? "The upload completed in an open transaction. Review it before committing or rolling back."
      : "Check the transaction bar for the current session status.",
  };
}

async function checked(response) {
  if (response.ok) return response;
  const body = await response.json().catch(() => null);
  throw new ApiError(body?.error?.message || `COPY request failed (${response.status})`, {
    status: response.status, code: body?.error?.code || "console_copy_failed",
  });
}

/** An orderly HTTP end is not proof that COPY completed. Keep the file
 * provisional until the matching one-use transfer reports success. */
export async function streamCopyDownload(response, writable, { base, signal, onBytes }) {
  await checked(response);
  if (!response.body) throw new Error("The server returned no COPY data stream.");
  const ticket = response.headers.get("X-Schemii-Copy-Ticket");
  if (!ticket) {
    await response.body.cancel();
    throw new Error("Could not verify the COPY transfer. The file was not saved.");
  }
  let received = 0;
  const counter = new TransformStream({
    transform(chunk, controller) {
      received += chunk.byteLength;
      onBytes(received);
      controller.enqueue(chunk);
    },
    async flush() {
      const receipt = await requestJson(`${base}/copy/downloads/${encodeURIComponent(ticket)}/status`, { signal });
      signal.throwIfAborted();
      if (receipt?.id !== ticket || receipt.status !== "succeeded") {
        throw new Error(receipt?.errorMessage || "Could not verify COPY completion. The file was not saved.");
      }
    },
  });
  await response.body.pipeThrough(counter).pipeTo(writable, { signal });
  return received;
}

/** COPY uses the current raw session and preserves the editor's exact SQL. */
export function openConsoleCopy({ workspaceId, sessionId, sql, signal, commitMode = "manual", onStatus = () => {}, onError = () => {}, onUpload = () => {}, onActivity = () => {} }) {
  const base = `/api/v1/schemii/workspaces/${encodeURIComponent(workspaceId)}/console/sessions/${encodeURIComponent(sessionId)}`;
  const direction = copyDirection(sql);
  const dialog = element("dialog", { className: "ui-dialog console-copy-dialog", attrs: { "aria-label": "COPY data" } });
  const details = element("pre", { text: sql });
  const file = element("input", { type: "file", attrs: { "aria-label": "COPY input file" } });
  const upload = element("button", { type: "button", className: "ui-button primary", text: "Upload file · FROM STDIN" });
  const download = element("button", { type: "button", className: "ui-button primary", text: "Download · TO STDOUT" });
  const fileLabel = element("label", { text: "Input file for COPY FROM STDIN", hidden: direction !== "upload" }, [file]);
  upload.hidden = direction !== "upload";
  download.hidden = direction !== "download";
  const stop = element("button", { type: "button", className: "ui-button", text: "Stop", hidden: true });
  const close = element("button", { type: "button", className: "ui-button", text: "Close" });
  const status = element("p", { attrs: { role: "status", "aria-live": "polite", tabindex: "-1" } });
  const elapsed = element("span", { attrs: { "aria-label": "COPY elapsed time" } });
  const error = element("p", { attrs: { role: "alert" } });
  if (!direction) error.textContent = "Select one COPY statement with FROM STDIN or TO STDOUT in the editor.";
  const missingFile = "Choose a file before uploading.";
  file.addEventListener("change", () => {
    if (file.files?.length && error.textContent === missingFile) error.textContent = "";
  });
  dialog.append(element("header", { className: "ui-dialog__head" }, [element("h2", { text: "COPY data" })]),
    element("div", { className: "ui-dialog__body" }, [
      element("p", { text: "Runs this SQL in your current database session. SQL options determine the file format. Your transaction stays under your control." }),
      details, fileLabel, status, element("div", { className: "console-copy-progress" }, [elapsed]), error,
    ]), element("footer", { className: "ui-dialog__actions" }, [upload, download, stop, close]));
  let busy = false, controller = null, stopping = null, transferred = 0, poll = null, polling = null;
  let canTransfer = true, resolveClosed;
  let control, direct = false, stopError = null;
  const closed = new Promise(resolve => { resolveClosed = resolve; });
  const timer = createElapsedTimer({ onTick: value => { elapsed.textContent = `${formatElapsed(value)}${transferred ? ` · ${transferred.toLocaleString()} bytes` : ""}`; } });
  function setBusy(value) {
    busy = value;
    file.disabled = upload.disabled = value || !canTransfer || upload.hidden;
    download.disabled = value || !canTransfer || download.hidden;
    close.disabled = value; stop.hidden = !value; stop.disabled = false;
    (value ? stop : close).focus();
  }
  async function refresh() {
    const state = await requestJson(base, { signal });
    if (signal?.aborted) return;
    await onStatus(state);
    await onActivity(state);
    return state;
  }
  async function perform(kind) {
    if (signal?.aborted || busy || !canTransfer || kind !== direction) return;
    if (kind === "upload" && !file.files?.[0]) { error.textContent = missingFile; file.focus(); return; }
    let writable = null, receipt = null;
    // The picker must be invoked during the button's user activation, before HTTP work.
    if (kind === "download" && typeof globalThis.showSaveFilePicker === "function") {
      try { const handle = await globalThis.showSaveFilePicker({ suggestedName: "copy-data" }); writable = await handle.createWritable(); }
      catch (failure) { if (failure.name !== "AbortError") error.textContent = failure.message; return; }
    }
    if (signal?.aborted || !dialog.open) {
      await writable?.abort().catch(() => {});
      return;
    }
    control = new QueryControl(); direct = Boolean(writable); stopError = null;
    delete status.dataset.interrupted;
    setBusy(true); transferred = 0; error.textContent = "";
    status.textContent = kind === "upload" ? "Uploading COPY data…" : "Downloading COPY data…";
    controller = new AbortController(); timer.start();
    poll = setInterval(() => {
      if (polling || document.hidden) return;
      polling = refresh().catch(() => {}).finally(() => { polling = null; });
    }, 1000);
    try {
      if (kind === "upload") {
        const ticket = await requestJson(`${base}/copy/uploads`, { method: "POST", body: { sql, commitMode }, signal: controller.signal });
        const upload = await transferRequest(`${base}/copy/uploads/${encodeURIComponent(ticket.id)}`, "PUT", control, controller.signal);
        const response = await checked(await fetch(upload.url, {
          method: upload.method, headers: { ...upload.headers, "Content-Type": "application/octet-stream" }, body: file.files[0],
          credentials: "same-origin", signal: controller.signal,
        }));
        receipt = await response.json();
        transferred = file.files[0].size;
        status.textContent = "COPY upload completed.";
        onUpload(receipt);
      } else if (writable) {
        const download = await transferRequest(`${base}/copy/download`, "POST", control, controller.signal);
        const response = await fetch(download.url, {
          method: download.method, headers: { ...download.headers, "Content-Type": "application/json", "X-Schemii-Copy-Receipt": "required" }, body: JSON.stringify({ sql, commitMode }),
          credentials: "same-origin", signal: controller.signal,
        });
        transferred = await streamCopyDownload(response, writable, {
          base, signal: controller.signal, onBytes: count => { transferred = count; },
        });
        writable = null;
        status.textContent = "COPY download completed.";
      } else {
        await browserDownload();
      }
    } catch (failure) {
      if (writable) await writable.abort().catch(() => {});
      if (signal?.aborted) return;
      if (controller.signal.aborted && (failure.name === "AbortError" || failure.code === "request_cancelled")) {
        status.dataset.interrupted = "";
        status.textContent = "COPY transfer interrupted.";
      } else {
        status.textContent = "";
        error.textContent = failure.message;
        onError(failure);
      }
    } finally {
      if (document.activeElement === stop) status.focus();
      clearInterval(poll); poll = null; timer.stop(); controller = null; stop.hidden = true;
      // A progress sample may predate completion. Always finish on a fresh
      // session view before enabling another transfer.
      await Promise.allSettled([polling, stopping]);
      if (signal?.aborted) return;
      if (stopError) error.textContent += ` ${stopError.message}`;
      if (control.stopping && !receipt) status.textContent = "COPY transfer interrupted. " + stopText(await control.stopping);
      // Upload receipts carry the transaction outcome, but their id/status
      // describe the transfer. Never replace a session with the ticket.
      await onStatus({ id: sessionId, transactionStatus: receipt?.transactionStatus ?? "unknown" });
      try {
        const state = await refresh();
        canTransfer = state?.id === sessionId && canStartCopy(state);
      } catch (failure) {
        canTransfer = false;
        error.textContent += ` Could not refresh session status: ${failure.message}`;
      }
      if (!canTransfer) error.textContent += " Close this dialog and check the transaction before another transfer.";
      setBusy(false);
    }
  }
  async function browserDownload() {
    const ticket = await requestJson(`${base}/copy/downloads`, { method: "POST", body: { sql, commitMode }, signal: controller.signal });
    const ticketPath = `${base}/copy/downloads/${encodeURIComponent(ticket.id)}`;
    const outcome = await controlledDownload(ticketPath, {
      control, signal: controller.signal, current: () => !controller.signal.aborted,
      update: text => { status.textContent = text; },
    });
    if (outcome !== "completed") throw new Error(stopText(outcome));
    const receipt = await requestJson(`${ticketPath}/status`, { signal: controller.signal });
    if (receipt.id !== ticket.id || receipt.status !== "succeeded") {
      throw new Error(receipt.errorMessage || "COPY download could not be confirmed.");
    }
    status.textContent = "COPY completed. Check your browser downloads for the file.";
  }
  stop.onclick = async () => {
    const transfer = controller;
    if (!transfer || stopping) return;
    status.textContent = "Stopping COPY…"; status.focus(); stop.disabled = true;
    if (direct) transfer.abort();
    try {
      stopping = control.stop();
      const state = await stopping;
      if (!["confirmed", "completed"].includes(state)) {
        stopError = new Error(stopText(state));
        if (!signal?.aborted) onError(stopError);
      }
      if (state !== "completed" || !control.id) transfer.abort();
    } finally { stopping = null; }
  };
  upload.onclick = () => perform("upload"); download.onclick = () => perform("download");
  close.onclick = () => dialog.close();
  dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  function retire() {
    if (controller) void control.stop();
    controller?.abort();
    dialog.close();
  }
  signal?.addEventListener("abort", retire, { once: true });
  dialog.addEventListener("close", () => {
    signal?.removeEventListener("abort", retire);
    clearInterval(poll);
    timer.stop();
    dialog.remove();
    resolveClosed();
  }, { once: true });
  document.body.append(dialog); dialog.showModal();
  return closed;
}
