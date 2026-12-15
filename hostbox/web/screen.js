// The viewer: a view-only connection to a machine's screen, made again with a
// fresh ticket whenever it ends, and a control connection in its place while
// this page holds control. Keys and clicks go out as RFB only then.
import { Rfb, key, keysym, pointer, update } from "/web/rfb.js";

let wanted = new URLSearchParams(location.search).has("control"); // hostbox desktop open --control
if (location.hash || location.search) history.replaceState(null, "", location.pathname);
const { machine, name } = document.body.dataset;
const canvas = document.getElementById("screen"), paint = canvas.getContext("2d");
const [size, said, why, button, back, holds, asked, mode] = ["size", "said", "why", "take", "back", "holds", "asked", "mode"].map((id) => document.getElementById(id));
const view = canvas.parentElement, desk = `/v1/machines/${machine}/desktop`;
const GAP = 100; // At most ten updates a second.
const FIRST = 10000; // How long a connection may take to draw its first frame.
const LOOK = 2000; // How often the page reads who holds control where hostboxd cannot wait.
const WAIT = 50; // How long one read waits for it to move.
const AGAIN = "This page connects when it starts.";
// Each state: its dot, what the page says in place of a live screen, and the command that helps.
export const told = (state, name, reason = "") => ({
  connecting: ["a pulse", "", ""],
  connected: ["g", "", ""],
  reconnecting: ["a pulse", reason || "Lost the connection to hostboxd. Trying again.", ""],
  "not started": ["", `${name}'s screen is not running. ${AGAIN}`, `hostbox desktop start ${name}`],
  stopped: ["", `${name} is stopped. ${AGAIN}`, `hostbox start ${name}`],
  "no screen": ["", `${name} has no screen. Its template has no desktop; make a machine from one that does:`, "hostbox create --name NAME --template desktop"],
  "not found": ["", `There is no machine named ${name}.`, ""],
  "can't show this screen": ["r", `The screen sent what this viewer cannot read: ${reason}. Reload to try again.`, ""],
})[state];
// Who holds control, as this page knows it: the words that lead, then the rest.
// typing, away, and cut are this page holding control with the screen focused, not focused, and not live.
export const holding = (line, since) => ({
  agent: [since ? `The agent has had control since ${since}.` : "The agent has control.", "You are watching; nothing you type is sent."],
  none: ["No one has control: the screen is not running.", ""],
  taking: ["Taking control.", "Nothing you type is sent yet."],
  unsure: ["Not in control. Nothing you type is sent.", "hostbox could not confirm the agent stopped. Press Take control to try again."],
  typing: ["You have control.", "What you type goes to this screen."],
  away: ["You have control, but the screen is not selected.", "Click the screen to type."],
  cut: ["You have control, but the screen is disconnected.", "Nothing you type is sent until it is back."],
  giving: ["Handing back.", "Nothing you type is sent."],
  kept: ["Not handed back. Nothing you type is sent.", "hostbox could not confirm the hand-back. Press Hand back to try again."],
  other: [`Another window took control at ${since}.`, "Nothing you type is sent from here. Take control takes it back."],
  lapsed: [`This page lost the screen at ${since}, so the agent has control again.`, "Nothing you type is sent."],
})[line];
const STATE = { machine_not_running: "stopped", desktop_not_running: "not started", unsupported_on_runtime: "no screen", not_found: "not found" };
const FINAL = ["not found", "no screen"];
const el = (tag, text = "", className = "") => Object.assign(document.createElement(tag), { textContent: text, className });
const clock = (at) => (at ? new Date(at).toTimeString().slice(0, 5) : "");
let [wait, framed, current] = [1000, false, null];
// passing: the takeover answered, so the guest has no agent input left and the relay passes this session's.
// turn: a takeover or hand-back that answered, after which an older status read says nothing.
const control = { state: "agent", since: "", reason: "", passing: false, fresh: true, turn: 0, line: "", asked: "" };
const OFF = ["not started", "stopped", "no screen", "not found"];
let [showing, focused] = ["connecting", false];
// seen: the desktop object last read, which a wait compares with; reading: the read in flight.
let [seen, waits, reading, next] = [null, true, null, null];
const waiting = () => waits && seen?.running && !document.hidden;
const down = new Map();
let [mask, at] = [0, [0, 0]];

