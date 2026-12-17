import assert from "node:assert/strict";
import test from "node:test";
import { createProductAssistant } from "../../src/schemii/common/web/assets/model-assistant.js";

// The real component and its HTTP helper run against this DOM surface. It does
// not simulate layout, browser focus isolation or mounted product acceptance.
class TestNode extends EventTarget {
  constructor(tagName, ownerDocument) {
    super(); this.tagName = tagName; this.ownerDocument = ownerDocument;
    this.children = []; this.attributes = {}; this.dataset = {}; this.style = {};
    this.className = ""; this.ownText = ""; this.storedValue = null;
    this.scrollTop = 0; this.scrollHeight = 200; this.clientHeight = 200;
    this.classList = {
      add: (...names) => { this.className = [...new Set([...this.className.split(/\s+/), ...names])].filter(Boolean).join(" "); },
      remove: (...names) => { this.className = this.className.split(/\s+/).filter(name => !names.includes(name)).join(" "); },
      contains: name => this.className.split(/\s+/).includes(name),
      toggle: (name, enabled) => enabled ? this.classList.add(name) : this.classList.remove(name),
    };
  }
  set value(value) { this.storedValue = value; }
  get value() { return this.storedValue ?? (this.tagName === "select" ? this.options[0]?.value || "" : this.attributes.value || ""); }
  get options() { return this.children.filter(child => child.tagName === "option"); }
  set textContent(value) { this.ownText = String(value); this.replaceChildren(); }
  get textContent() { return this.ownText + this.children.map(child => child.textContent).join(""); }
  set innerHTML(value) { if (this.tagName === "template") this.content = { firstElementChild: new TestNode("svg", this.ownerDocument) }; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  append(...nodes) { for (const node of nodes) { node.remove(); node.parentElement = this; this.children.push(node); } }
  prepend(...nodes) { for (const node of [...nodes].reverse()) this.insertBefore(node, this.children[0]); }
  before(node) { this.parentElement?.insertBefore(node, this); }
  insertBefore(node, next) { node.remove(); node.parentElement = this; const index = this.children.indexOf(next); this.children.splice(index < 0 ? this.children.length : index, 0, node); }
  remove() { if (this.parentElement) { this.parentElement.children = this.parentElement.children.filter(child => child !== this); this.parentElement = null; } }
  replaceChildren(...nodes) { for (const node of [...this.children]) node.remove(); this.append(...nodes); }
  querySelectorAll(selector) {
    if (selector === ".model-ai-approval button") return this.querySelectorAll(".model-ai-approval").flatMap(card => card.querySelectorAll("button"));
    const matches = node => selector.startsWith(".") ? node.classList.contains(selector.slice(1))
      : selector.startsWith("[") ? Object.hasOwn(node.attributes, selector.slice(1, -1))
      : node.tagName === selector;
    return this.children.flatMap(child => [child, ...child.querySelectorAll("*")]).filter(node => selector === "*" || matches(node));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest() { return null; }
  contains(node) { return this === node || this.querySelectorAll("*").includes(node); }
  focus() { this.ownerDocument.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  setCustomValidity() {}
  scrollIntoView() {}
  getBoundingClientRect() { return { top: 0, bottom: 40, left: 0, width: 200 }; }
}

function deferred() { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; }
const settle = () => new Promise(resolve => setImmediate(resolve));
async function until(predicate) { for (let i = 0; i < 30; i++) { if (predicate()) return; await settle(); } assert.fail("Expected component request did not arrive"); }
const conversation = (subject, id = `chat-${subject}`) => ({ id, modelId: subject, revision: 1, status: "idle", providerId: "openai", aiModelId: "fixture-model", messages: [], activity: [] });

async function fixture(t, { existing = true, create, message, chatRead } = {}) {
  const document = Object.assign(new EventTarget(), { activeElement: null });
  document.createElement = tag => new TestNode(tag, document);
  document.createDocumentFragment = () => new TestNode("fragment", document);
  document.createTextNode = text => Object.assign(new TestNode("#text", document), { textContent: text });
  document.body = document.createElement("body");
  document.defaultView = Object.assign(new EventTarget(), { innerWidth: 1000, innerHeight: 800 });
  const window = new EventTarget(), requests = [];
  let subject = "A";
  const response = value => new Response(JSON.stringify(value), { headers: { "content-type": "application/json" } });
  const originals = Object.fromEntries(["document", "window", "Node", "MutationObserver", "fetch"].map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]));
  Object.assign(globalThis, { document, window, Node: TestNode, MutationObserver: class { observe() {} disconnect() {} }, fetch: async (path, options) => {
    const url = new URL(path, "https://localhost:8001"), body = options.body ? JSON.parse(options.body) : null;
    requests.push({ path: url.pathname, method: options.method, body });
    if (url.pathname === "/api/v1/ai/status") return response({ healthy: true, providers: [{ id: "openai", name: "OpenAI", available: true, models: [{ id: "fixture-model", name: "Fixture", status: "active" }] }] });
    if (url.pathname.endsWith("/settings")) return response({ providerId: "openai", aiModelId: "fixture-model", actions: [], modes: {} });
    if (url.pathname.endsWith("/chats") && options.method === "GET") return response({ chats: (typeof existing === "function" ? existing(url.searchParams.get("model_id")) : existing) ? [conversation(url.searchParams.get("model_id"))] : [] });
    if (url.pathname.endsWith("/chats") && options.method === "POST") return response(create ? await create(body) : conversation(body.modelId));
    if (url.pathname.endsWith("/messages")) return response(message ? await message(body, url.pathname) : conversation(subject));
    const id = url.pathname.split("/").at(-1);
    return response(chatRead ? await chatRead(id) : conversation(id.slice(5), id));
  } });
  t.after(() => { window.dispatchEvent(new Event("beforeunload")); for (const [name, descriptor] of Object.entries(originals)) { if (descriptor) Object.defineProperty(globalThis, name, descriptor); else delete globalThis[name]; } });
  const trigger = document.createElement("button"); document.body.append(trigger);
  const assistant = createProductAssistant({ trigger, getSubjectId: () => subject, api: "/test/ai", productLabel: "Schemoo", subjectLabel: "model", subjectKey: "modelId", subjectQueryKey: "model_id", revisionKey: "modelRevision", title: "Model assistant", emptyTitle: "Model", emptyDescription: "Ask about it", examplePrompts: [] });
  await assistant.open();
  const input = document.body.querySelector("textarea"), form = document.body.querySelector("form"), notice = document.body.querySelector(".model-ai-notice");
  const edit = text => { input.value = text; input.dispatchEvent(new Event("input")); };
  const button = label => document.body.querySelectorAll("button").find(node =>
    node.getAttribute("aria-label") === label || node.textContent === label);
  return { assistant, requests, input, notice, edit, document, button,
    submit(text) { edit(text); return form.onsubmit({ preventDefault() {} }); },
    async switchTo(id) { subject = id; await assistant.subjectChanged(); },
  };
}

const listModels = { operation: "list_models", args: {} };
const waiting = actions => ({ ...conversation("A"), status: "waiting_approval",
  pending: { id: "batch", actions, summary: actions.length ? undefined : "Details withheld" } });

for (const [actions, label, endpoint, body] of [
  [[], "Cancel review", "cancel", { pendingId: "batch", expectedRevision: 1 }],
  [[listModels, {}], "Cancel review", "cancel", { pendingId: "batch", expectedRevision: 1 }],
  [[listModels], "Stop", "cancel", { pendingId: "batch", expectedRevision: 1 }],
  [[listModels], "Reject batch", "approval", { pendingId: "batch", approved: false, expectedRevision: 1 }],
]) {
  test(`${label} sends one /${endpoint} request for ${actions.length} pending entries`, async t => {
    const decision = deferred();
    const f = await fixture(t, { chatRead: id => id === endpoint ? decision.promise : waiting(actions) });
    if (!actions.length) assert.match(f.document.body.querySelector(".model-ai-approval").textContent, /Details withheld/);
    if (label === "Cancel review") assert.ok(!f.button("Approve batch") && !f.button("Reject batch"));
    const control = f.button(label);
    assert.equal(control.disabled, false);
    control.onclick();
    assert.equal(control.disabled, true);
    assert.equal(f.button("Stop").disabled, true);
    control.onclick();
    assert.deepEqual(f.requests.filter(request => request.method === "POST"),
      [{ path: "/test/ai/chats/chat-A/" + endpoint, method: "POST", body }]);
    decision.resolve({ ...conversation("A"), revision: 2 });
    await until(() => label === "Stop" ? f.button(label).hidden : !f.button(label));
  });
}

test("an incomplete action prevents approval of the entire model batch", async t => {
  let missing = {};
  const f = await fixture(t, { chatRead: () => waiting([listModels, missing]) });
  for (missing of [{}, null, { operation: "delete_model" }]) {
    await f.assistant.open();
    assert.ok(!f.button("Approve batch"));
    assert.ok(!f.button("Reject batch"));
    assert.equal(f.button("Cancel review").disabled, false);
    assert.doesNotMatch(f.document.body.querySelector(".model-ai-approval").textContent, /Approve this batch/);
  }
});

test("only a current, disclosed batch can be approved, including an action with empty arguments", async t => {
  let actions = [listModels];
  const decision = deferred();
  const f = await fixture(t, { chatRead: id => id === "approval" ? decision.promise : waiting(actions) });
  const old = f.button("Approve batch");
  const reject = f.button("Reject batch");
  assert.equal(old.disabled, false);
  actions = [];
  await f.assistant.open();
  old.onclick();
  reject.onclick();
  assert.equal(f.requests.some(request => request.method === "POST"), false);
  const cancel = f.button("Cancel review");
  actions = [listModels];
  await f.assistant.open();
  old.onclick();
  cancel.onclick();
  assert.equal(f.requests.some(request => request.method === "POST"), false);
  assert.match(f.document.body.querySelector(".model-ai-approval").textContent, /list_models/);
  const approve = f.button("Approve batch");
  assert.equal(approve.disabled, false);
  approve.onclick();
  assert.equal(approve.disabled, true);
  assert.equal(f.button("Reject batch").disabled, true);
  approve.onclick();
  assert.deepEqual(f.requests.filter(request => request.method === "POST").map(request => request.body),
    [{ pendingId: "batch", approved: true, expectedRevision: 1 }]);
  decision.resolve({ ...conversation("A"), revision: 2 });
  await until(() => !f.button("Approve batch"));
});

for (const existing of [true, false]) {
  test(`assistant preserves the next draft while ${existing ? "sending to an existing" : "creating the first"} conversation`, async t => {
    const create = deferred(), message = deferred();
    const f = await fixture(t, { existing, create: () => create.promise, message: () => message.promise });
    const pending = f.submit("  First message  ");
    const consumed = f.input.value;
    f.edit("Second draft");
    let afterCreation;
    if (!existing) { create.resolve(conversation("A")); await until(() => f.requests.some(request => request.path.endsWith("/messages"))); afterCreation = f.input.value; }
    message.resolve({ ...conversation("A"), revision: 2 }); await pending;
    assert.equal(consumed, "");
    if (!existing) assert.equal(afterCreation, "Second draft");
    assert.equal(f.input.value, "Second draft");
    assert.equal(f.requests.find(request => request.path.endsWith("/messages")).body.text, "First message");
  });
}

for (const replacement of [true, false]) {
  test(`first-chat completion never dispatches an old prompt to a replacement subject ${replacement ? "with" : "without"} a chat`, async t => {
    const create = deferred(); let creates = 0;
    const f = await fixture(t, { existing: id => replacement && id === "B", create: () => { creates++; return create.promise; } });
    const pending = f.submit("Change model A");
    await until(() => creates === 1);
    await f.switchTo("B");
    f.edit("B's draft");
    create.resolve(conversation("A")); await pending;
    assert.equal(f.input.value, "B's draft");
    assert.equal(f.requests.filter(request => request.path.endsWith("/messages") && request.body.text === "Change model A").length, 0);
  });
}

for (const edited of [false, true]) {
  test(`failed message ${edited ? "preserves a later edited draft" : "restores the untouched submitted draft"}`, async t => {
    const message = deferred();
    const f = await fixture(t, { message: () => message.promise });
    const pending = f.submit("  Please inspect A  ");
    if (edited) f.edit("New draft");
    message.reject(new Error("controlled offline")); await pending;
    assert.equal(f.input.value, edited ? "New draft" : "  Please inspect A  ");
    assert.equal(f.notice.dataset.error, "true");
  });
}

test("a stale message failure cannot restore text, show errors or unlock a replacement subject", async t => {
  const first = deferred(), second = deferred();
  const f = await fixture(t, { message: body => body.text === "A prompt" ? first.promise : second.promise });
  const old = f.submit("A prompt");
  await f.switchTo("B");
  const current = f.submit("B prompt");
  f.edit("B next draft");
  first.reject(new Error("old controlled failure")); await old;
  const beforeCurrentFinishes = { draft: f.input.value, noticeHidden: f.notice.hidden, status: f.document.body.querySelector(".model-ai-status").textContent };
  second.resolve({ ...conversation("B"), revision: 2 }); await current;
  assert.deepEqual(beforeCurrentFinishes, { draft: "B next draft", noticeHidden: true, status: "Loading" });
  assert.equal(f.input.value, "B next draft");
});

test("a failed first conversation restores its draft without sending a message", async t => {
  const create = deferred();
  const f = await fixture(t, { existing: false, create: () => create.promise });
  const pending = f.submit("  Create a model  ");
  create.reject(new Error("controlled creation failure")); await pending;
  assert.equal(f.input.value, "  Create a model  ");
  assert.equal(f.requests.filter(request => request.path.endsWith("/messages")).length, 0);
  assert.equal(f.notice.dataset.error, "true");
});

test("a failed message does not restore a draft deliberately cleared while sending", async t => {
  const message = deferred();
  const f = await fixture(t, { message: () => message.promise });
  const pending = f.submit("Original prompt");
  f.edit("Changed my mind"); f.edit("");
  message.reject(new Error("controlled message failure")); await pending;
  assert.equal(f.input.value, "");
});

test("a stale successful message cannot clear a replacement draft or unlock its pending send", async t => {
  const first = deferred(), second = deferred();
  const f = await fixture(t, { message: body => body.text === "A prompt" ? first.promise : second.promise });
  const old = f.submit("A prompt");
  await f.switchTo("B");
  const current = f.submit("B prompt"); f.edit("B next draft");
  first.resolve({ ...conversation("A"), revision: 2 }); await old;
  const beforeCurrentFinishes = { draft: f.input.value, status: f.document.body.querySelector(".model-ai-status").textContent };
  second.resolve({ ...conversation("B"), revision: 2 }); await current;
  assert.deepEqual(beforeCurrentFinishes, { draft: "B next draft", status: "Loading" });
});

test("a stale creation failure cannot show an error in the replacement subject", async t => {
  const create = deferred();
  const f = await fixture(t, { existing: id => id === "B", create: () => create.promise });
  const old = f.submit("A prompt");
  await f.switchTo("B"); f.edit("B draft");
  create.reject(new Error("old creation failure")); await old;
  assert.equal(f.notice.hidden, true);
  assert.equal(f.input.value, "B draft");
  assert.equal(f.document.body.querySelector(".model-ai-status").textContent, "Ready");
});

test("explicit new conversation preserves text entered while creation is pending", async t => {
  const create = deferred();
  const f = await fixture(t, { create: () => create.promise });
  f.edit("Previous draft");
  f.document.body.querySelectorAll("button").find(node => node.getAttribute("aria-label") === "New conversation").onclick();
  await until(() => f.requests.some(request => request.path.endsWith("/chats") && request.method === "POST"));
  f.edit("Next conversation draft");
  create.resolve(conversation("A", "new-chat-A"));
  await until(() => f.document.body.querySelector(".model-ai-status").textContent === "Ready");
  assert.equal(f.input.value, "Next conversation draft");
  await f.submit("Send to new conversation");
  assert.equal(f.requests.find(request => request.path.endsWith("/messages")).path, "/test/ai/chats/new-chat-A/messages");
});

test("late conversation loading cannot replace the current chat after switching away and back", async t => {
  const oldRead = deferred(); let bReads = 0;
  const f = await fixture(t, { chatRead: id => id === "chat-B" && ++bReads === 1 ? oldRead.promise : conversation(id.slice(5), id) });
  const old = f.switchTo("B"); await until(() => bReads === 1);
  await f.switchTo("A"); await f.switchTo("B");
  oldRead.resolve({ ...conversation("B"), revision: 50 }); await old;
  await f.submit("Use current B revision");
  assert.equal(f.requests.find(request => request.path.endsWith("/messages")).body.expectedRevision, 1);
});

test("empty input does not create a conversation or submit a message", async t => {
  const f = await fixture(t, { existing: false });
  await f.submit("   \n  ");
  assert.equal(f.requests.filter(request => request.method === "POST").length, 0);
  assert.equal(f.input.value, "   \n  ");
});

for (const existing of [false, true]) {
  for (const failure of [false, true]) {
    test(`same-subject reopen retains ${existing ? "message" : "first-chat"} submission ownership on ${failure ? "failure" : "success"}`, async t => {
      const request = deferred();
      const f = await fixture(t, { existing,
        ...(existing ? { message: () => request.promise } : { create: () => request.promise }),
      });
      const pending = f.submit("  Keep this prompt  ");
      f.document.body.querySelectorAll("button").find(node => node.getAttribute("aria-label") === "Close assistant").onclick();
      await f.assistant.open();
      assert.equal(f.document.body.querySelector(".model-ai-status").textContent, "Loading");
      if (failure) request.reject(new Error("controlled request failure"));
      else request.resolve(conversation("A"));
      await pending;
      const sent = f.requests.filter(item => item.path.endsWith("/messages"));
      assert.equal(sent.length, failure && !existing ? 0 : 1);
      if (sent.length) {
        assert.equal(sent[0].path, "/test/ai/chats/chat-A/messages");
        assert.equal(sent[0].body.text, "Keep this prompt");
      }
      assert.equal(f.input.value, failure ? "  Keep this prompt  " : "");
      assert.equal(f.document.body.querySelector(".model-ai-status").textContent, "Ready");
    });
  }
}

test("same-subject reopen preserves the next draft during first-chat creation", async t => {
  const create = deferred();
  const f = await fixture(t, { existing: false, create: () => create.promise });
  const pending = f.submit("First prompt");
  f.edit("Next draft");
  f.document.body.querySelectorAll("button").find(node => node.getAttribute("aria-label") === "Close assistant").onclick();
  await f.assistant.open();
  create.resolve(conversation("A")); await pending;
  assert.equal(f.input.value, "Next draft");
  assert.equal(f.requests.filter(item => item.path.endsWith("/messages")).length, 1);
});

test("reopening refreshes the current chat without relisting or rebuilding unchanged controls and receipts", async t => {
  let revision = 0;
  const f = await fixture(t, { chatRead: () => ({
    ...conversation("A"), revision: ++revision,
    activity: [{ id: "a", operation: "inspect", status: "succeeded", result: { rows: 4 } }],
  }) });
  const original = f.document.body.querySelector(".model-ai-operation");
  original.querySelector("details").open = true;
  const option = f.document.body.querySelector("option");
  await f.assistant.open();
  assert.equal(revision, 2);
  assert.equal(f.requests.filter(request => request.path.endsWith("/chats")).length, 1);
  assert.equal(f.document.body.querySelector("option"), option);
  assert.equal(f.document.body.querySelector(".model-ai-operation"), original);
  assert.ok(original.querySelector("details").open);
});

test("hidden polls are cancelled and a fresh denial on resume clears the transcript", async t => {
  let reads = 0;
  const f = await fixture(t, { chatRead: () => {
    reads++;
    return { ...conversation("A"), status: "working", turnId: "turn",
      activity: [{ id: "a", operation: "inspect", status: "succeeded" }] };
  } });
  const hide = hidden => {
    f.document.hidden = hidden;
    f.document.dispatchEvent(new Event("visibilitychange"));
  };
  assert.ok(f.document.body.querySelector(".model-ai-operation"));
  hide(true);
  assert.equal(reads, 1);
  const pending = deferred();
  let signal;
  globalThis.fetch = (_, options) => { signal = options.signal; return pending.promise; };
  hide(false);
  await new Promise(resolve => setTimeout(resolve, 0));
  hide(true);
  assert.ok(signal.aborted);
  globalThis.fetch = async () => new Response("{}", { status: 403 });
  hide(false);
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.ok(!f.document.body.querySelector(".model-ai-operation"));
  pending.resolve(new Response(JSON.stringify({ ...conversation("A"), status: "working" })));
  await settle();
  assert.equal(f.document.body.querySelector(".model-ai-status").textContent, "Unavailable");
});

test("a provider outage cannot mask a later denial of the selected chat", async t => {
  const f = await fixture(t, { chatRead: () => ({ ...conversation("A"), activity: [{ operation: "private" }] }) });
  const fetch = globalThis.fetch, denied = deferred();
  globalThis.fetch = (path, options) => path.endsWith("/chat-A") ? denied.promise
    : path.includes("/ai/status") ? Promise.resolve(new Response("{}", { status: 503 })) : fetch(path, options);
  const reopening = f.assistant.open();
  await settle();
  denied.resolve(new Response("{}", { status: 403 }));
  await reopening; await settle();
  assert.ok(!f.document.body.querySelector(".model-ai-operation"));
});

test("revocation while editing invalidates Save without writing account defaults", async t => {
  const f = await fixture(t, { chatRead: () => ({ ...conversation("A"), status: "working", turnId: "t" }) });
  f.button("Assistant settings").onclick();
  const save = f.button("Save settings");
  await until(() => !save.disabled);
  const fetch = globalThis.fetch;
  globalThis.fetch = (path, options) => path.endsWith("/chat-A")
    ? Promise.resolve(new Response("{}", { status: 403 })) : fetch(path, options);
  f.document.dispatchEvent(new Event("visibilitychange"));
  await new Promise(resolve => setTimeout(resolve, 0));
  save.onclick(); await settle();
  assert.equal(f.requests.some(request => request.method === "PUT"), false);
  assert.equal(save.disabled, true);
});

test("settings finish with a single provider read when the working turn fails", async t => {
  let reads = 0;
  const f = await fixture(t, { chatRead: () => ({ ...conversation("A"), revision: ++reads, status: reads === 1 ? "working" : "failed", turnId: "t" }) });
  f.button("Assistant settings").onclick();
  await settle();
  assert.equal(f.button("Save settings").disabled, false);
  assert.equal(f.requests.filter(request => request.path.endsWith("/ai/status")).length, 2);
});

test("history can recover from an expired chat and send to its replacement", async t => {
  const f = await fixture(t, { chatRead: id => conversation("A", id) });
  const fetch = globalThis.fetch;
  globalThis.fetch = (path, options) => path.endsWith("/chat-A")
    ? Promise.resolve(new Response("{}", { status: 404 }))
    : path.includes("/chats?") ? Promise.resolve(Response.json({ chats: [{ id: "chat-new", title: "Replacement" }] })) : fetch(path, options);
  await f.assistant.open();
  f.button("Conversation history").onclick();
  await until(() => f.button("Replacement"));
  await f.button("Replacement").onclick();
  await f.submit("Hello");
  assert.ok(f.requests.some(request => request.path.endsWith("/chats/chat-new/messages")));
});

for (const denied of ["settings", "chat-A"]) {
  for (const denialFirst of [true, false]) {
    test(`mixed failures clear private content when ${denied} returns 403 ${denialFirst ? "before" : "after"} a 503`, async t => {
      const f = await fixture(t, { chatRead: () => ({ ...conversation("A"), activity: [{ operation: "private" }] }) });
      const fetch = globalThis.fetch, denial = deferred(), outage = deferred();
      globalThis.fetch = (path, options) => path.endsWith("/" + denied) ? denial.promise
        : /\/(chat-A|settings)$/.test(path) ? outage.promise : fetch(path, options);
      const reopening = f.assistant.open();
      const deny = () => denial.resolve(new Response("{}", { status: 403 }));
      const fail = () => outage.resolve(new Response("{}", { status: 503 }));
      if (denialFirst) deny(); else fail();
      await settle();
      const visible = Boolean(f.document.body.querySelector(".model-ai-operation"));
      if (denialFirst) fail(); else deny();
      await reopening;
      assert.equal(visible, !denialFirst);
      assert.ok(!f.document.body.querySelector(".model-ai-operation"));
      assert.equal(f.button("Send").disabled, true);
    });
  }
}

for (const denied of [false, true]) {
  test(`a superseded settings read cannot ${denied ? "invalidate the reopened editor" : "restore expired text"}`, async t => {
    const snapshot = text => ({ ...conversation("A"), messages: [{ id: "m", role: "assistant", text, transient: true }] });
    const f = await fixture(t, { chatRead: () => snapshot("Temporary rows") });
    const fetch = globalThis.fetch, previous = deferred();
    let reads = 0;
    globalThis.fetch = (path, options) => !path.endsWith("/chat-A") ? fetch(path, options)
      : ++reads === 1 ? previous.promise : Promise.resolve(Response.json(snapshot("Rows expired")));
    const messages = f.document.body.querySelector(".model-ai-messages");
    assert.match(messages.textContent, /Temporary rows/);
    f.button("Assistant settings").onclick();
    await until(() => reads === 1);
    f.document.body.querySelector(".model-ai-settings").parentElement.close();
    f.button("Assistant settings").onclick();
    const save = f.button("Save settings");
    await until(() => !save.disabled);
    assert.match(messages.textContent, /Rows expired/);
    previous.resolve(denied ? new Response("{}", { status: 403 }) : Response.json(snapshot("Temporary rows")));
    await settle();
    assert.match(messages.textContent, /Rows expired/);
    assert.doesNotMatch(messages.textContent, /Temporary rows/);
    assert.equal(save.disabled, false);
  });
}

for (const code of ["instance_access_denied", "chat_access_denied"]) {
  test(`a draft blocked by ${code} cannot be redirected to a different chat on refresh`, async t => {
    const f = await fixture(t, { chatRead: id => conversation("A", id) });
    const fetch = globalThis.fetch, posts = [];
    let listed = false;
    globalThis.fetch = (path, options) => {
      if (path.endsWith("/messages")) {
        posts.push(path);
        if (posts.length === 1) return Promise.resolve(Response.json({ error: { code } }, { status: 403 }));
      }
      if (path.includes("/chats?")) {
        listed = true;
        return Promise.resolve(Response.json({ chats: [{ id: "another" }] }));
      }
      return fetch(path, options);
    };
    await f.submit("Keep this draft");
    assert.equal(f.input.value, "Keep this draft");
    f.button("Refresh").onclick();
    await until(() => !f.button("Send").disabled);
    assert.equal(listed, false);
    assert.equal(f.input.value, "Keep this draft");
    assert.deepEqual(posts, ["/test/ai/chats/chat-A/messages"]);
    await f.submit(f.input.value);
    assert.equal(posts[1], posts[0]);
  });
}

test("a changed provider on the same chat requires an explicit model choice for a recovered draft", async t => {
  const f = await fixture(t);
  const fetch = globalThis.fetch, changed = { ...conversation("A"), providerId: "other" };
  const provider = { id: "other", name: "Other", available: true, models: [{ id: "fixture-model", name: "Fixture", status: "active" }] };
  let sends = 0;
  globalThis.fetch = async (path, options) => {
    if (path.endsWith("/messages")) {
      sends++;
      return Response.json({ error: { code: "instance_access_denied" } }, { status: 403 });
    }
    if (path.includes("/ai/status")) return Response.json({ healthy: true, providers: [provider] });
    if (path.endsWith("/chat-A") || path.endsWith("/preferences")) return Response.json(changed);
    return fetch(path, options);
  };
  await f.submit("Only this provider");
  await f.assistant.open();
  const model = f.document.body.querySelectorAll("select").find(node => node.getAttribute("aria-label") === "Assistant model");
  assert.equal(model.value, "");
  assert.equal(f.button("Send").disabled, true);
  assert.equal(f.input.value, "Only this provider");
  model.value = model.options[0].value;
  model.onchange();
  await until(() => !f.button("Send").disabled);
  assert.equal(sends, 1);
});

const working = (text, revision = 1) => ({
  ...conversation("A"), revision, status: "working", turnId: "turn",
  messages: [{ id: "m", role: "assistant", text, transient: true }],
});

for (const status of ["working", "waiting_approval"]) {
  test(`the composer owns the only Stop button while ${status}`, async t => {
    const f = await fixture(t, { chatRead: () => ({
      ...working("Reviewing"), status, progress: { turnId: "turn", state: status },
    }) });
    const stops = f.document.body.querySelectorAll("button").filter(node => node.dataset.uiIcon === "stop");
    assert.equal(stops.length, 1);
    assert.ok(f.document.body.querySelector(".model-ai-composer").contains(stops[0]));
    assert.equal(stops[0].hidden, false);
    assert.equal(stops[0].disabled, false);
    assert.equal(f.button("Send").hidden, true);
  });
}

for (const [first, revision, reversed] of [
  ["settings", 1, true], ["poll", 1, true], ["poll", 2, true],
  ["settings", 2, false], ["poll", 1, false],
]) {
  test(`overlapping reads with ${first} first, revision ${revision}, ${reversed ? "reversed" : "ordered"} replies keep fresh rows and one poll`, async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const tick = async () => { t.mock.timers.tick(900); await settle(); };
    const older = deferred(), newer = deferred(), last = deferred();
    let reads = 0;
    const f = await fixture(t, { chatRead: () => [working("Temporary rows"), older.promise, newer.promise, last.promise][reads++] });
    if (first === "settings") {
      const fetch = globalThis.fetch;
      globalThis.fetch = (path, options) => path.includes("/ai/status") ? Promise.resolve(new Response("{}", { status: 503 })) : fetch(path, options);
    } else await tick();
    f.button("Assistant settings").onclick();
    if (first === "settings") await tick();
    assert.equal(reads, 3);
    const expire = () => newer.resolve(working("Rows expired", revision));
    const delayed = () => older.resolve(working("Temporary rows"));
    if (reversed) expire(); else delayed();
    await settle();
    if (first === "poll" && reversed) {
      await tick();
      assert.equal(reads, 3, "the previous poll is still in flight");
    }
    if (reversed) delayed(); else expire();
    await settle();
    const messages = f.document.body.querySelector(".model-ai-messages");
    assert.match(messages.textContent, /Rows expired/);
    assert.doesNotMatch(messages.textContent, /Temporary rows/);
    await tick();
    assert.equal(reads, 4, "exactly one follow-up poll");
    await tick();
    assert.equal(reads, 4, "no concurrent poll");
    last.resolve({ ...conversation("A"), revision: 3 });
    await settle(); await tick();
    assert.equal(reads, 4, "polling stops on a completed turn");
  });
}

