import { element as el } from './dom.js';
import { requestJson } from './http.js';
import { button, dangerButton, field, formWithSubmit, icon, link } from './accounts-controls.js';
import { PROVIDERS } from './admin-data.js';
import { confirmAction } from './confirmation.js';

const ADMIN = '/api/v1/admin';

// Each connection can load, fail or refresh without replacing its sibling's draft.
export function providerPanels(signal, access) {
  const panels = el('div', { className: 'admin-providers' });
  for (const { path, name } of PROVIDERS) {
    const render = path === 'zen' ? zenAdministration : sharedCodexAdministration;
    const host = el('div');
    panels.append(host);
    // Take ownership before the operation, not when its response arrives.
    let generation = 0;
    function begin() {
      const ticket = ++generation;
      const current = () => !signal.aborted && ticket === generation;
      return { current, reload: message => current() && load(message) };
    }
    // A write supersedes any earlier test. No test or second write may
    // invalidate its refresh while the server is changing the credential.
    async function write(method, body, message) {
      if (signal.aborted || access.pending(path)) return;
      const { current, reload } = begin();
      const controls = host.querySelectorAll('button, input');
      for (const control of controls) control.disabled = true;
      try {
        await access.write(path, method, body, message);
        await reload(message);
      } catch (error) {
        if (current()) throw error;
      } finally {
        if (current()) for (const control of controls) control.disabled = false;
      }
    }
    async function load(message = '') {
      if (signal.aborted) return;
      const { current } = begin();
      const pending = access.pending(path);
      let failure;
      if (pending) {
        host.replaceChildren(el('p', { text: `Saving ${name}…`, attrs: { role: 'status' } }));
        try {
          message = await pending;
        } catch (error) {
          failure = error;
        }
        if (!current()) return;
      }
      host.replaceChildren(el('p', { text: `Loading ${name}…`, attrs: { role: 'status' } }));
      const state = await access.read(path, signal).catch(error => ({ error }));
      if (!current()) return;
      const panel = render(state, begin, write);
      host.replaceChildren(panel);
      if (failure) panel.prepend(el('p', {
        text: `Could not update ${name}: ${failure.message}`, className: 'account-error', attrs: { role: 'alert' },
      }));
      if (message) panel.prepend(el('p', { text: message, className: 'account-message', attrs: { role: 'status' } }));
    }
    void load();
  }
  return panels;
}

