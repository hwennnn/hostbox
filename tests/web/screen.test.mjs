// The viewer's script on a stand-in page: what it says before and after a frame,
// and when a person's keys and clicks may reach the guest.
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";
import zlib from "node:zlib";
import "./inflate.mjs";

const web = new URL("../../hostbox/web/", import.meta.url);
const rfb = await import(new URL("rfb.js", web));
const GREETING = Buffer.concat([
  Buffer.from("RFB 003.008\n"),
  Buffer.from([1, 1, 0, 0, 0, 0]),
  Buffer.from([0, 4, 0, 2, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0, 0, 0, 0, 0]),
]);
const FRAME = Buffer.concat([Buffer.from([0, 0, 0, 1, 0, 0, 0, 0, 0, 4, 0, 2, 0, 0, 0, 0]), Buffer.alloc(32, 7)]);
const SINCE = "2026-11-21T12:04:00Z";
const UNSURE = "the agent's input may still be running in the machine, so it stays blind and yours waits";
const AGENT = { running: true, controller: "agent", controllerSince: SINCE, yours: false, humanRequested: null };

function load(search = "") {
  let painted = 0;
  const element = () => {
    const on = {}, classes = new Set();
    return {
      on, classes, lastChild: {}, dataset: {}, append() {}, focus: () => on.focus?.(), setAttribute(name, value) { this[name] = value; },
      classList: { toggle: (name, yes) => (yes ? classes.add(name) : classes.delete(name)) },
      replaceChildren(...all) { [this.children, this.textContent] = [all, all.map((c) => c.textContent ?? c).join("")]; },
      addEventListener: (type, fn) => { on[type] = fn; },
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 4, height: 2 }),
    };
  };
  const page = Object.fromEntries(["screen", "size", "said", "why", "take", "back", "holds", "asked", "mode"].map((id) => [id, element()]));
  page.screen.parentElement = element();
  page.holds.parentElement = element();
  page.screen.getContext = () => ({ putImageData: () => painted++, drawImage: () => painted++ });
  const [timers, sockets, asked, doc] = [[], [], [], {}];
  const reply = { status: AGENT, takeover: [200, { ...AGENT, controller: "human", yours: true }], handback: [200, AGENT] };
  class Socket {
    readyState = 1;
    sent = [];
    constructor() { sockets.push(this); }
    send(bytes) { this.sent.push([...bytes]); }
    close() { this.closed = true; }
  }
  const fetch = async (path, { body, signal }) => {
    const sent = JSON.parse(body);
    asked.push([path, sent]);
    // reply.wait answers a status that waits: "hang" until its signal ends it.
    if (sent.waitSeconds && reply.wait === "hang") return new Promise((_, no) => signal.addEventListener("abort", no));
    // reply.held holds a plain status until the test lets it go.
    if (!sent.waitSeconds && sent.action === "status" && reply.held) await new Promise((go) => reply.held.push(go));
    const told = sent.waitSeconds && reply.wait ? reply.wait : reply[sent.action];
    const [code, json] = sent.purpose ? [200, { ticket: "t", url: "/vnc" }] : Array.isArray(told) ? told : [200, told];
    return { ok: code === 200, json: async () => json };
  };
  const source = fs.readFileSync(new URL("screen.js", web), "utf8")
    .replace(/^import .*$/m, "").replaceAll("export const", "const");
  const context = vm.createContext({
    ...rfb, Uint8Array, Date, AbortSignal, AbortController, URLSearchParams, Map, ImageData: class {}, WebSocket: Socket, fetch,
    location: { hash: "", search, protocol: "http:", host: "localhost" },
    history: { replaceState() {} },
    document: { title: "", body: { dataset: { machine: "m_1", name: "desk" } }, getElementById: (id) => page[id], createElement: element, addEventListener: (type, fn) => { doc[type] = fn; } },
    crypto: { randomUUID: () => "key" },
    setTimeout: (fn, delay, ...args) => { const timer = { fn, delay, args }; timers.push(timer); return timer; },
    clearTimeout: (timer) => timers.includes(timer) && timers.splice(timers.indexOf(timer), 1),
  });
  vm.runInContext(source, context);
  const settle = () => new Promise(setImmediate);
  const run = async (name) => {
    const timer = timers.splice(timers.findIndex(({ fn }) => fn.name === name), 1)[0];
    timer.fn(...timer.args);
    await settle();
    return timer.delay;
  };
  // The decoder answers once its promise settles, as it does in a browser.
  const heard = async (socket, ...all) => (all.forEach((data) => socket.onmessage({ data })), await settle());
  const framed = (socket) => heard(socket, GREETING, FRAME);
  const typed = (socket) => socket.sent.filter(([kind]) => kind === 4 || kind === 5);
  const press = (key = "a", code = "KeyA") => ["keydown", "keyup"].forEach((type) => page.screen.on[type]({ key, code, preventDefault() {} }));
  const access = () => asked.filter(([path]) => path.endsWith("/access")).map(([, body]) => body.viewOnly);
  const held = async () => (await settle(), await framed(sockets[0]), await settle(), await framed(sockets[1]));
  return { document: context.document, page, doc, sockets, timers, reply, asked, settle, run, heard, framed, typed, press, access, held, painted: () => painted };
}

