// The viewer: one view-only connection to a machine's screen, made again with a
// fresh ticket whenever it ends. It sends the guest RFB's setup and update
// requests and nothing else: no key, no pointer, no clipboard.
import { Rfb, update } from "/web/rfb.js";

if (location.hash) history.replaceState(null, "", location.pathname);
const { machine, name } = document.body.dataset;
const canvas = document.getElementById("screen"), paint = canvas.getContext("2d");
const [size, said, why] = ["size", "said", "why"].map((id) => document.getElementById(id));
const view = canvas.parentElement;
const GAP = 100; // At most ten updates a second.
const FIRST = 10000; // How long a connection may take to draw its first frame.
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
const STATE = { machine_not_running: "stopped", desktop_not_running: "not started", unsupported_on_runtime: "no screen", not_found: "not found" };
const FINAL = ["not found", "no screen"];
const el = (tag, text = "", className = "") => Object.assign(document.createElement(tag), { textContent: text, className });
let [wait, framed] = [1000, false];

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
}

document.addEventListener("click", (event) => {
  const copy = event.target.closest("[data-copy]");
  const copied = (said) => () => { copy.textContent = said; };
  copy && navigator.clipboard.writeText(copy.dataset.copy).then(copied("Copied"), copied("Select it"));
});

async function post(path, body) {
  const headers = { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() };
  const sent = { method: "POST", headers, body: JSON.stringify(body), signal: AbortSignal.timeout(10000) };
  const answer = await fetch(path, sent).catch(() => null);
  const read = await answer?.json().catch(() => null);
  return answer?.ok ? [read, null] : [null, read?.error ?? { code: "unanswered", message: "hostboxd did not answer." }];
}

function again() {
  setTimeout(watch, wait);
  wait = Math.min(wait * 2, 10000);
}

// Why there is no screen, asked again after a connection that showed none.
async function failed(error) {
  if (["missing_key", "invalid_key"].includes(error?.code)) return location.reload();
  if (!error) {
    const [desktop, refused] = await post(`/v1/machines/${machine}/desktop`, { action: "status" });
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

async function watch() {
  const [given, refused] = await post(`/v1/machines/${machine}/access`, { purpose: "vnc", viewOnly: true });
  if (!given) return failed(refused);
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${scheme}://${location.host}${given.url}`, ["hostbox-vnc.v1", `hostbox-ticket.${given.ticket}`]);
  ws.binaryType = "arraybuffer";
  const rfb = new Rfb();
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
    init: (d) => { [seen, screen] = [true, d]; ask(false); setTimeout(() => live || ws.close(), FIRST); },
    size: (d) => { resized(d); whole = true; },
    raw: (d) => { fits(); if (d.w && d.h) paint.putImageData(new ImageData(d.pixels, d.w, d.h), d.x, d.y); },
    copy: (d) => { fits(); paint.drawImage(canvas, d.sx, d.sy, d.w, d.h, d.x, d.y, d.w, d.h); },
    // Only the parts that change, once the last update is drawn, and no sooner than GAP.
    done: () => {
      if (!live) {
        fits();
        size.lastChild.textContent = `${screen.width} × ${screen.height}`;
        [live, wait, framed] = [true, 1000, true];
        show("connected");
      }
      setTimeout(ask, Math.max(0, asked + GAP - Date.now()), !whole);
      whole = false;
    },
  };
  ws.onmessage = ({ data }) => {
    try {
      const { send, draw } = rfb.feed(new Uint8Array(data));
      send.forEach((bytes) => ws.send(bytes));
      draw.forEach((d) => drawn[d.kind](d));
    } catch (error) {
      ws.onclose = null;
      ws.close();
      show("can't show this screen", error.message);
    }
  };
  ws.onclose = () => (seen ? (show("reconnecting"), again()) : failed(null));
}

watch();