// Once a frame was shown it stays, dimmed whenever it is not live.
function show(state, reason) {
  const [dot, body, command] = told(state, name, reason);
  said.replaceChildren(el("span", "", `dot ${dot}`), state);
  const doing = el("div", "", "do"), copy = el("button", "Copy", "btn");
  copy.dataset.copy = command;
  doing.append(el("code", command), copy);
  why.replaceChildren(body, ...(command ? [doing] : []));
  [why.hidden, canvas.hidden, size.hidden] = [!body, !framed, state !== "connected"];
  view.classList.toggle("stale", framed && state !== "connected");
  showing = state;
  hold();
}

const may = () => control.state === "yours" && current?.input;

function hold(state = control.state, reason = control.reason) {
  [control.state, control.reason] = [state, reason];
  const [held, off] = [Boolean(may()), OFF.includes(showing)];
  const line = state === "yours" ? (held ? (focused ? "typing" : "away") : "cut")
    : off && ["agent", "other", "lapsed", "unsure"].includes(state) ? "none" : state;
  const [lead, rest] = holding(line, clock(control.since)), whole = [lead, rest].join(" ").trim();
  if (holds.title !== whole + (reason && `\n${reason}`)) {
    const lost = ["typing", "away"].includes(control.line) && ["other", "lapsed", "cut"].includes(line);
    holds.setAttribute("role", lost ? "alert" : "status");
    holds.replaceChildren(el("b", lead), rest && ` ${rest}`);
    holds.title = whole + (reason && `\n${reason}`);
  }
  control.line = line;
  const handing = ["yours", "kept", "giving"].includes(state);
  button.textContent = handing ? "Hand back" : "Take control";
  button.title = handing ? "The agent gets control back. Closing this page gives it back in 30 seconds too." : "";
  button.disabled = ["taking", "giving"].includes(state) || (!handing && !current);
  back.hidden = state !== "unsure";
  view.classList.toggle("held", held);
  view.classList.toggle("typing", line === "typing");
  holds.parentElement.classList.toggle("on", line === "typing");
  [mode.textContent, document.title] = held ? ["you control", `you control · ${name} screen · hostbox`] : ["view only", `${name} screen · hostbox`];
  mode.classList.toggle("on", held);
  canvas.setAttribute("aria-label", `${name} screen, ${mode.textContent}`);
  if (asked.dataset.reason !== control.asked) asked.replaceChildren(el("span", "Asks for a person:"), ` ${control.asked}`);
  [asked.hidden, asked.dataset.reason] = [!control.asked || off, control.asked];
}

document.addEventListener("click", (event) => {
  const copy = event.target.closest("[data-copy]");
  const copied = (said) => () => { copy.textContent = said; };
  copy && navigator.clipboard.writeText(copy.dataset.copy).then(copied("Copied"), copied("Select it"));
});

async function post(path, body, ms = 10000, cut = null) {
  const headers = { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() };
  const signal = cut ? AbortSignal.any([cut, AbortSignal.timeout(ms)]) : AbortSignal.timeout(ms);
  const sent = { method: "POST", headers, body: JSON.stringify(body), signal };
  const answer = await fetch(path, sent).catch(() => null);
  const read = await answer?.json().catch(() => null);
  return answer?.ok ? [read, null] : [null, read?.error ?? { code: "unanswered", message: "hostboxd did not answer." }];
}

const send = (bytes) => current?.ws.readyState === 1 && current.ws.send(bytes);

// Every key and button this page pressed is let go before control leaves it.
function release() {
  down.forEach((sym) => send(key(false, sym)));
  down.clear();
  if (mask) send(pointer((mask = 0), ...at));
}

async function take() {
  wanted = false;
  hold("taking", "");
  const [d, refused] = await post(desk, { action: "takeover" }, 45000);
  control.turn++;
  if (!d) return hold("unsure", refused.message.replace(/(: take over again, or hand back)?\.?$/, ""));
  control.since = d.controllerSince;
  // Two takeovers at once: the answer says whose it is, and only that page may send.
  if (!d.yours) return hold(d.controller === "human" ? "other" : "agent", "");
  control.passing = true;
  current?.input ? (hold("yours"), canvas.focus?.()) : watch();
}

async function give() {
  release();
  [control.passing, control.fresh] = [false, false];
  hold("giving", "");
  const [d, refused] = await post(desk, { action: "handback" });
  control.turn++;
  if (d) control.since = d.controllerSince;
  d ? hold("agent") : hold("kept", refused.message.replace(/\.$/, ""));
  if (current?.input) watch();
}

