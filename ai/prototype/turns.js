import { reasoningLevels } from './reasoning.js';
import { CredentialVault, TurnRunner, TurnError, providers } from './runtime.js';
import { discoverModels } from './model-discovery.js';

const identity = (owner, id) => JSON.stringify([owner, id]);
const validId = value => typeof value === 'string' && value.length > 0 && value.length <= 128;
export const refreshProviders = ['openai-codex', 'openai'];
const supported = [...refreshProviders, 'opencode'];
const maxima = { maxConcurrent: 1000, maxPerOwner: 1000, timeoutMs: 3600000,
  contextBytes: 8 * 1024 * 1024, responseBytes: 8 * 1024 * 1024 };

// The previous generation is still finishing. This request never entered
// the vault, so its private terminal can prove the submitted value is intact.
function overlap({ generation, credential }) {
  const limit = { name: 'credential_overlap_guard', configured: 1, observed: 1 };
  return { type: 'error', code: 'busy', message: new TurnError('busy').message, limit, generation, credential };
}

export function supportedModels() {
  return { models: supported.flatMap(providerId => providers[providerId]().getModels().map(model => ({
    providerId, id: model.id, name: model.name, contextWindow: model.contextWindow,
    maxOutputTokens: model.maxTokens, reasoningLevels: reasoningLevels(model),
  }))) };
}

export class TurnService {
  #turns = new Map();
  #identities = new Map();
  #recentRemovals = new Map();

  constructor({ vault = new CredentialVault(), runner, providerIds = supported,
    discover = discoverModels } = {}) {
    this.vault = vault;
    this.runner = runner ?? new TurnRunner({ vault });
    this.providerIds = providerIds;
    this.discover = discover;
  }

  #earlyCancellation(key, generation) {
    if (generation > (this.#recentRemovals.get(key)?.generation ?? 0)) return;
    const error = new TurnError('cancelled');
    return { type: 'error', code: error.code, message: error.message, generation };
  }

  async refreshModels(input, { signal } = {}) {
    const { owner, credentialId, providerId, credential, generation } = input;
    if (![owner, credentialId].every(validId) || !refreshProviders.includes(providerId)
      || !credential || typeof credential !== 'object' || Array.isArray(credential)
      || !Number.isSafeInteger(generation) || generation < 1
      || Buffer.byteLength(JSON.stringify(credential)) > 64 * 1024) throw new TurnError('invalid_request');
    const key = identity(owner, credentialId);
    const cancelled = this.#earlyCancellation(key, generation);
    if (cancelled) return cancelled;
    if (this.#identities.has(key)) return overlap(input);
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    this.#identities.set(key, { controller, generation });
    let terminal;
    let updated;
    try {
      await this.vault.put(owner, credentialId, providerId, credential);
      controller.signal.throwIfAborted();
      const models = await this.discover({ vault: this.vault, owner, credentialId,
        providerId, signal: controller.signal });
      controller.signal.throwIfAborted();
      terminal = { type: 'result', models };
    } catch (error) {
      const safe = controller.signal.aborted ? new TurnError('cancelled')
        : error instanceof TurnError ? error : new TurnError('provider_failed');
      terminal = { type: 'error', code: safe.code, message: safe.message };
    } finally {
      // Discovery may rotate OAuth even when the catalog request fails. Return
      // that credential to the app's generation fence before forgetting it.
      try { updated = await this.vault.read(owner, credentialId, providerId); }
      finally {
        this.vault.clearIdentity(owner, credentialId);
        this.#identities.delete(key);
        signal?.removeEventListener('abort', abort);
        controller.abort();
      }
    }
    return { ...terminal, generation, credential: updated };
  }

  async run(input, { signal, emit }) {
    const { owner, turnId, credentialId, providerId, modelId, credential, generation, limits = {} } = input;
    if (![owner, turnId, credentialId, modelId].every(validId) || !this.providerIds.includes(providerId)
      || !credential || typeof credential !== 'object' || Array.isArray(credential)
      || !Number.isSafeInteger(generation) || generation < 1
      || !input.context || typeof input.context !== 'object' || Array.isArray(input.context)
      || !Array.isArray(input.context.messages) || !Array.isArray(input.context.tools ?? [])
      || !limits || typeof limits !== 'object' || Array.isArray(limits)
      || Object.entries(limits).some(([key, value]) => !Object.hasOwn(maxima, key)
        || !Number.isSafeInteger(value) || value < 1 || value > maxima[key])
      || Buffer.byteLength(JSON.stringify(credential)) > 64 * 1024) {
      throw new TurnError('invalid_request');
    }
    const key = identity(owner, turnId);
    const credentialKey = identity(owner, credentialId);
    const cancelled = this.#earlyCancellation(credentialKey, generation);
    if (cancelled) return emit(cancelled);
    if (this.#turns.has(key) || this.#identities.has(credentialKey)) return emit(overlap(input));
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    this.#turns.set(key, controller);
    this.#identities.set(credentialKey, { controller, generation });
    let terminal;
    try {
      await this.vault.put(owner, credentialId, providerId, credential);
      controller.signal.throwIfAborted();
      const result = await this.runner.run({ ...input, signal: controller.signal,
        onText: text => emit({ type: 'text', text }) });
      controller.signal.throwIfAborted();
      terminal = { type: 'result', ...result };
    } catch (error) {
      const safe = controller.signal.aborted ? new TurnError('cancelled')
        : error instanceof TurnError ? error : new TurnError('provider_failed');
      terminal = { type: 'error', code: safe.code, message: safe.message, limit: safe.limit };
    } finally {
      // OAuth refresh can occur before a failed or cancelled inference. Persist its
      // replacement through the private terminal event, then forget the entire scope.
      const updated = await this.vault.read(owner, credentialId, providerId);
      this.vault.clearIdentity(owner, credentialId);
      this.#turns.delete(key);
      this.#identities.delete(credentialKey);
      signal?.removeEventListener('abort', abort);
      controller.abort();
      if (terminal) await emit({ ...terminal, generation, credential: updated });
    }
  }

  cancel({ owner, turnId }) {
    if (!validId(owner) || !validId(turnId)) throw new TurnError('invalid_request');
    const controller = this.#turns.get(identity(owner, turnId));
    if (!controller) throw new TurnError('not_found');
    controller.abort();
    return { status: 'cancelled' };
  }

  remove({ owner, credentialId, generation }) {
    if (!validId(owner) || !validId(credentialId)
      || !Number.isSafeInteger(generation) || generation < 1) throw new TurnError('invalid_request');
    const key = identity(owner, credentialId);
    // The removal can overtake a request still uploading its body. Keep only
    // the cutoff beyond the server's 15s request timeout and its sweep interval.
    const previous = this.#recentRemovals.get(key);
    if (generation > (previous?.generation ?? 0)) {
      clearTimeout(previous?.timer);
      const timer = setTimeout(() => this.#recentRemovals.delete(key), 60_000).unref();
      this.#recentRemovals.set(key, { generation, timer });
    }
    const active = this.#identities.get(key);
    if (active && active.generation <= generation) active.controller.abort();
    return { status: 'cancelled' };
  }
}
