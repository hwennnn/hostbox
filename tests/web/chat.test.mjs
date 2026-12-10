// The screen view hostbox mcp serves to a chat, on a stand-in chat that answers its tools/call.
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const SHOT = { content: [{ type: "image", data: "iVBO", mimeType: "image/png" }], isError: false };
const said = (value, isError = false) => ({ content: [{ type: "text", text: JSON.stringify(value) }], isError });
const inMinutes = (n) => new Date(Date.now() + n * 60000).toISOString();
const LINK = said({ url: "https://devbox.tail1234.ts.net/m/m_1/screen#c0de", expiresAt: inMinutes(5) });
const HTML = fs.readFileSync(new URL("../../hostbox/mcp/screen.html", import.meta.url), "utf8");
const IDS = ["screen", "dot", "name", "said", "take", "link", "note", "url"];
const HELD = said({ code: "control_held", message: "a person holds the controls", retryable: true }, true);

function load(hostCapabilities = { openLinks: {}, serverTools: {} }) {
  const element = (id) => {
    const tag = HTML.match(new RegExp(`<[^>]* id="${id}"[^>]*>`))[0]; // As the page starts.
    const at = { hidden: / hidden[ >]/.test(tag), disabled: / disabled[ >]/.test(tag), className: tag.match(/class="([^"]*)"/)?.[1] };
    return { ...at, on: {}, classList: { toggle(name, yes) { this[name] = yes; } }, addEventListener(type, fn) { this.on[type] = fn; } };
  };
  const page = Object.fromEntries(IDS.map((id) => [id, element(id)]));
  const [timers, sent, answers, listeners, doc] = [[], [], {}, [], { visibilityState: "visible" }];
  const parent = {
    postMessage(posted) {
      const message = JSON.parse(JSON.stringify(posted)); // A structured clone, out of the script's realm.
      sent.push(message);
      if (message.id === undefined) return;
      const key = message.method === "tools/call" ? message.params.name : message.method;
      const answer = key === "ui/initialize" ? { result: { protocolVersion: "2026-01-26", hostCapabilities } } : answers[key]?.shift();
      if (answer) setImmediate(() => deliver({ jsonrpc: "2.0", id: message.id, ...answer }));
    },
  };
  const deliver = (data, source = parent) => listeners.forEach((fn) => fn({ source, data }));
  Object.assign(doc, { body: {}, getElementById: (id) => page[id], addEventListener: (type, fn) => { doc[type] = fn; } });
  const context = vm.createContext({
    parent, document: doc, Map, Promise, JSON, Boolean, Error, URL,
    addEventListener: (type, fn) => listeners.push(fn),
    setTimeout: (fn, delay) => timers.push({ fn, delay }), clearTimeout() {},
  });
  vm.runInContext(fs.readFileSync(new URL("../../hostbox/mcp/screen.js", import.meta.url), "utf8"), context);
  const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate); };
  const tick = async () => { const timer = timers.shift(); timer.fn(); await settle(); return timer.delay; };
  const calls = () => sent.filter((m) => m.method === "tools/call").map((m) => [m.params.name, m.params.arguments]);
  const answer = (key, ...results) => (answers[key] ??= []).push(...results.map((result) => ({ result })));
  const refuse = (key, message) => (answers[key] ??= []).push({ error: { code: -32000, message } });
  const notify = (method, params, source) => deliver({ jsonrpc: "2.0", method, params }, source);
  const start = async (source) => {
    await settle();
    notify("ui/notifications/tool-input", { arguments: { machine: "m_1", width: 1280 } }, source);
    notify("ui/notifications/tool-result", said({ running: true }), source);
    await settle();
  };
  return { page, doc, sent, timers, calls, answer, refuse, notify, deliver, settle, tick, start };
}

test("it shows the screen from desktop_screenshot, and stops on control_held until it is handed back", async () => {
  const t = load();
  t.answer("desktop_screenshot", SHOT, HELD, SHOT);
  t.answer("desktop_status", said({ controller: "human" }), said({ controller: "agent" }));
  await t.start();
  assert.deepEqual(t.sent.slice(0, 2).map((m) => m.method), ["ui/initialize", "ui/notifications/initialized"]);
  assert.deepEqual([t.calls(), t.page.name.textContent], [[["desktop_screenshot", { machine: "m_1" }]], "m_1"]);
  assert.deepEqual([t.page.screen.src, t.page.screen.hidden, t.page.dot.className, t.page.said.textContent], ["data:image/png;base64,iVBO", false, "dot g", "live"]);
  assert.equal(await t.tick(), 500);
  assert.deepEqual([t.page.dot.className, t.page.screen.hidden, t.page.take.hidden], ["dot a", true, true]);
  assert.equal(t.page.said.textContent, "A person has control. The screen is hidden here until they hand it back.");
  assert.deepEqual([await t.tick(), await t.tick()], [2000, 2000]);
  assert.deepEqual(t.calls().map(([name]) => name).slice(1), ["desktop_screenshot", "desktop_status", "desktop_status"]);
  assert.equal(await t.tick(), 0);
  assert.deepEqual([t.calls().at(-1)[0], t.page.said.textContent], ["desktop_screenshot", "live"]);
  assert.deepEqual([t.page.screen.hidden, t.page.take.hidden], [false, false]);
});

