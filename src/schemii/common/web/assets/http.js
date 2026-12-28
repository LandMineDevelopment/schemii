import { loginUrl } from './login-return.js';
import { observeRouting, placement } from './placement.js';

export function ownerAction(path, method, body, signal, fetcher = globalThis.fetch) {
  return placement(path, method, body, intent => requestJson('/api/v1/common/placements', {
    method: 'POST', body: intent, signal, fetcher,
  }));
}

export const DEFAULT_REQUEST_TIMEOUT_MS = 10_000;

export class ApiError extends Error {
  constructor(message, { status = 0, code = "request_failed", requestId = null, retryable = false, retryAfter = null, details = {} } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
    this.retryable = retryable;
    this.retryAfter = retryAfter;
    this.details = details;
  }
}

export async function requestJson(path, {
  method = "GET",
  control = null,
  keepalive = false,
  body,
  signal = null,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  fetcher = globalThis.fetch,
} = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";

  const controller = new AbortController();
  let timedOut = false;
  const cancel = () => controller.abort(signal?.reason);
  if (signal?.aborted) cancel();
  else signal?.addEventListener("abort", cancel, { once: true });
  const timeout = Number.isFinite(timeoutMs) && timeoutMs > 0
    ? globalThis.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs)
    : null;

  try {
    if (control) headers["Query-Control"] = await control.reserve(path, method);
    const dispatch = await ownerAction(path, method, body, controller.signal, fetcher);
    controller.signal.throwIfAborted();
    control?.ensureActive();
    if (dispatch && path.includes('?') && /\/(?:results\/|reads\/|ai\/chats\/[^/]+\/activity\?)/.test(path)) {
      headers['Query-Page'] = path.slice(path.indexOf('?') + 1);
    }
    const response = await fetcher(dispatch || path, {
      method: dispatch ? "POST" : method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin", keepalive,
      cache: "no-store",
      signal: controller.signal,
    });
    observeRouting(response);
    if (response.status === 204) return null;
    let document = null;
    try {
      document = await response.json();
    } catch {
      if (response.ok) {
        throw new ApiError("The server returned an unreadable response", {
          status: response.status,
          code: "invalid_response",
          requestId: response.headers.get("x-request-id"),
        });
      }
    }

    if (!response.ok) {
      if (response.status === 401 && !path.startsWith('/api/v1/auth/') && globalThis.location?.pathname !== '/login') {
        globalThis.location?.replace(loginUrl());
      }
      const envelope = document?.error;
      const guidance = {
        owner_unavailable: "The database owner is unavailable. Refresh the source to reconnect.",
        route_conflict: "The request expired or was already received. Check its status before starting another.",
        target_operation_unsupported: "This database does not support this action.",
      }[envelope?.code];
      throw new ApiError(guidance || envelope?.message || "The request could not be completed", {
        status: response.status,
        code: envelope?.code || "request_failed",
        requestId: envelope?.requestId || response.headers.get("x-request-id"),
        retryable: Boolean(envelope?.retryable),
        retryAfter: response.headers.get("Retry-After"),
        details: envelope?.details && typeof envelope.details === "object" ? envelope.details : {},
      });
    }
    return document;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (controller.signal.aborted) {
      throw new ApiError(timedOut ? "The active server took too long to respond" : "The request was cancelled", {
        code: timedOut ? "request_timeout" : "request_cancelled",
        details: { cause: error instanceof Error ? error.name : "AbortError" },
        retryable: timedOut,
      });
    }
    throw new ApiError("The active server could not be reached", {
      code: "network_error",
      details: { cause: error instanceof Error ? error.name : "NetworkError" },
      retryable: true,
    });
  } finally {
    if (timeout !== null) globalThis.clearTimeout(timeout);
    signal?.removeEventListener("abort", cancel);
  }
}

// Keep profile verification outside the mutable account request. The server
// consumes fresh proofs only when rights increase and can always revoke offline.
export async function verifyFileGrants(ids, signal) {
  for (const id of ids) {
    signal.throwIfAborted();
    const action = await ownerAction('/api/v1/common/verify-grant', 'POST', { id }, signal);
    if (action) await requestJson(action, { method: 'POST', signal });
  }
}