button.addEventListener("click", () => (["yours", "kept"].includes(control.state) ? give() : take()));
back.addEventListener("click", give);

// The desktop object: who holds control, and whether the agent asks for a person. While the
// screen runs and the page shows, each read waits until it differs from the last; else every LOOK.
async function look() {
  const [turn, wait] = [control.turn, waiting()];
  reading = new AbortController();
  const asking = wait ? { action: "status", waitSeconds: WAIT, seen } : { action: "status" };
  let [d, refused] = await post(desk, asking, (wait ? WAIT + 10 : 10) * 1000, reading.signal);
  const [cut, fell] = [reading.signal.aborted, wait && !d];
  // A hostboxd that does not know the wait is not asked it again; any other refusal is read plainly.
  if (fell && !cut) [waits, [d, refused]] = [refused.code !== "unknown_field", await post(desk, { action: "status" })];
  reading = null; // only now: a page shown again during that plain read starts no second loop
  next = setTimeout(look, cut || (d && !fell && (d.running && waits && !document.hidden)) ? 0 : LOOK);
  if (cut) return;
  if (d && turn === control.turn) seen = d;
  control.asked = d?.humanRequested?.reason ?? "";
  hold();
  if (turn !== control.turn || control.state === "giving" || refused?.code === "unanswered") return;
  const mine = d?.controller === "human" && d.yours, was = control.state;
  // A takeover that answered still waits for its control connection: a read that it is not ours ends it.
  if (was === "taking" && (mine || !control.passing)) return;
  if (mine && (control.fresh || wanted) && !control.passing) return take();
  control.fresh = false;
  if (mine && (control.passing || ["unsure", "kept"].includes(was))) return;
  if (d) control.since = d.controllerSince;
  release();
  control.passing = false;
  const kept = ["yours", "unsure", "lapsed"].includes(was);
  hold(mine ? "unsure" : d?.controller === "human" ? "other" : kept && d ? "lapsed" : "agent",
    mine ? "This page's session holds control, but has not confirmed the agent's input ended." : "");
  if (d && current?.input) watch();
}

function again() {
  setTimeout(watch, wait);
  wait = Math.min(wait * 2, 10000);
}

// Why there is no screen, asked again after a connection that showed none.
async function failed(error) {
  if (["missing_key", "invalid_key"].includes(error?.code)) return location.reload();
  if (!error) {
    const [desktop, refused] = await post(desk, { action: "status" });
    error = desktop?.running === false ? { code: "desktop_not_running" } : refused;
  }
  if (error?.code === "machine_not_running") {
    // A deleted machine is kept as a record that is not running.
    const now = await fetch(`/v1/machines/${machine}`).then((answer) => answer.json()).catch(() => null);
    if (now?.state === "deleted") error = { code: "not_found" };
  }
  const state = STATE[error?.code] ?? "reconnecting";
  show(state, error?.message);
  if (!FINAL.includes(state)) again();
}