test("a live poll denial still clears a newer settings snapshot and stops the loop", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = await fixture(t, { chatRead: () => working("Temporary rows") });
  const fetch = globalThis.fetch, poll = deferred();
  let reads = 0;
  globalThis.fetch = (path, options) => !path.endsWith("/chat-A") ? fetch(path, options)
    : ++reads === 1 ? poll.promise : Promise.resolve(Response.json(working("Newer rows", 2)));
  t.mock.timers.tick(900);
  f.button("Assistant settings").onclick();
  await settle();
  const messages = f.document.body.querySelector(".model-ai-messages");
  assert.match(messages.textContent, /Newer rows/);
  assert.equal(f.button("Save settings").disabled, false);
  poll.resolve(new Response("{}", { status: 403 }));
  await settle();
  t.mock.timers.tick(1800);
  assert.equal(reads, 2);
  assert.doesNotMatch(messages.textContent, /rows/);
  assert.equal(f.button("Save settings").disabled, true);
});

test("cancellation supersedes a poll and only resumes the recovered turn once visible", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = await fixture(t, { chatRead: () => working("Temporary rows") });
  const fetch = globalThis.fetch, poll = deferred(), recovery = deferred();
  let reads = 0, signal;
  globalThis.fetch = async (path, options) => {
    if (path.endsWith("/cancel")) return new Response("{}", { status: 409 });
    if (!path.endsWith("/chat-A")) return fetch(path, options);
    if (++reads === 1) { signal = options.signal; return poll.promise; }
    if (reads === 2) return recovery.promise;
    return Response.json({ ...conversation("A"), revision: 3 });
  };
  const hidden = value => {
    f.document.hidden = value;
    f.document.dispatchEvent(new Event("visibilitychange"));
  };
  t.mock.timers.tick(900);
  f.button("Stop").onclick();
  await until(() => reads === 2);
  assert.ok(signal.aborted);
  f.button("Close assistant").onclick();
  await f.assistant.open();
  assert.equal(reads, 2, "reopening preserves the pending recovery read");
  hidden(true);
  recovery.resolve(Response.json(working("Rows expired", 2)));
  await settle();
  poll.resolve(new Response("{}", { status: 403 }));
  await settle();
  t.mock.timers.tick(1800);
  assert.equal(reads, 2);
  assert.match(f.document.body.querySelector(".model-ai-messages").textContent, /Rows expired/);
  hidden(false);
  t.mock.timers.tick(0); await settle();
  t.mock.timers.tick(1800);
  assert.equal(reads, 3);
  assert.equal(f.document.body.querySelector(".model-ai-status").textContent, "Ready");
});
