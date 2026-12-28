import { element } from '#common/dom.js';
import { QueryControl, controlledDownload, transferRequest, stopText } from '#common/query-control.js';
import { requestJson } from '#common/http.js';

export function validateCopyHandoff(receipt, workspaceId, origin = globalThis.location?.origin) {
  if (receipt?.effect !== 'browser_copy_handoff' || receipt.sqlExecuted !== false || !['upload', 'download'].includes(receipt.direction)) return null;
  if (![workspaceId, receipt.sessionId, receipt.ticketId].every(value => typeof value === 'string' && /^[a-zA-Z0-9_-]+$/.test(value))) return null;
  const base = `/api/v1/schemii/workspaces/${workspaceId}/console/sessions/${receipt.sessionId}`;
  const expected = `${base}/copy/${receipt.direction}s/${receipt.ticketId}`;
  try {
    const url = new URL(receipt.url, origin);
    if (url.origin !== origin || url.pathname !== expected || url.search || url.hash || url.username || url.password || receipt.method !== (receipt.direction === 'upload' ? 'PUT' : 'GET')) return null;
    return { ...receipt, url: expected, base };
  } catch { return null; }
}

export function openCopyHandoff(receipt, workspaceId, signal) {
  const handoff = validateCopyHandoff(receipt, workspaceId);
  if (!handoff) throw new Error('This COPY handoff is invalid. Request a new transfer.');
  const previous = document.activeElement;
  const dialog = element('dialog', { className: 'ui-dialog console-copy-dialog', attrs: { 'aria-label': 'AI COPY transfer' } });
  const status = element('p', { attrs: { role: 'status', 'aria-live': 'polite' } });
  const error = element('p', { attrs: { role: 'alert' } });
  const file = element('input', { type: 'file', attrs: { 'aria-label': 'COPY input file' } });
  const start = element('button', { type: 'button', text: handoff.direction === 'upload' ? 'Upload selected file' : 'Download COPY file', className: 'ui-button' });
  const stop = element('button', { text: 'Stop', type: 'button', className: 'ui-button', hidden: true });
  const close = element('button', { text: 'Close', type: 'button', className: 'ui-button' });
  const sql = element('pre', { text: handoff.sql || '' }); sql.style.cssText = 'white-space:pre-wrap;max-height:30vh;overflow:auto';
  const body = element('div', { className: 'ui-dialog__body' }, [element('p', { text: 'The SQL has not run yet. Starting this transfer runs it in the approved database session. File contents are transferred by your browser and are not sent to the model.' }), sql, ...(handoff.direction === 'upload' ? [file] : []), status, error]);
  dialog.append(element('header', { className: 'ui-dialog__head' }, [element('h2', { text: 'COPY transfer' })]), body, element('footer', { className: 'ui-dialog__actions' }, [start, stop, close]));
  const control = new QueryControl();
  let busy = false, xhr = null;
  function finish(message) {
    busy = false;
    stop.hidden = true;
    close.disabled = false;
    status.textContent = message;
  }
  start.onclick = async () => {
    if (start.disabled) return;
    if (handoff.direction === 'upload' && !file.files?.[0]) {
      error.textContent = 'Choose a file first.';
      file.focus();
      return;
    }
    busy = true;
    file.disabled = start.disabled = close.disabled = true;
    stop.hidden = false;
    stop.focus();
    error.textContent = '';
    try {
      if (handoff.direction === 'download') {
        status.textContent = 'Starting browser download…';
        const state = await controlledDownload(handoff.url, {
          control, signal, current: () => busy, update: text => { status.textContent = text; },
        });
        if (state !== 'completed') return finish(stopText(state));
        const result = await requestJson(`${handoff.url}/status`, { signal });
        if (result.id !== handoff.ticketId || result.status !== 'succeeded') {
          throw new Error(result.errorMessage || 'Download completion could not be verified.');
        }
        return finish('COPY completed. Check your browser downloads.');
      }
      status.textContent = 'Preparing upload…';
      const upload = await transferRequest(handoff.url, 'PUT', control, signal);
      xhr = new XMLHttpRequest();
      xhr.open(upload.method, upload.url);
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.setRequestHeader('Query-Control', upload.headers['Query-Control']);
      xhr.upload.onprogress = event => {
        if (!control.stopping) status.textContent = `Uploading ${event.loaded.toLocaleString()}${event.lengthComputable ? ` / ${event.total.toLocaleString()}` : ''} bytes…`;
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) return finish('COPY upload completed.');
        let message;
        try { message = JSON.parse(xhr.responseText)?.error?.message; } catch {}
        error.textContent = message || `COPY failed (${xhr.status}).`;
        finish('Transfer finished with an error.');
      };
      xhr.onerror = () => finish('Connection lost. Inspect the session before retrying.');
      xhr.send(file.files[0]);
    } catch (failure) {
      if (control.stopping) return finish(stopText(await control.stopping));
      error.textContent = failure.message;
      finish('Check the database session before trying again.');
    }
  };
  stop.onclick = async () => {
    stop.disabled = true;
    status.textContent = stopText('requested');
    const state = await control.stop();
    if (!busy || state === 'completed' && xhr) return;
    xhr?.abort();
    finish(stopText(state) + ' Check the transaction before continuing.');
  };
  close.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
  function retire() {
    if (busy) void control.stop();
    xhr?.abort();
    dialog.close();
    dialog.remove();
  }
  signal?.addEventListener('abort', retire, { once: true });
  dialog.addEventListener('close', () => {
    signal?.removeEventListener('abort', retire);
    dialog.remove();
    if (!signal?.aborted) previous?.focus();
  });
  document.body.append(dialog); dialog.showModal();
}