test("the viewer is connected only once a frame is drawn, and backs off until then", async () => {
  const t = load();
  const said = () => t.page.said.children?.[1];
  const retry = async () => (t.sockets.at(-1).onclose(), t.run("watch"));
  await t.settle();
  await t.heard(t.sockets[0], GREETING);
  assert.notEqual(said(), "connected");
  assert.equal(t.painted(), 0);
  const delays = [];
  for (let i = 0; i < 3; i++) {
    delays.push(await retry());
    await t.heard(t.sockets.at(-1), GREETING);
  }
  assert.deepEqual(delays, [1000, 2000, 4000]);
  await t.heard(t.sockets.at(-1), FRAME);
  assert.deepEqual([said(), t.painted(), t.page.screen.hidden], ["connected", 1, false]);
  assert.equal(await retry(), 1000);
});

test("a frame decoded after its connection closed or was replaced is not drawn, nor its error said", { timeout: 5000 }, async () => {
  const zrle = (tile, data = zlib.deflateSync(Buffer.from(tile), { finishFlush: zlib.constants.Z_SYNC_FLUSH })) =>
    Buffer.concat([Buffer.from([0, 0, 0, 1, 0, 0, 0, 0, 0, 4, 0, 2, 0, 0, 0, 16, 0, 0, 0, data.length]), data]);
  let t = load();
  const said = () => t.page.said.children?.[1];
  await t.settle();
  const [ws] = t.sockets;
  await t.heard(ws, GREETING);
  const late = ws.onmessage({ data: zrle([1, 12, 34, 56]) });
  ws.readyState = 3;
  ws.onclose();
  await late;
  assert.deepEqual([said(), t.painted()], ["reconnecting", 0]);
  // The control connection replaces the view-only one once it draws, while that one still inflates.
  t = load();
  await t.settle();
  await t.framed(t.sockets[0]);
  t.page.take.on.click();
  await t.settle();
  const [old, control] = t.sockets;
  await t.heard(control, GREETING);
  const cut = old.onmessage({ data: zrle([1, 255]) });
  control.onmessage({ data: FRAME });
  await cut;
  await new Promise((done) => setTimeout(done, 50));
  assert.deepEqual([said(), old.closed], ["connected", true]);
});