function zenAdministration(zen, begin, write) {
  const panel = el('section', { className: 'account-panel', attrs: { 'aria-labelledby': 'zen-administration-title' } }, [
    el('h2', { text: 'OpenCode Zen for this installation', attrs: { id: 'zen-administration-title' } }),
    el('p', { text: 'Share an encrypted installation key. People with a Zen policy can use it without seeing the key.' }),
  ]);
  panel.querySelector('h2').prepend(icon('key'));
  if (zen.error) {
    panel.append(
      el('p', {
        className: 'account-error',
        text: `Zen administration could not be loaded: ${zen.error.message}`,
        attrs: { role: 'alert' },
      }),
      button('Retry loading Zen settings', () => begin().reload()),
    );
    return panel;
  }

  const key = field(zen.connected ? 'Replace Zen API key' : 'Zen API key', { type: 'password', maxLength: 16384 });
  key.input.spellcheck = false;
  const connectionStatus = el('p', {
    className: zen.connected ? 'account-message' : 'account-inline-status',
    text: zen.connected ? 'Installation key stored. Its value is never displayed.' : 'No installation key stored.',
  });
  const keyForm = formWithSubmit(
    zen.connected ? 'Replace installation key' : 'Save installation key',
    async () => {
      try {
        const apiKey = key.input.value.trim();
        if (!apiKey) throw new Error('Enter a Zen API key.');
        await write('PUT', { apiKey }, 'Zen key saved.');
      } finally {
        key.input.value = '';
      }
    },
    [
      key.node,
      el('p', { text: 'Create a key in your OpenCode account.' }),
      el('a', {
        className: 'ui-button',
        text: 'Get a Zen API key',
        attrs: { href: 'https://opencode.ai/auth', target: '_blank', rel: 'noopener noreferrer' },
      }),
    ],
    { reset: true },
  );
  keyForm.classList.add('account-ai-key-form');
  const keyActions = el('div', { className: 'account-actions' }, [keyForm]);
  if (zen.connected)
    keyActions.append(
      dangerButton('Remove installation key', () =>
        confirmAction({
          title: 'Remove installation Zen key?',
          message: 'Zen will stop working for everyone on this installation.',
          details: 'Existing grants remain saved. Add a new key to restore access to granted users.',
          confirmLabel: 'Remove key',
          onConfirm: () => write('DELETE', undefined, 'Zen key removed.'),
        }),
      ),
    );
  const keyDetails = el('details', {}, [
    el('summary', { text: zen.connected ? 'Replace or remove connection' : 'Connect OpenCode Zen' }),
    keyActions,
  ]);
  panel.append(connectionStatus, keyDetails);

  return panel;
}
function sharedCodexAdministration(shared, begin, write) {
  const panel = el(
    'section',
    { className: 'account-panel', attrs: { 'aria-labelledby': 'shared-codex-administration-title' } },
    [
      el('h2', { text: 'Shared ChatGPT Codex for this installation', attrs: { id: 'shared-codex-administration-title' } }),
      el('p', {
        text: 'Share your ChatGPT Codex sign-in through an encrypted connection. People receive only the models you grant.',
      }),
    ],
  );
  panel.querySelector('h2').prepend(icon('assistant'));
  if (shared.error) {
    panel.append(
      el('p', {
        className: 'account-error',
        text: `Shared Codex administration could not be loaded: ${shared.error.message}`,
        attrs: { role: 'alert' },
      }),
      button('Retry loading shared Codex settings', () => begin().reload()),
    );
    return panel;
  }
  panel.append(
    el('p', {
      className: shared.connected ? 'account-message' : 'account-inline-status',
      attrs: { role: 'status' },
      text: shared.connected
        ? 'Installation connection stored. Granted people can use their assigned Codex model without their own sign-in.'
        : 'No installation connection stored.',
    }),
  );
  const verified = shared.verifiedModels || [];
  const catalog = el('p', {
    className: 'account-inline-status',
    text: shared.catalogCheckedAt
      ? `Verified for this account: ${
          verified.length ? verified.map((model) => model.name || model.id).join(', ') : 'No supported Codex models'
        }.`
      : `Supported model catalog (unverified): ${
          (shared.models || []).map((model) => model.name || model.id).join(', ') || 'Unavailable'
        }. Test the shared connection before granting access.`,
  });
  panel.append(
    shared.catalogCheckedAt
      ? catalog
      : el('details', {}, [el('summary', { text: 'Supported models · unverified' }), catalog]),
  );
  const testStatus = el('p', { className: 'account-inline-status', attrs: { role: 'status' } });
  if (shared.connected)
    panel.append(
      button('Test shared Codex connection', async (event) => {
        const trigger = event.currentTarget;
        if (trigger.disabled) return;
        trigger.disabled = true;
        const { current, reload } = begin();
        testStatus.textContent = 'Checking available Codex models…';
        try {
          const result = await requestJson(`${ADMIN}/ai/shared-codex/test`, { method: 'POST' });
          if (!current()) return;
          const models = result.models || [];
          testStatus.textContent = result.connected
            ? `Connection verified. ${models.length} ${models.length === 1 ? 'model' : 'models'} available.`
            : `Connection unavailable: ${result.error || 'Codex sign-in could not be verified.'}`;
          if (result.connected) {
            await reload(testStatus.textContent);
          }
        } catch (error) {
          if (current()) testStatus.textContent = `Connection test failed: ${error.message}`;
        } finally {
          if (current()) trigger.disabled = false;
        }
      }),
      testStatus,
    );
  const credentialActions = el('div', { className: 'account-actions' });
  if (shared.sourceConnected) {
    credentialActions.append(
      button(
        shared.connected ? 'Replace shared Codex connection' : 'Share my Codex sign-in',
        async () => {
          testStatus.textContent = '';
          try {
            await write('PUT', {}, 'Shared Codex connection saved.');
          } catch (error) {
            panel.append(
              el('p', {
                className: 'account-error',
                text: `Could not share Codex sign-in: ${error.message}`,
                attrs: { role: 'alert' },
              }),
            );
          }
        },
        !shared.connected,
      ),
    );
  } else {
    panel.append(
      el('p', {
        className: 'account-inline-status',
        text: 'Connect your personal Codex account first. Return here to share that sign-in with this installation.',
      }),
    );
    credentialActions.append(link('Set up personal Codex', '/ai-prototype#admin'));
  }
  if (shared.connected)
    credentialActions.append(
      dangerButton('Remove shared Codex connection', () =>
        confirmAction({
          title: 'Remove shared Codex connection?',
          message: 'Shared Codex will stop working for everyone on this installation.',
          details: 'Existing grants remain saved. Share a new Codex sign-in to restore access to granted people.',
          confirmLabel: 'Remove connection',
          onConfirm: () => {
            testStatus.textContent = '';
            return write('DELETE', undefined, 'Shared Codex connection removed.');
          },
        }),
      ),
    );
  panel.append(credentialActions);

  return panel;
}
