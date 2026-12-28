import { createServer } from 'node:http';
import { timingSafeEqual, createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { once } from 'node:events';
import { createLoginService, LoginError } from './login.js';
import { TurnService, supportedModels, refreshProviders } from './turns.js';
import { TurnError } from './runtime.js';
import { PiMember } from './member.js';

const statuses = { invalid_request: 400, unauthorized: 401, not_found: 404,
  busy: 429, body_too_large: 413, internal_error: 500 };
const digest = value => createHash('sha256').update(value).digest();

export function createHandler({ secret, member, service = createLoginService(), turns = new TurnService() }) {
  if (typeof secret !== 'string' || !secret.trim()) throw new Error('A sidecar password is required');
  const expected = digest(`Bearer ${secret.trim()}`);
  const models = member && supportedModels().models.map(({ providerId, id }) => [providerId, id]);
  return async (request, response) => {
    let claim;
    const send = (status, body) => {
      response.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
      response.end(JSON.stringify(body));
    };
    try {
      const authorization = request.headers.authorization;
      if (typeof authorization !== 'string' || !timingSafeEqual(digest(authorization), expected)) {
        throw new LoginError('unauthorized');
      }
      if (request.method === 'GET' && request.url === '/health') return send(200, { status: 'ok' });
      if (member && request.method === 'GET' && request.url === '/runtime') {
        return send(200, member.offer(service.capacity, models, refreshProviders));
      }
      if (request.headers['x-schemii-pi'] !== member?.identity) {
        return send(409, { error: 'runtime_changed' });
      }
      if (request.method === 'GET' && request.url === '/models') {
        if (member?.draining) throw new LoginError('busy');
        return send(200, supportedModels());
      }
      const route = { '/logins': 'start', '/logins/status': 'status', '/logins/cancel': 'cancel' };
      const turnRoutes = ['/turns', '/turns/cancel', '/credentials/remove', '/models/refresh'];
      if (member) {
        if (['/turns/cancel', '/credentials/remove', '/logins/cancel'].includes(request.url)) {
          throw new LoginError('not_found');
        }
        turnRoutes.push('/claims', '/claims/stop');
      }
      if (request.method !== 'POST' || (!Object.hasOwn(route, request.url) && !turnRoutes.includes(request.url))) throw new LoginError('not_found');
      if (request.headers['content-type']?.split(';')[0].trim() !== 'application/json') throw new LoginError('invalid_request');
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += Buffer.byteLength(chunk);
        if (size > (request.url === '/turns' ? 10 * 1024 * 1024
          : request.url === '/models/refresh' ? 96 * 1024 : 16 * 1024)) throw new LoginError('body_too_large');
        chunks.push(Buffer.from(chunk));
      }
      let input;
      try { input = JSON.parse(Buffer.concat(chunks).toString('utf8')); }
      catch { throw new LoginError('invalid_request'); }
      if (!input || Array.isArray(input) || typeof input !== 'object') throw new LoginError('invalid_request');
      if (request.url === '/claims') {
        const slot = member.claim(input, service.capacity);
        if (!slot) throw new LoginError('busy');
        return send(200, slot);
      }
      if (request.url === '/claims/stop') {
        const result = member.stop(input, service);
        if (!result) throw new LoginError('not_found');
        return send(200, result);
      }
      if (member && ['/turns', '/models/refresh', '/logins'].includes(request.url)) {
        claim = member.start(request.url, input);
        if (!claim) return send(409, { error: 'claim_missing' });
        const { operationId } = input;
        delete input.operationId;
        if (request.url === '/logins') return send(200, service.start(input, operationId));
      }
      if (request.url === '/turns/cancel') return send(200, turns.cancel(input));
      if (request.url === '/credentials/remove') return send(200, turns.remove(input));
      if (request.url === '/models/refresh') {
        const controller = claim?.controller ?? new AbortController();
        const disconnected = () => controller.abort();
        response.on('close', disconnected);
        try { return send(200, await turns.refreshModels(input, { signal: controller.signal })); }
        finally { response.off('close', disconnected); }
      }
      if (request.url === '/turns') {
        const controller = claim?.controller ?? new AbortController();
        const disconnected = () => controller.abort();
        response.on('close', disconnected);
        response.writeHead(200, { 'Content-Type': 'application/x-ndjson', 'Cache-Control': 'no-store',
          'X-Accel-Buffering': 'no' });
        let textWireBytes = 0;
        const configuredBytes = input.limits?.responseBytes;
        // A one-byte text delta has a 26-byte NDJSON envelope. Allow framing and
        // JSON escaping without lowering the actual text budget for fine streams.
        const wireBudget = 32 * (Number.isSafeInteger(configuredBytes) && configuredBytes > 0
          ? Math.min(configuredBytes, 8 * 1024 * 1024) : 256 * 1024) + 65536;
        const write = async event => {
          if (response.destroyed) return;
          const line = JSON.stringify(event) + '\n';
          if (event.type === 'text') {
            textWireBytes += Buffer.byteLength(line);
            if (textWireBytes > wireBudget) throw new TurnError('response_too_large');
          }
          if (!response.write(line)) {
            await once(response, 'drain', { signal: AbortSignal.any([
              controller.signal, AbortSignal.timeout(10000),
            ]) });
          }
        };
        // Send first text immediately. Fold only bursts already available in
        // this event-loop turn, flushing before a terminal event or backpressure.
        let pending = '', pendingBytes = 0, scheduled, draining;
        const flush = () => {
          clearImmediate(scheduled);
          scheduled = undefined;
          const text = pending;
          pending = '';
          pendingBytes = 0;
          if (text) return write({ type: 'text', text });
        };
        const emit = async event => {
          if (draining) {
            const ready = draining;
            draining = undefined;
            await ready;
          }
          if (event.type !== 'text' || !textWireBytes) {
            if (pending) await flush();
            return write(event);
          }
          pending += event.text;
          pendingBytes += Buffer.byteLength(event.text);
          if (pendingBytes >= 4096) return flush();
          scheduled ??= setImmediate(() => {
            draining = flush();
            // A disconnected or stalled reader must also stop a quiet provider.
            draining?.catch(() => controller.abort());
          });
        };
        try {
          await turns.run(input, { signal: controller.signal, emit });
        } catch (error) {
          const safe = error instanceof TurnError ? error : new TurnError('provider_failed');
          await emit({ type: 'error', code: safe.code, message: safe.message, limit: safe.limit });
        } finally {
          clearImmediate(scheduled);
          response.off('close', disconnected);
          response.end();
        }
        return;
      }
      return send(200, service[route[request.url]](input));
    } catch (error) {
      const code = (error instanceof LoginError || error instanceof TurnError) && Object.hasOwn(statuses, error.code) ? error.code : 'internal_error';
      if (!response.headersSent && !response.destroyed) send(statuses[code], { error: code });
    } finally { claim?.release(); }
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const secret = await readFile(process.env.SCHEMII_PI_PASSWORD_FILE || '/run/secrets/opencode_password', 'utf8');
    const member = PiMember.fromEnv(process.env);
    const server = createServer(createHandler({ secret, member }));
    if (member) process.on('SIGUSR2', () => member.drain());
    server.requestTimeout = 15_000;
    server.headersTimeout = 10_000;
    server.on('error', () => { process.stderr.write('Pi sidecar failed to start.\n'); process.exitCode = 1; });
    server.listen(4097, '0.0.0.0');
  } catch {
    process.stderr.write('Pi sidecar configuration could not be loaded.\n');
    process.exitCode = 1;
  }
}