test("keys and clicks reach the guest only once this page holds control on its control connection", async () => {
  const t = load();
  const { take, holds, screen } = t.page;
  await t.settle();
  await t.framed(t.sockets[0]);
  assert.deepEqual([take.textContent, take.disabled, t.access()], ["Take control", false, [true]]);
  assert.match(holds.textContent, /^The agent has had control since \d\d:\d\d\. You are watching; nothing you type is sent\.$/);
  t.press();
  t.reply.takeover = [503, { error: { code: "host_unavailable", message: UNSURE } }];
  take.on.click();
  await t.settle();
  assert.equal(holds.textContent, "Not in control. Nothing you type is sent. hostbox could not confirm the agent stopped. Press Take control to try again.");
  assert.equal(holds.title.split("\n")[1], UNSURE);
  assert.deepEqual([take.textContent, take.disabled, t.page.back.hidden, t.sockets.length], ["Take control", false, false, 1]);
  t.press();
  assert.deepEqual(t.typed(t.sockets[0]), []);
  t.reply.takeover = [200, { ...AGENT, controller: "human", yours: true }];
  take.on.click();
  await t.settle();
  assert.deepEqual([t.sockets.length, t.access()], [2, [true, false]]);
  assert.equal(holds.textContent, "Taking control. Nothing you type is sent yet.");
  t.press();
  assert.deepEqual(t.typed(t.sockets[1]), []);
  await t.framed(t.sockets[1]);
  assert.ok(t.sockets[0].closed && !t.sockets[1].closed);
  assert.deepEqual([take.textContent, screen.parentElement.classes.has("held"), t.page.back.hidden], ["Hand back", true, true]);
  assert.equal(holds.textContent, "You have control. What you type goes to this screen.");
  assert.deepEqual([t.page.mode.textContent, t.document.title, holds.role], ["you control", "you control · desk screen · hostbox", "status"]);
  screen.on.blur();
  assert.equal(holds.textContent, "You have control, but the screen is not selected. Click the screen to type.");
  assert.ok(!screen.parentElement.classes.has("typing") && !holds.parentElement.classes.has("on"));
  screen.focus();
  assert.ok(screen.parentElement.classes.has("typing") && holds.parentElement.classes.has("on"));
  t.press();
  screen.on.mousedown({ button: 2, clientX: 3, clientY: 1, preventDefault() {} });
  assert.deepEqual(t.typed(t.sockets[1]), [[4, 1, 0, 0, 0, 0, 0, 0x61], [4, 0, 0, 0, 0, 0, 0, 0x61], [5, 4, 0, 3, 0, 1]]);
  t.reply.status = { ...AGENT, controller: "human", yours: false };
  await t.run("look");
  assert.match(holds.textContent, /^Another window took control at \d\d:\d\d\. Nothing you type is sent from here\. Take control takes it back\.$/);
  assert.deepEqual([holds.role, t.page.mode.textContent, t.document.title], ["alert", "view only", "desk screen · hostbox"]);
  assert.deepEqual([take.textContent, screen.parentElement.classes.has("held")], ["Take control", false]);
  t.press();
  assert.deepEqual(t.typed(t.sockets[1]).slice(3), [[5, 0, 0, 3, 0, 1]], "the held button is let go, and nothing more");
  assert.deepEqual(t.access(), [true, false, true]);
});

test("hand back swaps to a view-only connection first, and a lapse says why", async () => {
  const t = load("?control");
  const { take, holds } = t.page;
  await t.settle();
  await t.framed(t.sockets[0]);
  await t.settle();
  await t.framed(t.sockets[1]);
  assert.equal(take.textContent, "Hand back");
  t.page.screen.on.keydown({ key: "Shift", code: "ShiftLeft", preventDefault() {} });
  take.on.click();
  assert.deepEqual([holds.textContent, take.textContent, take.disabled], ["Handing back. Nothing you type is sent.", "Hand back", true]);
  t.press();
  await t.settle();
  assert.deepEqual(t.typed(t.sockets[1]), [[4, 1, 0, 0, 0, 0, 0xff, 0xe1], [4, 0, 0, 0, 0, 0, 0xff, 0xe1]]);
  assert.deepEqual([t.sockets.length, t.access(), t.sockets[1].closed], [3, [true, false, true], undefined]);
  await t.framed(t.sockets[2]);
  assert.ok(t.sockets[1].closed);
  assert.match(holds.textContent, /^The agent has (had )?control/);
  t.reply.status = { ...AGENT, humanRequested: { reason: "Pass the CAPTCHA", at: SINCE } };
  await t.run("look");
  assert.deepEqual([t.page.asked.hidden, t.page.asked.textContent], [false, "Asks for a person: Pass the CAPTCHA"]);
  take.on.click();
  await t.settle();
  await t.framed(t.sockets[3]);
  t.sockets[3].onclose();
  assert.equal(holds.textContent, "You have control, but the screen is disconnected. Nothing you type is sent until it is back.");
  assert.deepEqual([t.page.mode.textContent, holds.role, t.page.screen.parentElement.classes.has("held")], ["view only", "alert", false]);
  assert.equal(take.textContent, "Hand back");
  t.reply.status = AGENT;
  await t.run("look");
  assert.match(holds.textContent, /^This page lost the screen at \d\d:\d\d, so the agent has control again\. Nothing you type is sent\.$/);
});

