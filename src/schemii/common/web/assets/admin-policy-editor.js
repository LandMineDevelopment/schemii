import { element as el } from './dom.js';
import { requestJson } from './http.js';
import { button as btn, dangerButton, label } from './accounts-controls.js';
import { paragraph, record, section } from './admin-components.js';
import { aiScopeLabel, wrappingChoice } from './admin-access.js';
import { policyIdentity as identity, scopeIdentity, policyChanges, policyRequest } from './admin-policy.js';
import { reasoningLabel, reasoningLevels, populateReasoningOptions } from './ai-reasoning.js';

const API = '/api/v1/admin';

export function stagedAi({ kind, subject, getScopes, changed, providers, resources, policies }) {
  let persisted = [...policies],
    draft = [...policies],
    editingPolicy = null,
    pendingSelection = null;
  const node = section(
    kind === 'role' ? 'Role AI access' : 'Direct AI access',
    'Stage one app and database scope per policy. Save this page to apply the changes.',
  );
  const list = el('div', { className: 'account-list' });
  const addArea = el('div', { className: 'admin-ai-composer', hidden: true });
  const providerSelect = el('select', { attrs: { 'aria-label': 'AI connection' } });
  providers.forEach((p) =>
    providerSelect.append(
      el('option', { text: `${p.name}${p.state.connected ? '' : ' · disconnected'}`, attrs: { value: p.path } }),
    ),
  );
  const providerField = wrappingChoice('AI connection', providerSelect);
  const scopeSelect = el('select', { attrs: { 'aria-label': 'App and database scope' } });
  const scopeField = wrappingChoice('App and database scope', scopeSelect);
  const modelSelect = el('select', { attrs: { 'aria-label': 'Allowed model' } });
  const reasoningSelect = el('select', { attrs: { 'aria-label': 'Reasoning level' } });
  const modelField = label('Allowed model', modelSelect),
    reasoningField = label('Reasoning level', reasoningSelect);
  const help = paragraph('');
  help.setAttribute('role', 'status');
  let scopes = [],
    models = [];
  const refresh = () => {
    try {
      scopes = getScopes();
    } catch {
      scopes = [];
    }
    const selectedScope = pendingSelection ? scopeIdentity(pendingSelection) : scopeSelect.value;
    scopeSelect.replaceChildren(
      ...scopes.map((scope) =>
        el('option', { text: aiScopeLabel(scope, resources), attrs: { value: scopeIdentity(scope) } }),
      ),
    );
    if (scopes.some((scope) => scopeIdentity(scope) === selectedScope)) scopeSelect.value = selectedScope;
    else if (editingPolicy && selectedScope) {
      scopeSelect.append(
        el('option', {
          text: `Unavailable · ${aiScopeLabel(editingPolicy, resources)} — choose a scope`,
          attrs: { value: selectedScope, disabled: '' },
        }),
      );
      scopeSelect.value = selectedScope;
    }
    scopeSelect.disabled = !scopes.length;
    if (!scopeSelect.length) scopeSelect.append(el('option', { text: 'No matching permissions', attrs: { value: '' } }));
    scopeField.sync();
    providerField.sync();
    const provider = providers.find((p) => p.path === providerSelect.value);
    const isCodex = provider.path === 'shared-codex';
    models = provider.state.catalogCheckedAt ? provider.state.verifiedModels || [] : [];
    const selectedModel = pendingSelection?.modelId || modelSelect.value;
    modelSelect.replaceChildren(
      ...models.map((model) => el('option', { text: model.name || model.id, attrs: { value: model.id } })),
    );
    if (models.some((model) => model.id === selectedModel)) modelSelect.value = selectedModel;
    else if (editingPolicy && selectedModel && isCodex) {
      modelSelect.append(
        el('option', {
          text: `${selectedModel} · unavailable — choose a model`,
          attrs: { value: selectedModel, disabled: '' },
        }),
      );
      modelSelect.value = selectedModel;
    } else if (models.some((model) => model.id === 'gpt-6-luna')) modelSelect.value = 'gpt-6-luna';
    modelSelect.disabled = !models.length;
    if (!modelSelect.length) modelSelect.append(el('option', { text: 'No verified models', attrs: { value: '' } }));
    updateReasoning(pendingSelection?.reasoningEffort);
    pendingSelection = null;
    modelField.hidden = reasoningField.hidden = !isCodex || (!provider.state.connected && !editingPolicy);
    help.textContent = !scopes.length
      ? 'Grant matching app and database permissions first. Only Schemii supports AI without a database.'
      : !provider.state.connected
      ? 'Connect this provider in AI Connections before adding access.'
      : isCodex && !models.length
      ? 'Verify the models below to enable model selection without leaving this draft.'
      : 'The gateway enforces this exact policy on every AI turn.';
    syncStage();
    add.textContent = editingPolicy ? 'Stage policy changes' : 'Stage AI policy';
    verifyModels.hidden = !isCodex || !provider.state.connected;
    renderPolicies();
  };
  const updateReasoning = (preferred) => {
    populateReasoningOptions(
      reasoningSelect,
      models.find((model) => model.id === modelSelect.value),
      preferred || reasoningSelect.value || 'default',
    );
  };
  function syncStage() {
    const provider = providers.find((item) => item.path === providerSelect.value);
    const model = models.find((item) => item.id === modelSelect.value);
    add.disabled =
      !scopes.some((scope) => scopeIdentity(scope) === scopeSelect.value) ||
      !provider?.state.connected ||
      (provider.path === 'shared-codex' && (!model || !reasoningLevels(model).includes(reasoningSelect.value)));
  }
  function renderPolicies() {
    list.replaceChildren();
    for (const policy of draft) {
      const eligible = scopes.some((scope) => scopeIdentity(scope) === scopeIdentity(policy));
      const provider = providers.find((p) => p.path === policy.path);
      const verified =
        policy.path !== 'shared-codex' || (provider.state.verifiedModels || []).some((m) => m.id === policy.modelId);
      const status = !eligible
        ? 'Inactive — app or database access missing'
        : !provider.state.connected
        ? 'Inactive — connection unavailable'
        : !verified
        ? 'Inactive — model not verified'
        : subject?.disabled
        ? 'Inactive — user disabled'
        : 'Allowed by current draft';
      list.append(
        record(
          `${aiScopeLabel(policy, resources)}`,
          `${provider.name}${policy.modelId ? ` · ${policy.modelId} · ${reasoningLabel(policy.reasoningEffort)}` : ''}`,
          `${status}${persisted.some((p) => identity(p) === identity(policy)) ? '' : ' · Pending addition'}`,
          el('div', { className: 'account-actions' }, [
            btn('Edit policy', () => {
              editingPolicy = policy;
              pendingSelection = policy;
              providerSelect.value = policy.path;
              addArea.hidden = false;
              refresh();
              (modelField.hidden ? providerSelect : modelSelect).focus();
            }),
            dangerButton('Remove policy', () => {
              draft = draft.filter((p) => p !== policy);
              if (editingPolicy === policy) {
                editingPolicy = null;
                addArea.hidden = true;
              }
              changed();
              renderPolicies();
            }),
          ]),
        ),
      );
    }
    for (const policy of persisted.filter((p) => !draft.some((d) => identity(p) === identity(d))))
      list.append(
        record(
          aiScopeLabel(policy, resources),
          `${policy.modelId || 'Zen'} · Pending removal`,
          '',
          btn('Undo removal', () => {
            draft.push(policy);
            changed();
            renderPolicies();
          }),
        ),
      );
    if (!list.children.length) list.append(paragraph('No AI policies in this access set.'));
  }
  const add = btn(
    'Stage AI policy',
    () => {
      syncStage();
      if (add.disabled) return;
      const scope = scopes.find((s) => scopeIdentity(s) === scopeSelect.value);
      if (!scope) return;
      const policy = {
        path: providerSelect.value,
        ...scope,
        ...(providerSelect.value === 'shared-codex'
          ? { modelId: modelSelect.value, reasoningEffort: reasoningSelect.value }
          : {}),
      };
      if (draft.some((p) => p !== editingPolicy && identity(p) === identity(policy))) {
        help.textContent = 'This exact policy is already present.';
        return;
      }
      if (editingPolicy) draft = draft.map((p) => (p === editingPolicy ? policy : p));
      else draft.push(policy);
      editingPolicy = null;
      changed();
      addArea.hidden = true;
      renderPolicies();
      newPolicy.focus();
    },
    true,
  );
  const verifyModels = btn('Verify models', async (event) => {
    const trigger = event.currentTarget;
    trigger.disabled = true;
    help.textContent = 'Verifying models for the installation connection…';
    try {
      const result = await requestJson(`${API}/ai/shared-codex/test`, { method: 'POST' });
      if (!result.connected) throw new Error(result.error || 'The installation connection could not be verified.');
      const provider = providers.find((p) => p.path === 'shared-codex');
      provider.state.verifiedModels = result.models || [];
      provider.state.catalogCheckedAt = result.checkedAt || new Date().toISOString();
      refresh();
      help.textContent = `${provider.state.verifiedModels.length} models verified. Your pending access changes are preserved.`;
    } catch (error) {
      help.textContent = `Model verification failed: ${error.message}`;
    } finally {
      trigger.disabled = false;
    }
  });
  providerSelect.onchange = refresh;
  modelSelect.onchange = () => {
    updateReasoning();
    syncStage();
  };
  scopeSelect.onchange = reasoningSelect.onchange = syncStage;
  addArea.append(
    help,
    el('div', { className: 'admin-field-grid' }, [
      providerField.node,
      scopeField.node,
      modelField,
      reasoningField,
    ]),
    el('div', { className: 'account-actions' }, [
      verifyModels,
      btn('Cancel policy', () => {
        addArea.hidden = true;
        editingPolicy = null;
        pendingSelection = null;
        newPolicy.focus();
      }),
      add,
    ]),
  );
  const newPolicy = btn(
    'Add AI policy',
    () => {
      editingPolicy = null;
      pendingSelection = null;
      scopeSelect.replaceChildren();
      modelSelect.replaceChildren();
      reasoningSelect.replaceChildren();
      addArea.hidden = false;
      refresh();
      providerSelect.focus();
    },
    false,
    'add',
  );
  node.append(list, newPolicy, addArea);
  refresh();
  return {
    node,
    refresh,
    validate() {
      if (!addArea.hidden) {
        throw new Error('Stage or cancel the open AI policy before saving this page.');
      }
      const allowed = getScopes();
      for (const policy of draft.filter((p) => !persisted.some((old) => identity(old) === identity(p)))) {
        if (!allowed.some((scope) => scopeIdentity(scope) === scopeIdentity(policy)))
          throw new Error(
            `The pending AI policy for ${aiScopeLabel(
              policy,
              resources,
            )} no longer has matching app/database access. Remove it or restore access before saving.`,
          );
      }
    },
    async save(id) {
      const { removals, additions } = policyChanges(persisted, draft);
      try {
        for (const policy of removals) {
          const request = policyRequest(policy, kind, id, true);
          await requestJson(request.url, request.options);
          persisted = persisted.filter((p) => identity(p) !== identity(policy));
        }
        for (const policy of additions) {
          const request = policyRequest(policy, kind, id);
          await requestJson(request.url, request.options);
          persisted.push(policy);
        }
      } finally {
        renderPolicies();
      }
    },
  };
}
