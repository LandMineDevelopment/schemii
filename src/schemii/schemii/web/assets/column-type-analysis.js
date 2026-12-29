// This is an optimization for inspector requests, never migration authorization.
// Only recognize unqualified builtins; custom/quoted types retain exact identity.
export function columnTypeKey(value) {
  const exact = String(value ?? "").trim();
  const source = exact.toLowerCase().replace(/\s+/g, " ");
  const aliases = {
    int2: "smallint", int: "integer", int4: "integer", int8: "bigint",
    float4: "real", float8: "double precision", bool: "boolean",
    decimal: "numeric", varchar: "character varying",
    timestamptz: "timestamp with time zone", timetz: "time with time zone",
  };
  const match = /^(smallint|int2|integer|int|int4|bigint|int8|real|float4|double precision|float8|boolean|bool|numeric|decimal|varchar|character varying|text|uuid|json|jsonb|bytea|date|timestamp|timestamptz|time|timetz)(\s*\(\s*\d+\s*(?:,\s*-?\d+\s*)?\))?( with(?:out)? time zone)?((?:\s*\[\s*\])*)$/.exec(source);
  if (!match) return `exact:${exact}`;
  let base = aliases[match[1]] || match[1];
  let modifier = (match[2] || "").replace(/\s/g, "");
  if (base === "numeric" && /^\(\d+\)$/.test(modifier)) modifier = modifier.replace(")", ",0)");
  if (["timestamp", "time"].includes(base)) base += match[3] || " without time zone";
  else if (match[3]) return `exact:${exact}`;
  if (/^(timestamp|time) (with|without) time zone$/.test(base) && !modifier) modifier = "(6)";
  return `builtin:${base}${modifier}${match[4].replace(/\s/g, "")}`;
}

export function supportsIdentity(type) {
  const source = String(type ?? "").trim();
  if (["builtin:smallint", "builtin:integer", "builtin:bigint"].includes(columnTypeKey(source))) return true;
  // Schema-qualified and quoted builtins use PostgreSQL's internal names.
  const name = source.replace(/"(pg_catalog|int[248])"/g, "$1");
  return /^(?:pg_catalog\s*\.\s*)?int[248]$/i.test(name);
}

/** A pending row stays in the queue until we have a result for its current type. */
export function createColumnTypeAnalysis({
  workspaceId, design, loadHistory, analyze, isActive, onStatus = () => {},
  setTimer = callback => setTimeout(callback, 300), clearTimer = clearTimeout,
}) {
  const pending = new Set();
  let historyLoaded = false;
  let matchesBaseline = false;
  let timer = null;
  let request = null;
  let disposed = false;
  let stopped = false;
  let failure = null;
  const active = () => !disposed && isActive();
  const needsCheck = entry => entry.sourceType === undefined
    || (entry.sourceType !== null && columnTypeKey(entry.sourceType) !== columnTypeKey(entry.targetType));

  function publish() {
    if (!active()) return;
    // Reverting every edit clears the message. Respect Stop on subsequent
    // edits in this editor until the analyst explicitly restarts checking.
    if (!pending.size) failure = null;
    onStatus({ baseline: !historyLoaded, remaining: pending.size, stopped: stopped && pending.size > 0, error: failure });
  }

  function cancel() {
    if (timer !== null) clearTimer(timer);
    timer = null;
    request?.controller.abort();
    request = null;
  }

  function schedule() {
    if (!pending.size) cancel();
    publish();
    if (!active() || !pending.size || stopped || failure || request || timer !== null) return;
    timer = setTimer(() => { timer = null; void drain(); });
  }

  function ready(entry, analysis) {
    pending.delete(entry);
    if (entry.isActive()) entry.onChange({ status: analysis?.requiresConversion ? "conversion-required" : "ready", analysis });
  }

  function applyHistory(history) {
    matchesBaseline = history.designRevision === design?.revision
      && history.baseline?.kind === "postgresql"
      && Boolean(design?.fingerprint)
      && history.baseline.fingerprint === design.fingerprint;
    historyLoaded = true;
    if (!matchesBaseline) return;
    for (const entry of pending) {
      entry.sourceType = entry.originalType;
      if (!needsCheck(entry)) ready(entry);
    }
  }

  function pause(error = null) {
    cancel();
    failure = error;
    stopped = !error;
    for (const entry of pending) {
      if (entry.isActive()) entry.onChange({ status: stopped ? "stopped" : "unavailable" });
    }
    publish();
  }

  async function drain() {
    while (active() && pending.size && !request && !stopped && !failure) {
      const entry = historyLoaded ? pending.values().next().value : null;
      if (entry && !entry.isActive()) {
        pending.delete(entry);
        publish();
        continue;
      }
      // An abort can outlive its replacement. Only this request's own signal
      // can tell us whether it may still publish or advance the queue.
      const controller = new AbortController();
      const { signal } = controller;
      request = { entry, controller };
      try {
        const result = entry
          ? await analyze(workspaceId, { columnId: entry.columnId, targetType: entry.targetType }, { signal })
          : await loadHistory(workspaceId, { signal });
        if (signal.aborted || !active()) return;
        if (entry) {
          entry.sourceType = result.sourceType;
          ready(entry, result);
        } else applyHistory(result);
      } catch (error) {
        if (signal.aborted || !active()) return;
        if (!entry || entry.isActive()) {
          request = null;
          pause(error?.code === "request_cancelled" || error?.name === "AbortError" ? null : error);
          return;
        }
        pending.delete(entry);
      }
      request = null;
      publish();
    }
  }

  function add({ columnId, targetType, originalType = targetType, isActive: rowActive, onChange }) {
    const entry = { columnId, originalType, sourceType: matchesBaseline ? originalType : undefined, isActive: rowActive, onChange };
    let removed = false;
    function select(value) {
      if (removed || !active() || columnTypeKey(value) === columnTypeKey(entry.targetType)) return;
      if (request?.entry === entry) cancel();
      entry.targetType = value;
      if (needsCheck(entry)) pending.add(entry);
      else pending.delete(entry);
      const status = stopped ? "stopped" : failure ? "unavailable" : "pending";
      if (rowActive()) onChange({ status: pending.has(entry) ? status : "ready" });
      schedule();
    }
    select(targetType);
    return {
      select,
      dispose() {
        removed = true;
        if (request?.entry === entry) cancel();
        if (pending.delete(entry)) schedule();
      },
    };
  }

  return {
    add, active,
    stop() {
      if (active() && pending.size && !failure && !stopped) pause();
    },
    retry() {
      if (!active() || !(failure || stopped)) return;
      failure = null;
      stopped = false;
      for (const entry of pending) if (entry.isActive()) entry.onChange({ status: "pending" });
      schedule();
    },
    dispose() {
      disposed = true;
      cancel();
      pending.clear();
    },
  };
}

export function conversionCheckMessage({ baseline, remaining, stopped, error }) {
  if (!remaining) return "";
  const subject = baseline ? "Baseline lookup" : "Conversion checks";
  if (stopped) return baseline ? "Baseline lookup stopped" : `Conversion checks stopped · ${remaining} left`;
  if (!error) return baseline ? "Looking up the type baseline…" : `Checking conversions · ${remaining} left`;
  const code = /^[a-z0-9_]{1,64}$/.test(error.code || "") ? error.code : "request_failed";
  const detail = error.status ? `HTTP ${error.status} · ${code}` : code;
  const reason = error.status === 403
    ? `denied (${detail}). Ask an administrator for access.`
    : `unavailable (${detail}). Retry when ready.`;
  return `${subject} ${reason} You can save. Migration review checks type changes.`;
}
