import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { chromium } from "@playwright/test";

async function mount(page) {
  const head = readFileSync("src/schemii/schemii/web/index.html", "utf8")
    .split("</head>")[0].replace(/<link rel="(?:module)?preload"[^>]*>/g, "");
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== "https://grid.invalid") return route.abort();
    if (url.pathname === "/") return route.fulfill({
      contentType: "text/html",
      body: head + '</head><body><div id="results" class="sql-results" tabindex="0" style="height:400px"></div></body></html>',
    });
    if (!url.pathname.startsWith("/assets/")) return route.abort();
    const asset = url.pathname.replace("/assets/common/", "common/web/assets/").replace(/^\/assets\//, "schemii/web/assets/");
    return route.fulfill({ path: "src/schemii/" + asset });
  });
  await page.goto("https://grid.invalid");
  await page.evaluate(async () => {
    const { createResultView } = await import("/assets/console-results.js");
    const { createConsolePaging } = await import("/assets/console-paging.js");
    const results = document.querySelector("#results");
    const columns = ["integer", "bigint", "integer", "numeric", "text"].map((dataType, i) =>
      ({ name: ["order_id", "book_id", "quantity", "price", "notes"][i], dataType }));
    const main = { executionId: "query", summary: { id: "one", statementIndex: 0, command: "SELECT" }, resultSet: {} };
    const other = { ...main, page: { columns, rows: [[0, 0, 0, 0, "other"]] } };
    let active = main;
    const view = createResultView({ results, managedAvailable: () => true });
    const cursors = [];
    const paging = createConsolePaging({
      results, view, activeTab: () => active, available: () => true, isCurrent: () => true,
      request: (_, load) => load(), display: tab => view.render(tab), displayTabInfo() {},
      onError(error) { throw error; },
      api: {
        async getConsoleResultPage(_workspace, _execution, _id, { cursor = 0 } = {}) {
          cursors.push(cursor);
          if (cursor === 100) await new Promise(resolve => { window.releasePage = resolve; });
          const end = Math.min(1247, cursor + 100);
          const rows = Array.from({ length: end - cursor }, (_, i) => {
            const id = cursor + i + 1;
            return [id, "9007199254740993", 2, "13.90", id === 1000 ? "L".repeat(500) : id % 2 ? null : "a\nb"];
          });
          return { columns, rows, nextCursor: end < 1247 ? end : null };
        },
      },
    });
    window.fixture = {
      main, cursors,
      projectNoColumns() {
        active = { ...other, page: { columns: [], rows: [[], [], []] } };
        view.render(active);
      },
      select(tab) {
        active = tab === 1 ? main : tab === 2 ? other : { ...other };
        view.render(active);
      },
      bottom() { results.scrollTop = results.scrollHeight; },
    };
    await paging.first(main);
  });
}

function layout() {
  const grid = document.querySelector("table");
  const results = document.querySelector("#results");
  const rows = [...grid.querySelectorAll("tbody tr[aria-rowindex]")];
  const first = rows[0].getBoundingClientRect();
  const last = rows.at(-1).getBoundingClientRect();
  const heading = grid.tHead.rows[0].cells[1].getBoundingClientRect();
  const marker = rows[0].cells[0].getBoundingClientRect();
  const footer = results.querySelector("footer").getBoundingClientRect();
  return {
    position: [results.scrollLeft, results.scrollTop],
    widths: [marker.width, heading.x, ...Array.from(grid.tHead.rows[0].cells, th => th.getBoundingClientRect().width)],
    pinned: [marker.x, heading.y, footer.left, footer.bottom],
    count: grid.getAttribute("aria-rowcount"), last: rows.at(-1).cells[0].textContent,
    bodyCount: grid.tBodies[0].rows.length, elements: grid.querySelectorAll("*").length,
    filled: first.top <= heading.bottom && last.bottom >= footer.top - 1,
    indexed: rows.every((row, i) => +row.getAttribute("aria-rowindex") === +rows[0].cells[0].textContent + i + 1 &&
      row.cells[0].textContent === row.cells[1].textContent && row.cells[0].scope === "row"),
  };
}

