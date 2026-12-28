import { element } from "#common/dom.js";
import { requestJson } from "#common/http.js";
import { renderStatePanel, setControlLoading } from "#common/ui.js";
import { normalizeInspectedObject } from "./inspection-map.js";
import { buildSystemMapModel, normalizeJourney } from "./system-graph.js";
import { entriesForLens } from "./system-entries.js";

const indexPath = "/_developer/map";

export function createMapController(display) {
  let revision;
  let model;
  let refreshTimer;
  let activeRequest;
  let activeDetail;
  const catalogs = new Map();
  const sources = new Map();
  const refresh = document.getElementById("refresh-system");
  const status = document.getElementById("inspection-status");

  function revoked(error) {
    if (!model || ![401, 403, 404].includes(error.status)) return false;
    // The shared HTTP client redirects on 401. Never leave protected content behind.
    document.body.replaceChildren();
    if (error.status !== 401) location.reload();
    return true;
  }

  function showFailure(panel, title, error, retry) {
    const changed = error.status === 409;
    const button = element("button", {
      className: "ui-button compact", type: "button", text: changed ? "Refresh system map" : "Try again",
    });
    button.onclick = changed ? () => load(true) : retry;
    renderStatePanel(panel, {
      variant: "error", mark: "!", title, action: button,
      message: changed ? "The server has a newer snapshot. Refresh to continue."
        : error.status === 404 && !model ? "Developer inspection is disabled in this Schemii process." : error.message,
    });
  }

  async function update(signal) {
    let snapshot;
    try {
      snapshot = await requestJson(indexPath, {
        signal,
        fetcher: (path, options) => {
          if (revision) options.headers["If-None-Match"] = `W/"${revision}"`;
          return fetch(path, options);
        },
      });
    } catch (error) {
      if (revision && error.status === 304) return false;
      throw error;
    }
    if (signal.aborted) return false;
    if (snapshot?.schemaVersion !== 1 || snapshot.generation !== "application-startup" ||
        typeof snapshot.snapshotId !== "string" || !/^[a-f0-9]{64}$/.test(snapshot.snapshotId)) {
      throw new Error("The server returned an unsupported inspection snapshot.");
    }
    if (snapshot.snapshotId === revision) return false;
    const { system, routes, database, openapi } = snapshot.documents;
    model = buildSystemMapModel(system, routes, database, openapi);
    catalogs.clear();
    sources.clear();
    revision = snapshot.snapshotId;
    try {
      display(model);
    } catch (error) {
      // A subsequent check must fetch the index again after a failed render.
      revision = undefined;
      throw error;
    }
    return true;
  }

  async function load(manual = false) {
    if (document.hidden || (activeRequest && !activeRequest.signal.aborted)) return;
    const controller = new AbortController();
    activeRequest = controller;
    setControlLoading(refresh, true, { loadingLabel: "Refreshing system map" });
    try {
      const changed = await update(controller.signal);
      if (controller.signal.aborted) return;
      const time = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      status.classList.remove("error");
      status.classList.toggle("checked", manual);
      const result = changed ? "Startup snapshot" : "Snapshot unchanged";
      status.textContent = `${result} · checked ${time}`;
    } catch (error) {
      if (controller.signal.aborted || revoked(error)) return;
      status.classList.add("error");
      if (model) {
        status.textContent = "Refresh failed · showing last snapshot";
      } else {
        status.textContent = "Snapshot unavailable";
        showFailure(document.getElementById("system-state"), "System map unavailable", error, () => {
          refresh.focus();
          load(true);
        });
      }
    } finally {
      if (activeRequest === controller) {
        activeRequest = null;
        setControlLoading(refresh, false);
        clearTimeout(refreshTimer);
        if (!document.hidden && refresh.isConnected) refreshTimer = setTimeout(load, 30_000);
      }
    }
  }

  // A map has one active journey, then one visible inspector. Switching either
  // cancels a pending read before it can replace the next selection.
  function cancelDetail() {
    activeDetail?.abort();
    activeDetail = null;
  }

  async function readDetail(kind, item, panel, apply) {
    const controller = new AbortController();
    activeDetail = controller;
    const params = new URLSearchParams({ revision, item });
    panel.className = "map-loading";
    panel.textContent = `Loading ${kind}…`;
    try {
      const data = await requestJson(`${indexPath}/${kind}?${params}`, { signal: controller.signal });
      if (controller.signal.aborted) return;
      activeDetail = null;
      apply(data);
    } catch (error) {
      if (controller.signal.aborted || (error.status !== 404 && revoked(error))) return;
      showFailure(panel, `Could not load ${kind}`, error, () => readDetail(kind, item, panel, apply));
    } finally {
      if (activeDetail === controller) activeDetail = null;
    }
  }

  refresh.onclick = () => load(true);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") load();
    else {
      clearTimeout(refreshTimer);
      activeRequest?.abort();
    }
  });

  return {
    load,
    cancelDetail,
    entries(lens) {
      const key = lens === "e2e" ? "api" : lens;
      if (!catalogs.has(key)) catalogs.set(key, entriesForLens(model, lens));
      return catalogs.get(key);
    },
    journey(route, panel, render) {
      cancelDetail();
      if (!route || route.journey) return render();
      readDetail("journey", route.id, panel, data => {
        route.journey = normalizeJourney(data, model.system.objects);
        render();
      });
    },
    source(object, render) {
      cancelDetail();
      if (sources.has(object.id)) return render({ ...object, source: sources.get(object.id) });
      const panel = element("div", { attrs: { role: "status" } });
      readDetail("source", object.id, panel, source => {
        const normalized = normalizeInspectedObject({ source }).source;
        sources.set(object.id, normalized);
        panel.replaceWith(render({ ...object, source: normalized }));
      });
      return panel;
    },
  };
}
