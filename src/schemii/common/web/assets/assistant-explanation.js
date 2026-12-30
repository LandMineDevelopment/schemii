import { element } from './dom.js';
import { createIconButton, createIconElement } from './ui.js';
import { assistantDownloadLink } from './ai-download.js';
import { actionMode } from './ai-permissions.js';
import { requestJson } from './http.js';

const textNode = (tag, text, className) => element(tag, { text, className });
const button = (text, variant = '') => element('button', { type: 'button', className: 'ui-button ' + variant, text });
const privacy = provider => provider?.privacy || provider?.privacyNotice;

export function confirmSharing(runtime, providerId, content = 'this message and conversation context') {
  const provider = runtime?.providers?.find(item => item.id === providerId);
  const policy = privacy(provider) || 'This provider may use prompts and responses for training.';
  return confirm(`${policy}\n\nSend ${content} to this provider?`);
}

// A saved activity can prepare a new prompt. It has no access to displayed rows.
export function operationView(activity, previous, { chatId, actions, resultOperations, resultPrompt, details, usePrompt, freshLabel }) {
  const payload = activity.payload || activity;
  const operation = payload.operation || activity.operation || activity.kind || '';
  const title = payload.label || actions?.find(action => action.id === operation)?.label || operation || 'Action';
  const state = payload.status || activity.status || '';
  const result = payload.result || activity.receipt?.result || payload.receipt?.result || activity.result || payload.summary;
  const timestamp = activity.createdAt || payload.createdAt || '';
  const signature = JSON.stringify([operation, title, state, timestamp, payload.message, payload.error, result]);
  if (previous && previous.chatId === chatId && previous.signature === signature) {
    previous.activity = activity;
    return previous;
  }
  const card = element('article', { className: 'model-ai-operation', dataset: { state, timestamp } }, [
    textNode('small', state.replaceAll('_', ' ')), textNode('strong', title),
  ]);
  const view = { card, chatId, activity, signature };
  const succeeded = ['succeeded', 'completed'].includes(state);
  if (payload.message && payload.message !== title) card.append(textNode('p', payload.message));
  if (result) {
    card.append(details('Result summary', result));
    const download = succeeded && assistantDownloadLink(result);
    if (download) card.append(download);
  }
  if (succeeded && resultOperations.includes(operation)) {
    const ask = freshLabel ? button(freshLabel) : createIconButton({ icon: 'assistant', label: 'Ask about this result' });
    ask.onclick = () => {
      const activity = view.activity, payload = activity.payload || activity;
      const executionId = payload.executionId || payload.action?.args?.executionId;
      usePrompt(resultPrompt?.({ activity, payload, title, executionId })
        || `Explain the result of ${title} (action ${activity.id}${executionId ? `, execution ${executionId}` : ''}). Use its result tools; if expired, rerun the saved read and tell me the data may have changed.`);
    };
    card.append(ask);
  }
  if (payload.error) card.append(textNode('p', typeof payload.error === 'string' ? payload.error : payload.error.message));
  return view;
}

function permission({ chat, settings }, action) {
  const allowed = chat?.availableActions ?? settings?.actions?.map(item => item.id);
  return allowed?.includes(action) ? actionMode(chat ? chat.modes : settings?.modes, action) : 'disabled';
}

const encoder = new TextEncoder();
const changed = 'The result or conversation changed. Close this window and review the current result again.';

export function explanationButton(options) {
  const launch = button('Explain displayed result', 'model-ai-explain');
  launch.prepend(createIconElement('assistant'));
  launch.setAttribute('aria-haspopup', 'dialog');
  launch.onclick = () => {
    const owner = options.context();
    if (owner.ready && owner.id) openExplanation(options, owner);
  };
  return launch;
}

function explanationDialog(choices, freshLabel) {
  const dialog = element('dialog', { className: 'ui-dialog model-ai-dialog ai-explanation', attrs: { 'aria-label': 'Explain displayed result' } });
  const close = createIconButton({ icon: 'close', label: 'Close explanation' });
  const header = element('header', { className: 'ui-dialog__head' }, [textNode('h2', 'Explain displayed result'), close]);
  const content = element('div', { className: 'ai-explanation-body' });
  const status = element('p', { attrs: { role: 'status' } });
  const submit = button('', 'primary'), stop = button('Stop'), edit = button('Edit'), done = button('Done');
  const actions = element('footer', { className: 'ui-dialog__actions' }, [status, edit, submit, stop, done]);
  const select = element('select', { attrs: { 'aria-label': 'Displayed result' } },
    choices.map(({ label }, index) => element('option', { text: label, attrs: { value: index } })));
  const preview = element('div');
  const question = element('textarea', { attrs: { rows: 2, maxlength: 4000, autocomplete: 'off', spellcheck: 'false' } });
  question.value = 'What stands out in these rows?';
  const provider = textNode('strong', '', 'ai-explanation-provider');
  const policy = textNode('p', '');
  const refresh = button(freshLabel);
  const fresh = element('section', { className: 'ai-explanation-fresh' }, [
    refresh, textNode('p', ''),
  ]);
  const answer = element('section', { className: 'ai-explanation-answer', hidden: true, attrs: { tabindex: -1 } });
  content.append(select, preview, element('label', {}, ['Question', question]), provider, policy, fresh, answer);
  dialog.append(header, content, actions);
  document.body.append(dialog);
  return { dialog, close, content, status, submit, stop, edit, done, select, preview, question, provider, policy, refresh, fresh, answer };
}