test("a read that another session holds control ends a takeover still waiting for its frame", async () => {
  const t = load("?control");
  await t.settle();
  await t.framed(t.sockets[0]);
  await t.settle();
  t.reply.status = { ...AGENT, controller: "human", yours: false };
  await t.run("look");
  assert.match(t.page.holds.textContent, /^Another window took control/);
  await t.framed(t.sockets[1]);
  t.press();
  assert.equal(t.page.take.textContent, "Take control");
  assert.match(t.page.holds.textContent, /^Another window took control/);
  assert.equal(t.page.screen.parentElement.classes.has("held"), false);
  assert.deepEqual(t.typed(t.sockets[1]), []);
});

test("a status read sent before the takeover answered does not end it", async () => {
  const t = load();
  await t.settle();
  await t.framed(t.sockets[0]);
  const timer = t.timers.findIndex(({ fn }) => fn.name === "look");
  const reading = t.timers.splice(timer, 1)[0].fn();
  t.page.take.on.click();
  await reading;
  await t.settle();
  await t.framed(t.sockets[1]);
  assert.equal(t.page.screen.parentElement.classes.has("held"), true);
});

test("a hand-back that fails says so and offers it again, and sends nothing", async () => {
  const t = load("?control");
  await t.held();
  t.reply.handback = [503, { error: { code: "host_unavailable", message: "hostboxd is restarting." } }];
  t.reply.status = { ...AGENT, controller: "human", yours: true };
  t.page.take.on.click();
  await t.settle();
  assert.equal(t.page.holds.textContent, "Not handed back. Nothing you type is sent. hostbox could not confirm the hand-back. Press Hand back to try again.");
  assert.equal(t.page.holds.title.split("\n")[1], "hostboxd is restarting");
  assert.deepEqual([t.page.take.textContent, t.page.take.disabled, t.access()], ["Hand back", false, [true, false, true]]);
  await t.framed(t.sockets[2]);
  await t.run("look");
  assert.match(t.page.holds.textContent, /^Not handed back/);
  t.press();
  assert.deepEqual(t.typed(t.sockets[2]), []);
  t.reply.handback = [200, AGENT];
  t.page.take.on.click();
  await t.settle();
  assert.match(t.page.holds.textContent, /^The agent has (had )?control/);
});

test("a button let go outside the screen is let go in the guest", async () => {
  const t = load("?control");
  await t.held();
  const at = { button: 0, clientX: 3, clientY: 1, preventDefault() {} };
  t.page.screen.on.mousedown(at);
  t.doc.mouseup({ ...at, clientX: 40 });
  t.doc.mouseup({ ...at, clientX: 40 });
  t.page.screen.on.mousedown(at);
  t.page.screen.on.mousemove({ ...at, buttons: 0 });
  assert.deepEqual(t.typed(t.sockets[1]).map(([, mask, , x]) => [mask, x]), [[1, 3], [0, 3], [1, 3], [0, 3]]);
});

test("a screen that is not running has no one in control, and unsure can hand back", async () => {
  const t = load();
  await t.settle();
  await t.framed(t.sockets[0]);
  t.reply.takeover = [503, { error: { code: "host_unavailable", message: UNSURE } }];
  t.page.take.on.click();
  await t.settle();
  t.page.back.on.click();
  await t.settle();
  assert.ok(t.asked.some(([, body]) => body.action === "handback"));
  assert.match(t.page.holds.textContent, /^The agent has (had )?control/);
  t.reply.status = { ...AGENT, running: false, humanRequested: { reason: "Pass the CAPTCHA", at: SINCE } };
  t.sockets[0].onclose();
  assert.match(t.page.holds.textContent, /^The agent has (had )?control/, "reconnecting is not stopped");
  await t.run("watch");
  t.sockets.at(-1).onclose();
  await t.settle();
  assert.equal(t.page.holds.textContent, "No one has control: the screen is not running.");
  assert.deepEqual([t.page.asked.hidden, t.page.take.disabled], [true, true]);
});

test("a takeover answered as another session's sends nothing and says whose it is", async () => {
  const t = load(); await t.settle(); await t.framed(t.sockets[0]);
  t.reply.takeover = [200, { ...AGENT, controller: "human", yours: false }];
  t.page.take.on.click(); await t.settle();
  for (const socket of t.sockets) await t.framed(socket);
  t.press();
  assert.match(t.page.holds.textContent, /^Another window took control/);
  assert.deepEqual(t.sockets.flatMap(t.typed), []);
});