test("SQL grid bounds rendering while paging, resizing and restoring cached or evicted tabs", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(2500);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await mount(page);
  const initial = await page.evaluate(layout);
  assert.equal(initial.count, "101");
  assert.equal(initial.filled, true);
  assert.ok(initial.bodyCount < 50);

  // Complete the second request while another result is on screen.
  await page.evaluate(() => window.fixture.bottom());
  await page.waitForFunction(() => window.releasePage);
  const before = await page.evaluate(layout);
  await page.evaluate(() => { window.fixture.select(2); window.releasePage(); });
  await page.waitForFunction(() => window.fixture.main.page.rows.length === 200);
  assert.equal(await page.locator("tbody td").last().textContent(), "other");
  await page.evaluate(() => window.fixture.select(1));
  assert.deepEqual((await page.evaluate(layout)).position, before.position);

  for (let count = 200; count < 1247; count += 100) {
    const current = await page.evaluate(layout);
    assert.equal(current.count, String(count + 1));
    assert.ok(current.bodyCount < 50 && current.elements < initial.elements + 120);
    assert.ok(current.filled && current.indexed);
    assert.deepEqual(current.widths, initial.widths);
    assert.deepEqual(current.pinned, initial.pinned);
    const scrollTop = await page.evaluate(() => {
      window.fixture.bottom();
      return document.querySelector("#results").scrollTop;
    });
    await page.waitForFunction(expected => window.fixture.main.page.rows.length === expected, Math.min(1247, count + 100));
    assert.equal(await page.evaluate(() => document.querySelector("#results").scrollTop), scrollTop);
  }
  assert.equal(await page.locator("[role=status]").textContent(), "1247 rows loaded · end of result");
  assert.deepEqual(await page.evaluate(() => window.fixture.cursors), Array.from({ length: 13 }, (_, i) => i * 100));

  assert.ok(await page.evaluate(() => window.fixture.main.page.rows.every((row, index) => row[0] === index + 1)));
  await page.locator("#results").press("End");
  await page.waitForFunction(() => {
    const results = document.querySelector("#results");
    return results.scrollTop + results.clientHeight === results.scrollHeight &&
      results.querySelector('tr[aria-rowindex="1248"]');
  });
  const end = await page.evaluate(layout);
  assert.equal(end.last, "1247");
  assert.equal(end.count, "1248");
  assert.deepEqual(end.widths, initial.widths);
  assert.ok(end.filled && end.indexed && end.bodyCount < 50);
  assert.deepEqual(await page.locator('tr[aria-rowindex="1248"] td').allTextContents(), ["1247", "9007199254740993", "2", "13.90", "NULL"]);

  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => {
    const results = document.querySelector("#results");
    results.scrollLeft = 100;
    results.scrollTop = 1000 * results.querySelector("tbody th").getBoundingClientRect().height - 100;
  });
  await page.waitForFunction(() => document.querySelector('tr[aria-rowindex="1001"]'));
  const mobile = await page.evaluate(layout);
  assert.equal(mobile.position[0], 100);
  assert.deepEqual(mobile.pinned, [0, 0, 0, 400]);
  assert.ok(mobile.filled && mobile.indexed);
  assert.equal(await page.locator('tr[aria-rowindex="1001"] td').last().getAttribute("title"), "L".repeat(500));
  for (const tabs of [[2, 1], [2, 3, 1]]) {
    await page.evaluate(tabs => tabs.forEach(tab => window.fixture.select(tab)), tabs);
    assert.deepEqual(await page.evaluate(layout), mobile);
  }

  await page.evaluate(async () => {
    // Select a previous tab while the results pane is collapsed.
    window.fixture.select(2);
    const results = document.querySelector("#results");
    results.style.display = "none";
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    window.fixture.select(1);
  });
  await page.evaluate(() => { document.querySelector("#results").style.display = ""; });
  await page.waitForFunction(y => document.querySelector("#results").scrollTop === y, mobile.position[1]);
  assert.deepEqual(await page.evaluate(layout), mobile);

  // The same pixel offset can be beyond the last row with desktop padding.
  await page.evaluate(() => window.fixture.bottom());
  await page.waitForFunction(() => document.querySelector('tr[aria-rowindex="1248"]'));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForFunction(y => document.querySelector("#results").scrollTop === y, end.position[1]);
  assert.deepEqual(await page.evaluate(layout), end);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => { document.querySelector("#results").scrollLeft = 100; });
  await page.locator("#results").press("Home");
  await page.waitForFunction(() => !document.querySelector("#results").scrollTop &&
    document.querySelector('tr[aria-rowindex="2"]'));
  const top = await page.evaluate(layout);
  assert.deepEqual(top.widths, mobile.widths);
  assert.ok(top.filled && top.indexed);
  assert.equal(await page.locator('tr[aria-rowindex="3"] td').last().textContent(), '"a\\nb"');
  await page.evaluate(() => window.fixture.projectNoColumns());
  assert.deepEqual(await page.locator("tbody th").allTextContents(), ["1", "2", "3"]);
  assert.equal(await page.locator("footer button").count(), 0);
  assert.deepEqual(errors, []);
});