test("before the first frame it is connecting, and Take control waits for the machine", async () => {
  assert.ok(HTML.indexOf('id="link"') < HTML.indexOf('id="screen"'), "the link shows under the bar, above the frame");
  const t = load();
  await t.settle();
  assert.deepEqual([t.page.dot.className, t.page.screen.hidden, t.page.take.disabled, t.page.link.hidden], ["dot a pulse", false, true, true]);
  t.notify("ui/notifications/tool-input", { arguments: { machine: "m_1" } });
  assert.deepEqual([t.page.take.disabled, t.page.screen.alt, t.page.name.title], [false, "m_1 screen, view only", "m_1"]);
});

test("a refusal says what happens next", async () => {
  const t = load();
  t.refuse("desktop_screenshot", "timed out");
  t.answer("desktop_screenshot", { content: [], isError: false }, said({ code: "not_found", message: "no machine m_1" }, true));
  await t.start();
  assert.deepEqual([t.page.said.textContent, t.page.dot.className], ["Can't reach m_1 through this chat (timed out). Retrying.", "dot r"]);
  assert.equal(await t.tick(), 5000);
  assert.equal(t.page.said.textContent, "No screen from hostbox. Retrying.");
  assert.equal(await t.tick(), 5000);
  assert.equal(t.page.said.textContent, "no machine m_1. Retrying.");
});

test("it asks nothing while the chat's tab is hidden, and nothing after teardown", async () => {
  const t = load();
  t.answer("desktop_screenshot", SHOT, SHOT, SHOT);
  await t.start({});
  assert.equal(t.calls().length, 0, "a message from anything but the chat is ignored");
  await t.start();
  const show = async (state) => ((t.doc.visibilityState = state), t.doc.visibilitychange(), await t.settle());
  await show("hidden");
  await t.tick();
  assert.equal(t.calls().length, 1);
  await show("visible");
  assert.equal(t.calls().length, 2);
  t.deliver({ jsonrpc: "2.0", id: 9, method: "ui/resource-teardown", params: { reason: "closed" } });
  assert.deepEqual(t.sent.at(-1), { jsonrpc: "2.0", id: 9, result: {} });
  while (t.timers.length) await t.tick();
  assert.equal(t.calls().length, 2);
});

test("Take control opens a fresh desktop_view link, or shows it where the chat opens none", async () => {
  const QUERY = said({ url: "https://devbox.tail1234.ts.net/m/m_1/screen?x=1#c0de", expiresAt: inMinutes(2) });
  const cases = [[{ openLinks: {} }, {}, true, LINK], [{ openLinks: {} }, null, false, LINK], [{}, null, false, LINK], [{}, null, false, QUERY]];
  for (const [capabilities, opened, hidden, link] of cases) {
    const t = load(capabilities);
    t.answer("desktop_view", link);
    t.answer("desktop_screenshot", SHOT);
    if (opened) t.answer("ui/open-link", opened);
    await t.start();
    t.page.take.on.click();
    await t.settle();
    assert.deepEqual(t.calls().at(-1), ["desktop_view", { machine: "m_1" }]);
    const url = link === QUERY ? "https://devbox.tail1234.ts.net/m/m_1/screen?x=1&control=#c0de" : "https://devbox.tail1234.ts.net/m/m_1/screen?control=#c0de";
    const asked = t.sent.filter((m) => m.method === "ui/open-link");
    assert.deepEqual(asked.map((m) => m.params.url), capabilities.openLinks ? [url] : []);
    if (!opened && capabilities.openLinks) t.deliver({ jsonrpc: "2.0", id: asked[0].id, error: { code: -32000, message: "denied" } });
    await t.settle();
    assert.deepEqual([t.page.link.hidden, t.page.url.textContent, t.page.take.disabled], [hidden, url, false]);
    const minutes = link === QUERY ? 2 : 5;
    assert.equal(t.page.note.textContent, `Your chat can't open links. Paste this in your browser to take control (works once, expires in ${minutes} min):`);
    if (!opened) continue;
    assert.deepEqual([t.page.said.textContent, t.page.dot.className], ["Opened in your browser", "dot g"]);
    t.answer("desktop_screenshot", SHOT, HELD);
    await t.tick();
    assert.equal(t.page.said.textContent, "Opened in your browser", "a frame keeps it");
    await t.tick();
    assert.match(t.page.said.textContent, /^A person has control/);
  }
});

test("a link that comes back after teardown is never opened", async () => {
  const t = load();
  t.answer("desktop_screenshot", SHOT);
  await t.start();
  t.page.take.on.click();
  await t.settle();
  const asked = t.sent.findLast((m) => m.params?.name === "desktop_view");
  t.deliver({ jsonrpc: "2.0", id: 9, method: "ui/resource-teardown", params: { reason: "closed" } });
  t.deliver({ jsonrpc: "2.0", id: asked.id, result: LINK });
  await t.settle();
  assert.equal(t.sent.filter((m) => m.method === "ui/open-link").length, 0);
  assert.equal(t.page.link.hidden, true, "nor shown");
});

test("a view torn down while the chat decides on the link shows nothing", async () => {
  const t = load();
  t.answer("desktop_screenshot", SHOT);
  t.answer("desktop_view", LINK);
  await t.start();
  t.page.take.on.click();
  await t.settle();
  assert.equal(t.sent.filter((m) => m.method === "ui/open-link").length, 1);
  t.deliver({ jsonrpc: "2.0", id: 9, method: "ui/resource-teardown", params: { reason: "closed" } });
  await t.settle();
  assert.deepEqual([t.page.link.hidden, t.page.take.disabled], [true, true]);
});