test("a held key repeats and lets go as the key it pressed, and a wheel step is where it turned", async () => {
  const t = load("?control"); await t.held();
  const event = (key, code) => ({ key, code, preventDefault() {} });
  t.page.screen.on.keydown(event("Shift", "ShiftLeft"));
  t.page.screen.on.keydown(event("A", "KeyA"));
  t.page.screen.on.keyup(event("Shift", "ShiftLeft"));
  t.page.screen.on.keydown(event("a", "KeyA"));
  t.page.screen.on.keyup(event("a", "KeyA"));
  const keys = t.typed(t.sockets[1]).filter(([kind]) => kind === 4).map((k) => [k[1], k[7]]);
  assert.deepEqual(keys.filter(([, sym]) => sym === 65 || sym === 97), [[1, 65], [1, 65], [0, 65]]);
  t.page.screen.on.mousemove({ clientX: 1, clientY: 0, buttons: 0 });
  t.page.screen.on.wheel({ clientX: 3, clientY: 1, deltaY: 120, deltaX: 0, preventDefault() {} });
  assert.deepEqual(t.typed(t.sockets[1]).slice(-2), [[5, 16, 0, 3, 0, 1], [5, 0, 0, 3, 0, 1]]);
});

test("the page waits for the desktop to move, ends its wait when hidden, and polls a hostboxd that cannot wait", async () => {
  const t = load();
  const reads = () => t.asked.filter(([path]) => path.endsWith("/desktop")).map(([, body]) => body);
  const next = () => t.timers.filter(({ fn }) => fn.name === "look").map(({ delay }) => delay);
  await t.settle();
  await t.framed(t.sockets[0]);
  assert.deepEqual([reads(), next()], [[{ action: "status" }], [0]]);
  const asking = { ...AGENT, humanRequested: { reason: "Pass the CAPTCHA", at: SINCE } };
  t.reply.wait = [200, asking];
  await t.run("look");
  assert.deepEqual(reads()[1], { action: "status", waitSeconds: 50, seen: AGENT });
  assert.deepEqual([t.page.asked.hidden, t.page.asked.textContent, next()], [false, "Asks for a person: Pass the CAPTCHA", [0]]);
  t.reply.wait = "hang";
  const held = t.run("look");
  await t.settle();
  assert.deepEqual(reads()[2].seen, asking);
  t.document.hidden = true;
  t.doc.visibilitychange();
  await held;
  await t.settle();
  assert.deepEqual(next(), [0], "the hidden page's wait ended");
  await t.run("look");
  assert.deepEqual([reads()[3], next()], [{ action: "status" }, [2000]]);
  t.document.hidden = false;
  t.doc.visibilitychange();
  await t.settle();
  assert.deepEqual([reads()[4].waitSeconds, next()], [50, []]);
  t.reply.wait = [400, { error: { code: "unknown_field", message: "unknown field 'seen'" } }];
  t.document.hidden = true;
  t.doc.visibilitychange();
  await t.settle();
  t.document.hidden = false;
  await t.run("look");
  assert.deepEqual([reads().slice(-2), next()], [[{ action: "status", waitSeconds: 50, seen: AGENT }, { action: "status" }], [2000]]);
  await t.run("look");
  assert.deepEqual([reads().at(-1), next()], [{ action: "status" }, [2000]]);
});

test("a page shown again while a refused wait's plain read is out starts no second loop", async () => {
  // Review: the read was marked done before that plain read ended, so showing the page started another.
  const t = load();
  const reads = () => t.asked.filter(([path]) => path.endsWith("/desktop")).map(([, body]) => body);
  await t.settle();
  await t.framed(t.sockets[0]);
  t.reply.wait = [429, { error: { code: "concurrency_limit", message: "too many waits" } }];
  t.reply.held = [];
  const before = reads().length;
  const looking = t.run("look");
  await t.settle();
  assert.equal(t.reply.held.length, 1, "the plain read after the refusal is out");
  t.document.hidden = true;
  t.doc.visibilitychange();
  t.document.hidden = false;
  t.doc.visibilitychange();
  await t.settle();
  assert.deepEqual(reads().slice(before).map((body) => !!body.waitSeconds), [true, false]);
  t.reply.held.splice(0).forEach((go) => go());
  await looking;
  await t.settle();
  assert.equal(t.timers.filter(({ fn }) => fn.name === "look").length, 1);
});