// A connection becomes current once it has drawn a frame, and closes the one before.
async function watch() {
  const input = control.passing;
  const [given, refused] = await post(`/v1/machines/${machine}/access`, { purpose: "vnc", viewOnly: !input });
  if (!given) return current ? again() : failed(refused);
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${scheme}://${location.host}${given.url}`, ["hostbox-vnc.v1", `hostbox-ticket.${given.ticket}`]);
  ws.binaryType = "arraybuffer";
  const rfb = new Rfb(), stop = () => (rfb.stop(), ws.close()), me = { ws, input, stop };
  let [seen, whole, asked, live, screen] = [false, false, 0, false, null];
  const ask = (incremental) => {
    asked = Date.now();
    if (ws.readyState === 1) ws.send(update(incremental, screen.width, screen.height));
  };
  const resized = (d) => {
    screen = d;
    [canvas.width, canvas.height] = [d.width, d.height];
    size.lastChild.textContent = `${d.width} × ${d.height}`;
  };
  // The last frame stays, dimmed, until this connection has drawn one of its own.
  const fits = () => {
    if (!live && (canvas.width !== screen.width || canvas.height !== screen.height)) resized(screen);
  };
  const drawn = {
    init: (d) => { [seen, screen] = [true, d]; ask(false); setTimeout(() => live || stop(), FIRST); },
    size: (d) => { resized(d); whole = true; },
    raw: (d) => { fits(); if (d.w && d.h) paint.putImageData(new ImageData(d.pixels, d.w, d.h), d.x, d.y); },
    copy: (d) => { fits(); paint.drawImage(canvas, d.sx, d.sy, d.w, d.h, d.x, d.y, d.w, d.h); },
    // Only the parts that change, once the last update is drawn, and no sooner than GAP.
    done: () => {
      if (!live) {
        fits();
        size.lastChild.textContent = `${screen.width} × ${screen.height}`;
        [live, wait, framed] = [true, 1000, true];
        if (current && current !== me) [current.ws.onclose = null, current.stop()];
        current = me;
        if (input && control.passing && control.state === "taking") [control.state] = ["yours", canvas.focus?.()];
        show("connected");
        if (wanted) take();
        else if (input !== control.passing) watch();
      }
      setTimeout(ask, Math.max(0, asked + GAP - Date.now()), !whole);
      whole = false;
    },
  };
  // What a closed or replaced connection decodes after it ended is not drawn.
  ws.onmessage = ({ data }) => rfb.feed(new Uint8Array(data)).then(({ send, draw }) => {
    if (rfb.stopped || ws.readyState > 1) return;
    send.forEach((bytes) => ws.send(bytes));
    draw.forEach((d) => drawn[d.kind](d));
  }).catch((error) => {
    if (rfb.stopped || ws.readyState > 1) return;
    ws.onclose = null;
    stop();
    if (current === me) current = null;
    show("can't show this screen", error.message);
  });
  ws.onclose = () => {
    rfb.stop();
    if (current !== me && current) return again();
    current = null;
    seen ? (show("reconnecting"), again()) : failed(null);
  };
}

function place(event) {
  const box = canvas.getBoundingClientRect(), fit = (n, of, side) => Math.max(0, Math.min(of - 1, Math.floor(n * of / side)));
  at = [fit(event.clientX - box.left, canvas.width, box.width), fit(event.clientY - box.top, canvas.height, box.height)];
}
const BIT = [1, 2, 4];
// The browser's buttons are left 1, right 2, middle 4; RFB's are left 1, middle 2, right 4.
const held = (buttons) => (buttons & 1) | (buttons & 4 ? 2 : 0) | (buttons & 2 ? 4 : 0);
const pressed = (on) => (event) => {
  const bit = BIT[event.button];
  if (!may() || !bit || (!on && !(mask & bit))) return;
  event.preventDefault();
  if (on) canvas.focus?.();
  place(event);
  mask = on ? mask | bit : mask & ~bit;
  send(pointer(mask, ...at));
};
canvas.addEventListener("mousedown", pressed(true));
// A button let go outside the screen is let go in the guest too.
document.addEventListener("mouseup", pressed(false));
canvas.addEventListener("mousemove", (event) => {
  if (!may()) return;
  if (event.buttons !== undefined) mask &= held(event.buttons);
  place(event);
  send(pointer(mask, ...at));
});
canvas.addEventListener("contextmenu", (event) => may() && event.preventDefault());
canvas.addEventListener("wheel", (event) => {
  if (!may()) return;
  event.preventDefault();
  const turn = event.deltaY < 0 ? 8 : event.deltaY > 0 ? 16 : event.deltaX < 0 ? 32 : 64;
  place(event);
  [mask | turn, mask].forEach((m) => send(pointer(m, ...at)));
});
// The browser keeps its shortcuts with Cmd, and those it never gives a page.
canvas.addEventListener("keydown", (event) => {
  // A key held repeats as what it first pressed, so its release names the same key.
  const sym = !event.metaKey && may() && (down.get(event.code) ?? keysym(event));
  if (!sym) return;
  event.preventDefault();
  down.set(event.code, sym);
  send(key(true, sym));
});
canvas.addEventListener("keyup", (event) => {
  const sym = down.get(event.code);
  if (!may() || !sym) return;
  event.preventDefault();
  down.delete(event.code);
  send(key(false, sym));
});
// A hidden page holds no wait, and reads every LOOK until it shows again.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return reading?.abort();
  if (!reading) [clearTimeout(next), look()];
});
canvas.addEventListener("focus", () => { focused = true; hold(); });
canvas.addEventListener("blur", () => { focused = false; release(); hold(); });

watch();
look();
