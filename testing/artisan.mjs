// Run from the reviewed checkout while the launcher holds the isolated instance lease.
import assert from "node:assert/strict";
import { lstatSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { chromium, expect } from "@playwright/test";

process.umask(0o077);
const mounts = {
  "/assets/": "src/schemii/schemii/web/assets", "/assets/common/": "src/schemii/common/web/assets",
  "/schemoo-assets/": "src/schemii/schemoo/web", "/schemer-assets/": "src/schemii/schemer/web",
};
const assets = new Map();
for (const [prefix, root] of Object.entries(mounts)) {
  for (const file of readdirSync(root, { recursive: true }))
    if (lstatSync(join(root, file)).isFile()) assets.set(prefix + file, join(root, file));
}
const [, , lane, origin, spki, credentials] = process.argv;
const file = lstatSync(credentials);
assert(file.isFile() && file.uid === process.getuid() && !(file.mode & 0o077), "Unsafe input");
const { port } = new URL(origin);
assert(origin === `https://localhost:${port}` && Number(port) >= 1024 && port !== "8001");
assert(/^[A-Za-z0-9+/]{43}=$/.test(spki), "Missing launcher certificate pin");
const login = /^username=(admin)\npassword=([a-f0-9]{64})\n?$/.exec(readFileSync(credentials, "utf8"));
assert(login, "Missing isolated bootstrap identity");
writeFileSync(join(lane, "receipt.json"), JSON.stringify({ origin, spki, credentials }), { flag: "wx" });
mkdirSync(join(lane, "views"), { mode: 0o700 });

function inspect(focusOnly) {
  const errors = [];
  const focused = document.activeElement;
  const root = focused.closest("dialog:modal") || document.querySelector("dialog:modal") || document.body;
  const style = getComputedStyle(focused);
  const { x, y, width, height } = focused.getBoundingClientRect();
  const target = document.elementFromPoint(x + width / 2, y + height / 2);
  const outline = parseFloat(style.outlineWidth) > 0 && style.outlineColor !== "rgba(0, 0, 0, 0)";
  if (!root.contains(focused) || !focused.contains(target) || !focused.matches(":focus-visible") ||
      (!outline && style.boxShadow === "none")) errors.push("no visible keyboard focus indicator");
  const footer = document.querySelector(".admin-savebar")?.getBoundingClientRect();
  const ring = Math.max(0, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset));
  if (footer && (x < ring || y < ring || x + width + ring > innerWidth || y + height + ring > footer.top || footer.bottom > innerHeight))
    errors.push("grant control or focus ring clipped");
  if (focusOnly) return errors;
  if (document.documentElement.scrollWidth > innerWidth || document.body.scrollWidth > innerWidth)
    errors.push("horizontal page overflow");
  for (const heading of root.querySelectorAll(".sqlite-grid thead th:first-child")) {
    if (!heading.checkVisibility()) continue;
    const text = document.createRange();
    text.selectNodeContents(heading);
    if (text.getClientRects().length !== 1) errors.push("Row heading must fit on one line");
  }

  const boxes = [];
  const controls = 'a[href],button,summary,input,select,textarea,[role="button"],[role="combobox"]';
  for (const node of root.querySelectorAll(controls)) {
    if (!node.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
    const rect = node.getBoundingClientRect().toJSON();
    const key = node.id || node.getAttribute("aria-label") || node.localName;
    if (footer && node.closest(".admin-detail-content") && rect.bottom > footer.top) errors.push(`${key} behind save bar`);
    function clip(from, to, start, size, overflow, offset, extent) {
      if (overflow === "visible" || rect[to] <= rect[from]) return;
      const scroll = /auto|scroll/.test(overflow);
      const min = scroll ? start - offset : start;
      const max = scroll ? min + extent : start + size;
      if (rect[from] < min - 1 || rect[to] > max + 1 || rect[to] - rect[from] > size + 1)
        errors.push(`${key} clipped along ${from}–${to}`);
      rect[from] = Math.max(rect[from], start);
      rect[to] = Math.min(rect[to], start + size);
    }
    for (let parent = node.parentElement; parent; parent = parent.parentElement) {
      const box = parent.getBoundingClientRect();
      const { overflowX, overflowY } = getComputedStyle(parent);
      clip("left", "right", box.left + parent.clientLeft, parent.clientWidth,
        overflowX, parent.scrollLeft, parent.scrollWidth);
      clip("top", "bottom", box.top + parent.clientTop, parent.clientHeight,
        overflowY, parent.scrollTop, parent.scrollHeight);
      if (parent === root) break;
    }
    clip("left", "right", 0, innerWidth, "clip");
    rect.top = Math.max(0, rect.top);
    rect.bottom = Math.min(innerHeight, rect.bottom);
    if (!rect.width || !rect.height) errors.push(`${key} collapsed`);
    if (node.matches("button,a,summary") && node.scrollWidth > node.clientWidth + 1)
      errors.push(`${key} content clipped`);
    for (const other of boxes) {
      if (other.node.contains(node)) continue;
      const dx = Math.min(rect.right, other.rect.right) - Math.max(rect.left, other.rect.left);
      const dy = Math.min(rect.bottom, other.rect.bottom) - Math.max(rect.top, other.rect.top);
      if (dx > 1 && dy > 1) errors.push(`${key} overlaps ${other.key}`);
    }
    boxes.push({ node, key, rect });
  }
  return errors;
}

const viewport = width => ({ width, height: width === 390 ? 844 : 900 });

async function settleLayout(page) {
  await page.evaluate(async () => {
    await document.fonts.ready;
    // Give focus and layout a paint before testing for pending transitions.
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  // Inherited colors can start new transitions on labels and SVG paths in later frames.
  await page.waitForFunction(() => !document.getAnimations().some(motion =>
    motion.playState === "running" && motion.playbackRate && Number.isFinite(motion.effect?.getComputedTiming().endTime)));
}

async function populated(page, view) {
  const locate = page.locator.bind(page);
  const button = name => page.getByRole("button", { name, exact: true });
  const click = name => button(name).click();
  const box = name => page.getByRole("checkbox", { name, exact: true });
  async function pair(name, previous, target) {
    const grants = name === "grants";
    for (const width of [390, 1440]) {
      await page.setViewportSize(viewport(width));
      await (grants ? box("AI").press("Tab") : previous.focus());
      await previous.evaluate(node => node.scrollIntoView({ block: "center" }));
      if (grants) {
        const apply = box("Apply schema"), insert = box("Import data");
        const remove = button("Delete role");
        for (const [control, key = "Tab"] of [
          [previous], [target], [apply], [insert],
          [remove, "Shift+Tab"], [insert, "Shift+Tab"], [apply, "Shift+Tab"],
        ]) {
          await expect(control).toBeFocused();
          assert.deepEqual(await page.evaluate(inspect, true), [], `${width}: ${control}`);
          await page.keyboard.press(key);
        }
      }
      await view(name, target, grants);
      await expect(target).toBeFocused();
    }
  }

  async function reviewRebuild() {
    const open = button("Review rebuild");
    await open.press("Enter");
    const review = page.getByRole("dialog", { name: "Review table rebuild" });
    await expect(review).toContainText(/1 existing row .*Backup verified/);
    await expect(review).toContainText('Add with NULL · "body"');
    const disclosure = review.locator("summary");
    await page.keyboard.press("Tab");
    await expect(disclosure).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(review.locator("pre")).toContainText(["title TEXT NOT NULL", "body TEXT"]);
    await expect(review.locator("pre").last()).toBeVisible();
    const rebuild = button("Rebuild table");
    await expect(rebuild).toBeDisabled();
    await pair("working-rebuild", disclosure, review.getByRole("checkbox", { name: /drops and replaces/ }));
    await page.keyboard.press("Space");
    await expect(rebuild).toBeEnabled();
    await page.keyboard.press("Escape");
    await expect(open).toBeFocused();
  }

  async function importRows() {
    await page.setViewportSize(viewport(390));
    const open = button("Import rows");
    await page.keyboard.press("Tab");
    await expect(open).toBeFocused();
    await page.keyboard.press("Enter");
    const editor = page.getByRole("dialog", { name: "Import rows" });
    await editor.getByLabel("Tab-separated rows").fill("Meeting notes\t2");
    await click("Preview rows");
    const status = editor.getByRole("status");
    await expect(status).toBeFocused();
    await expect(status).toContainText(/Row 1, "id".*integer/);
    await editor.getByLabel("Input column 1").selectOption({ label: '"title" · text · required' });
    await editor.getByLabel("Input column 2").selectOption({ label: '"id" · integer · required' });
    await click("Preview rows");
    const table = page.getByRole("table", { name: "Reviewed rows" });
    await expect(table.getByRole("columnheader")).toHaveText(["Row", /title\s*text/, /id\s*integer/]);
    await expect(table.getByRole("cell")).toHaveText(['"Meeting notes"', "2"]);
    await pair("working-import", button("Edit rows"), button("Insert 1 row"));
    await page.keyboard.press("Enter");
    const receipt = page.getByRole("dialog", { name: "Change committed" });
    await expect(receipt).toContainText("Rows inserted. This batch committed.");
    await expect(receipt.getByRole("heading")).toBeFocused();
    await receipt.getByRole("button", { name: "Close" }).click();
    await expect(open).toBeFocused();
  }

  await page.goto("/admin#databases/working-copies");
  await page.getByLabel("Approved working copy").selectOption("0");
  await click("Register working copy");
  await click("Register");
  await click("Create role");
  await page.getByLabel("Role name").fill("Schema designers");
  const notes = /^Notes · Working copy/;
  const grants = [/^Schemii —/, notes, "App tools"];
  for (const name of grants) await box(name).check();
  await expect(box("Apply schema")).toBeDisabled();
  await box("Review schema").check();
  await locate("#admin-tab-members").click();
  await box(/\(admin\)$/).check();
  await click("Save role");
  await expect(locate(".admin-content .account-message")).toContainText("Role saved.");
  await click("Edit role");
  for (const name of [...grants, "Review schema"]) await expect(box(name)).toBeChecked();
  for (const name of ["Analytics", "AI", "Edit existing rows", "Apply schema", "Import data", "AI schema apply"])
    await expect(box(name)).toBeChecked({ checked: false });
  await pair("grants", box("Edit existing rows"), box("Review schema"));

  await page.goto("/admin#databases/snapshots");
  await page.getByLabel("Approved dataset").selectOption("0");
  await click("Register snapshot");
  await click("Register");
  await page.getByLabel("Role or user").selectOption({ label: "Role · Schema designers" });
  await click("Review access");
  const archive = /^Archive · Read-only/;
  await box(archive).check();
  await page.getByRole("group", { name: archive }).getByRole("checkbox", { name: "App tools" }).check();
  await box("Apply schema").check();
  await box("Import data").check();
  const assistant = box("AI schema apply");
  const ai = page.getByRole("group", { name: notes }).getByRole("checkbox", { name: "AI", exact: true });
  await expect(assistant).toBeDisabled();
  await ai.check();
  await expect(assistant).not.toBeChecked();
  for (const width of [390, 1440]) {
    await page.setViewportSize(viewport(width));
    await box("Import data").press("Tab");
    await expect(assistant).toBeFocused();
    assert.deepEqual(await page.evaluate(inspect, true), [], `${width}: AI schema apply`);
    await page.keyboard.press("Tab");
    await expect(button("Delete role")).toBeFocused();
  }
  await ai.uncheck();
  await click("Save role");
  await expect(locate(".admin-content .account-message")).toContainText("Role saved.");

  await page.goto("/");
  await locate(".workspace-welcome [data-open]").waitFor();
  await button("Connections").press("Enter");
  async function checkSources(selector) {
    const sources = locate(selector);
    const readOnly = sources.getByRole("button", { name: /^Archive, sqlite, Read-only .*Gen 1 .*Open snapshot diagram$/i });
    const working = sources.getByRole("button", { name: /^Notes, sqlite, Working copy .*Open diagram$/i });
    await expect(sources.getByRole("button", { name: /^Browse rows in Notes, sqlite, Working copy .*Read only$/i })).toBeVisible();
    await expect(sources.getByRole("button", { name: /^(Test|Edit|Delete) / })).toHaveCount(0);
    for (const width of [390, 1440]) {
      await page.setViewportSize(viewport(width));
      await readOnly.press("Tab");
      await settleLayout(page);
      await expect(working).toBeFocused();
      assert.deepEqual(await page.evaluate(inspect), [], `${width}: ${selector}`);
    }
    return { readOnly, working };
  }
  const manager = await checkSources("#connections-list");
  await manager.working.press("Enter");
  await locate("#snapshot-open-design").click();
  await locate("#snapshot-design-editor").fill("CREATE TABLE notes (\n  id INTEGER PRIMARY KEY,\n  title TEXT NOT NULL,\n  body TEXT\n)");
  await locate("#snapshot-design-save").click();
  await locate("#snapshot-design-review").click();
  const change = locate("#snapshot-design-changes button");
  await expect(change).toHaveText("table · notes");
  await pair("working-design", locate("#snapshot-design-explore"), change);
  await reviewRebuild();

  await page.keyboard.press("Escape");
  await expect(locate("#snapshot-open-design")).toBeFocused();
  await importRows();
  await locate("#snapshot-back").click();
  const saved = locate("#workspaces-list").getByRole("button", { name: /^Open saved diagram Notes, sqlite · Working copy/i });
  await expect(saved).toBeVisible();
  await saved.press("Enter");
  await expect(locate("#snapshot-title")).toHaveText("Notes");
  await locate("#snapshot-back").click();
  await expect(saved).toBeVisible();
  const picker = await checkSources("#workspace-sources");
  await picker.readOnly.press("Enter");
  await locate("#snapshot-query").click();
  await page.getByRole("textbox", { name: "Query · main" })
    .fill("SELECT title FROM notes WHERE id = (SELECT max(id) FROM notes)");
  await page.keyboard.press("Shift+Tab");
  await expect(locate("#snapshot-explain")).toBeFocused();
  await page.keyboard.press("Enter");
  const grid = locate("#snapshot-grid");
  await expect(grid).toBeFocused();
  await expect(locate("#snapshot-read-status")).toContainText("Estimated plan");
  const plan = grid.getByRole("article", { name: "Execution plan" });
  await expect(plan).toContainText("SQLite · Estimated");
  const tree = plan.getByRole("list", { name: "Current plan operations" });
  const toggle = tree.getByRole("button");
  await pair("file-plan", plan.getByRole("button", { name: "Export plan + SQL" }), toggle);
  for (const expanded of [false, true]) {
    await page.keyboard.press("Space");
    await expect(toggle).toBeFocused();
    await expect(toggle).toHaveAttribute("aria-expanded", String(expanded));
    await expect(tree.locator("ul")).toBeVisible({ visible: expanded });
  }
}

async function sweep(browser, width, mobile) {
  const page = await browser.newPage({
    baseURL: origin, serviceWorkers: "block", viewport: viewport(width),
    locale: "en-US", timezoneId: "UTC", deviceScaleFactor: 1, reducedMotion: "reduce",
  });
  page.setDefaultTimeout(4000);
  await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
  // Hide blinking carets once per document, including fields inserted after navigation.
  await page.addInitScript(() => {
    const caret = new CSSStyleSheet();
    caret.replaceSync("input, textarea, [contenteditable] { caret-color: transparent !important }");
    document.adoptedStyleSheets.push(caret);
  });
  const failures = [];
  const verified = new Set();
  const reads = [];
  page.on("console", message => message.type() === "error" && failures.push("console error"));
  page.on("pageerror", error => failures.push(`page error ${error.name}`));
  page.on("request", r => {
    if (new URL(r.url()).origin !== origin) failures.push("Unexpected external request");
  });
  page.on("requestfailed", r => failures.push(
    `${r.method()} ${new URL(r.url()).pathname} ${r.failure().errorText}`));
  page.on("response", response => {
    const { pathname } = new URL(response.url());
    const status = response.status();
    if (status >= 400) return failures.push(`HTTP ${status} ${pathname}`);
    if (!Object.keys(mounts).some(prefix => pathname.startsWith(prefix))) return;
    const direct = assets.has(pathname) && response.url() === origin + pathname && !response.request().redirectedFrom();
    if (direct && status === 304 && verified.has(pathname)) return;
    if (!direct || status !== 200) return failures.push(`Unexpected asset response ${status} ${pathname}`);
    reads.push(response.body().then(body => {
      if (readFileSync(assets.get(pathname)).equals(body)) verified.add(pathname);
      else failures.push(`Stale asset ${pathname}`);
    }).catch(() => failures.push(`Unreadable asset ${pathname}`)));
  });
  const activity = [];
  page.on("requestfinished", r => {
    if (r.url() === origin + "/api/v1/activity" && r.frame() === page.mainFrame() && !r.redirectedFrom())
      activity.push([new URL(page.url()).pathname, r.method(), r.existingResponse()?.status()]);
  });

  const locate = page.locator.bind(page);
  async function view(name, selector, focused = false) {
    await (typeof selector === "string" ? locate(selector) : selector).waitFor();
    await page.waitForLoadState("networkidle");
    await Promise.all(reads.splice(0));
    await page.mouse.move(0, 0);
    if (!focused) await page.keyboard.press("Tab");
    await settleLayout(page);
    // Keep both reads passive. Playwright's caret hiding restyles every input on each shot.
    const capture = () => page.screenshot({ animations: "allow", caret: "initial" });
    const image = await capture();
    const id = `${page.viewportSize().width}-${name}`;
    writeFileSync(join(lane, "views", id + ".png"), image, { flag: "wx" });
    const second = await capture();
    if (!image.equals(second)) {
      writeFileSync(join(lane, id + "-second.png"), second, { flag: "wx" });
      failures.push(`${id} unstable pixels`);
    }
    for (const error of await page.evaluate(inspect)) failures.push(`${id} ${error}`);
    console.log(JSON.stringify({ view: id }));
  }

  await page.goto("/login?next=%2Faccount");
  await view("login", "input[autocomplete=username]");
  assert.equal(new URL(page.url()).origin, origin);
  await locate("input[autocomplete=username]").fill(login[1]);
  await locate("input[autocomplete=current-password]").fill(login[2])
    .catch(() => assert.fail("Isolated password entry failed"));
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL(origin + "/account");
  await view("account", ".account-access");
  await expect(locate(".account-profile code")).toHaveText(login[1]);
  await expect(locate(".account-profile")).toContainText("Administrator");
  for (const path of ["/", "/schemoo", "/schemer"])
    await expect(locate(`.account-access a[href="${path}"]`)).toBeVisible();

  await locate('.account-access a[href="/"]').click();
  await view("welcome", ".workspace-welcome");
  for (const [name, trigger, ready] of [
    ["workspaces", "[data-open]", "#workspaces-dialog .workspace-empty"],
    ["connections", "[data-connect]", '#connections-count:text-is("0 connections")'],
  ]) {
    // The workspace list can already be empty while diagram discovery is in flight.
    // Wait for this opening's response and render before Escape retires the picker.
    const discovery = name === "workspaces" && page.waitForResponse(response =>
      response.request().method() === "GET" && new URL(response.url()).pathname === "/api/v1/schemii/snapshot-workspaces");
    await locate(`.workspace-welcome ${trigger}`).click();
    if (discovery) {
      const diagrams = await discovery;
      assert(Array.isArray((await diagrams.json()).workspaces));
      await expect(locate("#snapshot-reload")).toBeEnabled();
    }
    await view(name, ready);
    await page.keyboard.press("Escape");
    await expect(locate("dialog:modal")).toHaveCount(0);
  }
  await locate('[data-layer="sql"]').click();
  await view("sql", "#sql-draft");

  await page.goto("/schemoo");
  const library = '#model-library[open] #library-content a[href="/"]';
  await locate(library).waitFor();
  await page.keyboard.press("Escape");
  const open = locate("#open-models");
  await open.press("Enter");
  await view("schemoo", library);
  await page.keyboard.press("Escape");
  await expect(open).toBeFocused();
  await expect(locate("#model-library")).toBeHidden();
  await expect(locate("#graph-status")).toHaveText("Use Open models to choose or create a model.");
  assert.deepEqual(await page.evaluate(inspect, true), [], "Missing ring after library dismissal");
  await page.goto("/schemer");
  await view("schemer", "#welcome-create");

  await page.goto("/system-map?stage=database&entry=get:/api/v1/readiness", { waitUntil: "networkidle" });
  await expect(locate("#flow-description")).toHaveText("/api/v1/readiness");
  const empty = "No target database call found";
  const stage = locate('[data-journey-stage="database"]');
  await expect(stage).toHaveAttribute("title", new RegExp(empty));
  await expect(locate("#step-state")).toContainText(empty);
  await expect(locate("#step-state")).toContainText("No provider call appears in the inspected source");
  if (width === 390) await locate("#entry-picker-trigger").click();
  await locate('[data-entry-id="patch:/api/v1/connections/{connection_id}"]').click();
  await stage.click();
  await expect(locate("#flow-list").getByText("Database boundary", { exact: true }).first()).toBeVisible();
  await Promise.all(reads.splice(0));
  assert.deepEqual(failures, [], `Artisan ${width}: ${failures.join(", ")}`);
  for (const file of ["system-map.js", "system-graph.js", "common/user-activity.js"])
    assert(verified.has("/assets/" + file), `Missing asset ${file}`);
  const missing = [...assets.keys()].filter(path => !verified.has(path));
  await page.evaluate(paths => Promise.all(paths.map(async path => { await (await fetch(path)).arrayBuffer(); })), missing);
  await Promise.all(reads.splice(0));
  assert.deepEqual(failures, [], `Artisan ${width}: ${failures.join(", ")}`);
  for (const path of assets.keys()) assert(verified.has(path), `Missing asset ${path}`);
  const expected = [["/", "POST", 204], ["/system-map", "POST", 204]];
  assert.deepEqual(activity, expected);
  if (mobile) {
    await mobile; // Both empty-state sweeps must finish before registration.
    await populated(page, view);
    await Promise.all(reads);
    expected.push(["/", "POST", 204]);
  }
  await page.close();
  assert.deepEqual(failures, [], failures.join(", "));
  assert.deepEqual(activity, expected);
}

// Keep the native network stack. Only the exact leased origin can bypass this dead proxy.
const browser = await chromium.launch({ args: [
  "--disable-partial-raster", // Rasterize whole tiles consistently at rounded edges.
  `--ignore-certificate-errors-spki-list=${spki}`,
  "--proxy-server=http://blocked.invalid:9",
  "--host-resolver-rules=MAP blocked.invalid ~NOTFOUND",
  `--proxy-bypass-list=<-loopback>;${origin}`,
] });
try {
  const mobile = sweep(browser, 390);
  await Promise.all([mobile, sweep(browser, 1440, mobile)]);
} finally {
  await browser.close();
}