// The product owns result selection, provenance and invalidation. The assistant
// owns the conversation and consent. Neither question nor answer enters its log.
function openExplanation({ action, api, choices, context, denied, draft, empty, freshLabel, reload, start, subjectKey }, owner) {
  const choicesAtOpen = choices();
  const { dialog, close, content, status, submit, stop, edit, done, select, preview, question,
    provider, policy, refresh, fresh, answer } = explanationDialog(choicesAtOpen, freshLabel);
  let sample, pending, approval, recovering = false;
  let mode = permission(owner, action);
  const currentChat = () => {
    const next = context();
    return dialog.open && next.ready && next.id === owner.id && next.generation === owner.generation
      && next.chatId === owner.chatId && next.revision === owner.revision
      && next.chat === owner.chat && next.model === owner.model && next.runtime === owner.runtime
      && (!next.chat || (next.chat[subjectKey] === owner.id && next.chat.id && next.chat.providerId === owner.model.providerId
        && next.chat.aiModelId === owner.model.id && !next.chat.pending));
  };
  function current() {
    return currentChat() && mode !== 'disabled' && permission(context(), action) === mode
      && sample?.current() && sample.snapshot[subjectKey] === owner.id;
  }
  function finish(message, clear = true) {
    pending = approval = sample = null;
    if (clear) content.replaceChildren();
    status.textContent = message;
    submit.hidden = stop.hidden = edit.hidden = true;
    close.disabled = done.hidden = false;
    done.focus();
  }
  function present() {
    const { model, runtime, chat } = owner;
    const target = runtime.providers.find(item => item.id === model.providerId);
    provider.textContent = `${model.providerName} · ${model.name} · ${mode === 'ask' ? 'Ask' : 'Automatic'}`;
    policy.textContent = ['The sample and answer stay out of chat history.', privacy(target)].filter(Boolean).join(' ');
    select.disabled = question.readOnly = Boolean(approval || pending);
    close.disabled = Boolean(pending);
    stop.hidden = !pending;
    edit.hidden = !approval || !!pending;
    fresh.hidden = Boolean(approval || pending);
    submit.hidden = Boolean(pending);
    submit.textContent = !chat ? 'Start conversation' : approval ? 'Confirm and send' : mode === 'ask' ? 'Review sharing' : 'Send to provider';
    submit.disabled = !sample || !question.value.trim();
    status.textContent = pending ? 'Waiting for the assistant…'
      : !chat ? 'Start an empty conversation first. No rows will be shared.'
      : approval ? 'Check the question, sample and provider before sending.'
      : mode === 'ask' ? 'Review before the provider receives anything.' : 'Send shares the sample immediately.';
    if (approval && !pending) edit.focus();
  }
  function choose() {
    approval = sample = null;
    preview.replaceChildren();
    const choice = choicesAtOpen[select.selectedIndex];
    refresh.hidden = !choice.refreshPrompt;
    fresh.querySelector('p').textContent = choice.refreshPrompt
      ? 'Draft a fresh source query in chat. Results may differ.'
      : 'For current data, refresh the dashboard, then choose Explain displayed result again.';
    try {
      const selected = choice.prepare();
      if (!selected.current()) return finish(changed);
      sample = selected;
      preview.append(sample.preview());
    } catch (error) {
      preview.append(textNode('p', error.message, 'model-ai-failure'));
    }
    present();
    refresh.disabled = !sample;
  }
  async function recover(message, error) {
    if (!currentChat()) return finish(changed);
    recovering = true;
    pending = approval = sample = null;
    content.replaceChildren();
    stop.hidden = true;
    status.textContent = 'Checking the conversation…';
    try { await reload(); }
    catch (failure) {
      message += ' Reopen the assistant to check the conversation.';
      if (!error || ![401, 403].includes(error.status)) error = failure;
    }
    recovering = false;
    if (!dialog.open) return;
    if (error && context().id === owner.id) denied?.(error);
    finish(message);
  }
  async function cancel() {
    if (!pending) return;
    const { controller, path, body: { expectedRevision, requestId } } = pending;
    pending = null;
    controller.abort();
    stop.disabled = true;
    status.textContent = 'Stopping…';
    try {
      const result = await requestJson(path + '/cancel', { method: 'POST', body: { expectedRevision, requestId } });
      // Early Stop fences one revision. A running turn has also claimed one.
      if (result?.requestId !== requestId || ![expectedRevision + 1, expectedRevision + 2].includes(result.revision)) throw new Error();
      await recover(result.error ? 'Response stopped. Provider shutdown is unconfirmed. No automatic retry.'
        : 'Stopped. No automatic retry.');
    } catch (error) { await recover('Stop could not be confirmed. Check the conversation before trying again.', error); }
  }
  async function send() {
    if (pending || recovering || submit.disabled || submit.hidden) return;
    if (!current()) return finish(changed);
    if (!owner.chat) {
      submit.disabled = close.disabled = select.disabled = refresh.disabled = question.readOnly = true;
      status.textContent = 'Starting a conversation…';
      let created;
      try { created = await start(); } catch (error) {
        if (dialog.open) { denied?.(error); finish('Could not start a conversation. Reopen the assistant to check its status.'); }
        return;
      }
      const next = context();
      if (!dialog.open || !created || next.chat !== created || next.id !== owner.id || next.model?.id !== owner.model.id
        || next.model.providerId !== owner.model.providerId) return finish(changed);
      owner = next;
      mode = permission(next, action);
      if (!current()) return finish(changed);
      refresh.disabled = false;
      present();
      return;
    }
    const { chat, runtime } = owner;
    const acknowledge = chat.providerId === 'opencode';
    if (!approval && acknowledge && !confirmSharing(runtime, chat.providerId, 'this question and displayed sample')) return;
    const body = approval || {
      requestId: crypto.randomUUID(), expectedRevision: chat.revision, text: question.value.trim(), snapshot: sample.snapshot,
      ...(acknowledge && { acknowledgeProviderDataPolicy: true }),
    };
    const valid = () => current() && chat.revision === body.expectedRevision && body.text === question.value.trim();
    if (!valid() || !Number.isSafeInteger(chat.revision) || chat.revision < 1) return finish(changed);
    if (!body.text || body.text.length > 4000 || encoder.encode(JSON.stringify(body)).length > 96 * 1024) {
      return finish('The request exceeds the sharing limit. Try a shorter question or a smaller sample.');
    }
    question.value = body.text;
    const path = `${api}/chats/${encodeURIComponent(chat.id)}`;
    const controller = new AbortController();
    pending = { controller, path, body };
    present();
    stop.focus();
    try {
      const response = await requestJson(path + '/explain', {
        method: 'POST', body, signal: controller.signal, timeoutMs: 120_000,
        // Owner placement can yield before the actual dispatch.
        fetcher(url, options) {
          if (!valid()) throw new Error(changed);
          return fetch(url, options);
        },
      });
      if (controller.signal.aborted) return;
      if (!valid()) return recover(changed);
      if (mode === 'ask' && !approval) {
        if (typeof response?.approval !== 'string' || !response.approval) throw new Error();
        approval = { ...body, approval: response.approval };
        pending = null;
        present();
        return;
      }
      if (response?.requestId !== body.requestId || !Number.isSafeInteger(response.revision) || response.revision !== body.expectedRevision + 2
        || typeof response.answer !== 'string' || !response.answer.trim() || encoder.encode(response.answer).length > 64 * 1024) throw new Error();
      chat.revision = response.revision;
      answer.append(textNode('h3', 'Explanation'), textNode('p', response.answer));
      answer.hidden = false;
      finish('Temporary answer · cleared when you close', false);
      answer.focus();
    } catch (error) {
      if (controller.signal.aborted) return;
      const message = error.status === 403 ? 'Sharing is disabled or access changed. Check permissions before trying again.'
        : error.status === 409 ? changed : 'The explanation could not be confirmed. Nothing was resent.';
      await recover(message, error);
    }
  }
  close.onclick = done.onclick = () => dialog.close();
  dialog.oncancel = event => {
    if (pending || close.disabled) { event.preventDefault(); void cancel(); }
  };
  dialog.onclose = () => {
    pending?.controller.abort();
    pending = approval = sample = null;
    dialog.remove();
  };
  edit.onclick = () => { approval = null; present(); question.focus(); };
  select.onchange = choose;
  question.oninput = () => { submit.disabled = !sample || !question.value.trim(); };
  refresh.onclick = () => {
    if (!current()) return finish(changed);
    dialog.close();
    draft(choicesAtOpen[select.selectedIndex].refreshPrompt);
  };
  submit.onclick = send;
  stop.onclick = cancel;
  done.hidden = true;
  dialog.showModal();
  if (!currentChat()) return finish(changed);
  if (mode === 'disabled') {
    const label = owner.settings?.actions?.find(item => item.id === action)?.label || 'action permissions';
    return finish(`Sharing is disabled. Check “${label}” in Assistant settings.`);
  }
  if (!choicesAtOpen.length) return finish(empty);
  choose();
  select.focus();
}
