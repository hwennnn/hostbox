"use strict";
const given = decodeURIComponent(location.hash.slice(1));
if (given) history.replaceState(null, "", location.pathname + location.search);
const form = document.getElementById("signin");
async function signIn(code) {
  const headers = { "Content-Type": "application/json" };
  const body = JSON.stringify({ code });
  const answer = await fetch("/v1/session", { method: "POST", headers, body }).catch(() => null);
  if (answer?.ok) return location.replace(location.href); // A reload of a page a chat linked to is cross-site.
  document.getElementById("said").textContent = answer
    ? "That code did not work. Run the command above for a new one."
    : "hostboxd did not answer. Once it is up, run the command above for a new code.";
}
form?.addEventListener("submit", (event) => { event.preventDefault(); signIn(form.elements.code.value); });
if (form && given) signIn(given);
const tabs = document.querySelectorAll("[data-tab]");
for (const tab of tabs) tab.addEventListener("click", () => {
  if (!ask.hidden && !tab.classList.contains("on")) closed(); // What it asks about is on the other tab.
  for (const other of tabs) {
    other.classList.toggle("on", other === tab);
    document.getElementById(other.dataset.tab).hidden = other !== tab;
  }
});
const ask = document.getElementById("ask");
const [yes, also] = [document.getElementById("yes"), document.getElementById("also")];
let target = null, again = null;
let promptVersion = 0, opener = null;
const sending = new Set();
// Live updates replace the controls. Match the action and its payload, not its position.
function current(button) {
  if (!button || button.isConnected) return button;
  return [...document.querySelectorAll("[data-do]")].find((b) =>
    b.dataset.do === button.dataset.do && b.dataset.body === button.dataset.body);
}
function focusTarget(button) {
  const control = current(button);
  if (control?.getClientRects().length && !control.disabled) return control;
  return filter.getClientRects().length ? filter : document.querySelector("[data-tab].on");
}
function show(said, button = null, retry = null, source = button) {
  promptVersion++;
  opener = source;
  document.querySelector("tr.sel")?.classList.remove("sel");
  [target, again] = [button, retry];
  current(button)?.closest("tr")?.classList.add("sel");
  document.getElementById("asked").textContent = said;
  yes.textContent = retry ? "Try again" : button?.dataset.yes ?? "";
  also.textContent = button?.dataset.stops ?? "";
  [yes.hidden, also.hidden, yes.disabled, also.disabled] = [!button, !button?.dataset.stops || !!retry, false, false];
  ask.hidden = false;
  document.getElementById("no").focus();
}
// A [data-again] request is safe to repeat; the others are not offered twice.
async function send(button, body, key = crypto.randomUUID()) {
  const action = button.dataset.do;
  if (sending.has(action)) return;
  sending.add(action);
  const version = ++promptVersion;
  if (!ask.hidden) document.getElementById("no").focus();
  yes.disabled = also.disabled = true;
  const [method, path] = button.dataset.do.split(" ");
  const headers = { "Idempotency-Key": key };
  if (body) headers["Content-Type"] = "application/json";
  const sent = { method, headers, body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(30000) };
  const answer = await fetch(path, sent).catch(() => null);
  if (answer?.ok) {
    sending.delete(action);
    return version === promptVersion ? location.reload() : refresh();
  }
  const told = await answer?.json().then((it) => it.error.message).catch(() => null);
  sending.delete(action);
  if (version !== promptVersion) return; // Another action or a dismissal owns the bar now.
  if (told) return show(told, null, null, button);
  const look = button.closest("tr") ? "reload and look at its row" : "reload and look";
  const said = `hostboxd did not answer, so it may or may not have done "${button.dataset.yes}": ${look}.`;
  if (!button.dataset.again) return show(said, null, null, button);
  show(said, button, () => send(button, body, key));
}
const declared = (button) => JSON.parse(button.dataset.body ?? "null");
document.addEventListener("click", (event) => {
  const copy = event.target.closest("[data-copy]");
  const copied = (said) => () => { copy.textContent = said; };
  if (copy) {
    Promise.resolve().then(() => navigator.clipboard.writeText(copy.dataset.copy))
      .then(copied("Copied"), copied("Select it"));
  }
  const button = event.target.closest("[data-do]");
  if (!button || sending.has(button.dataset.do)) return;
  if (button.dataset.ask) return show(button.dataset.ask, button);
  closed();
  send(button, declared(button));
});
yes?.addEventListener("click", () => (again ? again() : send(target, declared(target))));
also?.addEventListener("click", () => send(target, { stopMachines: true }));
function closed(restore = false) {
  promptVersion++;
  document.querySelector("tr.sel")?.classList.remove("sel");
  ask.hidden = true;
  if (restore) focusTarget(opener).focus();
  target = again = opener = null;
}
document.getElementById("no")?.addEventListener("click", () => closed(true));
const filter = document.getElementById("filter");
filter?.addEventListener("input", () => {
  const words = filter.value.toLowerCase().split(/\s+/).filter(Boolean);
  for (const row of document.querySelectorAll("tr[data-find]"))
    row.hidden = !words.every((word) => row.dataset.find.toLowerCase().includes(word));
});
const el = (tag, text = "", className = "") => Object.assign(document.createElement(tag), { textContent: text, className });
const short = (s) => (s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m` : `${Math.floor(s / 3600)}h${Math.floor(s % 3600 / 60)}m`);
const [samples, names, seen] = [[], {}, []];
let [readAt, streaming, last, wait, pending] = [Date.now(), false, null, 1000, null];
function told() {
  const age = short(Math.round((Date.now() - readAt) / 1000));
  const hide = (text) => el("span", text, "hide-s");
  const said = streaming ? [hide("live · "), age] : [hide("stream "), "down · ", hide("data "), `${age} old`];
  const line = el("span");
  line.append(...said);
  document.getElementById("fresh").replaceChildren(el("span", "", streaming ? "dot g" : "dot r"), line);
}
// The two-minute lines: the figures this page has read, kept only while it is open.
function sampled() {
  const now = Date.now(), figure = (id) => parseFloat(document.getElementById(id).textContent);
  samples.push([now, figure("f-mem"), figure("f-cpu")]);
  while (samples[0][0] < now - 120000) samples.shift();
  for (const [at, id] of [[1, "s-mem"], [2, "s-cpu"]]) {
    const box = document.getElementById(id), most = parseFloat(box.dataset.most) || 1;
    const y = (v) => (39 - 38 * Math.min(v / most, 1)).toFixed(1);
    const points = samples.map((s) => `${(120 - (now - s[0]) / 1000).toFixed(1)},${y(s[at])}`);
    box.innerHTML = `<svg viewBox="0 0 120 40" preserveAspectRatio="none"><polyline points="${points.join(" ")}"/></svg>`;
  }
  drawn();
}
// The activity is drawn as each event arrives, whether or not the page can be read again.
function drawn() {
  for (const row of document.querySelectorAll("tr[data-machine]"))
    names[row.dataset.machine] = row.querySelector("td.name").firstChild.textContent;
  if (seen.length) document.getElementById("feed").replaceChildren(...seen.map((e) => {
    const line = el("div", "", "ev"), time = el("time", new Date(e.at).toLocaleTimeString("en-GB"));
    time.title = new Date(e.at).toLocaleString("sv");
    line.append(time, el("span"));
    const who = e.machineId ? names[e.machineId] ?? e.machineId : "";
    line.lastChild.append(el("b", who), ` ${e.data?.state ?? e.kind.replaceAll("_", " ")}`);
    return line;
  }));
}
// While the pointer or the focus is on the machines, each keeps its place, and a new one goes last:
// a list sorted by state put another machine's Stop under a click on its way down.
function steady(here, there) {
  const body = there.querySelector("tbody");
  if (!body || !here.matches(":hover, :focus-within")) return;
  const was = [...here.querySelectorAll("tr[data-machine]")].map((row) => row.dataset.machine);
  const blocks = []; // a machine's row, and the lines under it
  for (const row of body.rows) row.dataset.machine ? blocks.push([row]) : blocks.at(-1)?.push(row);
  const place = ([row]) => (was.indexOf(row.dataset.machine) + 1 || was.length + 1);
  body.append(...blocks.sort((a, b) => place(a) - place(b)).flat());
}
// Every [data-live] part is replaced from the page itself, so the filter and the ask bar stay.
// A response older than the one shown is dropped, and the age shown is that of its request.
let [asked, shown] = [0, 0];
async function refresh() {
  const [mine, at] = [++asked, Date.now()];
  const answer = await fetch("/", { signal: AbortSignal.timeout(10000) }).catch(() => null);
  const text = answer?.ok ? await answer.text().catch(() => null) : null;
  if (text === null || mine < shown) return;
  shown = mine;
  const read = new DOMParser().parseFromString(text, "text/html");
  const [here, there] = [document.querySelectorAll("[data-live]"), read.querySelectorAll("[data-live]")];
  if (!read.getElementById("pool") || here.length !== there.length) return location.reload();
  const chosen = document.querySelector("tr.sel");
  const focused = document.activeElement;
  const machine = focused.closest("#machines tr[data-machine]")?.dataset.machine;
  steady(document.getElementById("machines"), read.getElementById("machines"));
  here.forEach((part, i) => { part.innerHTML = there[i].innerHTML; });
  const again = chosen && Object.entries(chosen.dataset).find(([key]) => key !== "find");
  if (again) document.querySelector(`tr[data-${again[0]}="${again[1]}"]`)?.classList.add("sel");
  filter.dispatchEvent(new Event("input"));
  if (focused.dataset.do) {
    const control = focusTarget(focused);
    control.focus({ preventScroll: !!control.dataset.do });
  } else if (machine) {
    const row = document.querySelector(`#machines tr[data-machine="${CSS.escape(machine)}"]`);
    const controls = row?.querySelectorAll("a[href], [data-do]") ?? [];
    const same = [...controls].find((el) => el.tagName === focused.tagName &&
      el.dataset.do === focused.dataset.do && el.getAttribute("href") === focused.getAttribute("href"));
    same?.focus({ preventScroll: true });
  }
  readAt = at;
  sampled();
  told();
}
function heard(block) {
  for (const line of block.split("\n")) {
    if (line.startsWith("id: ")) last = line.slice(4);
    if (!line.startsWith("data: ")) continue;
    seen.unshift(JSON.parse(line.slice(6)));
    seen.splice(8);
    drawn();
    clearTimeout(pending);
    pending = setTimeout(refresh, 300);
  }
}
// One stream at a time: the next is opened only once this one has ended.
async function listen() {
  const cut = new AbortController();
  let quiet = null;
  const hush = () => { clearTimeout(quiet); quiet = setTimeout(() => cut.abort(), 5000); };
  hush();
  const headers = last ? { "Last-Event-ID": last } : {};
  const answer = await fetch("/v1/events/stream", { headers, signal: cut.signal }).catch(() => null);
  if (answer?.ok) {
    [streaming, wait] = [true, 1000];
    told();
    const reader = answer.body.pipeThrough(new TextDecoderStream()).getReader();
    let held = "";
    for (let read; !(read = await reader.read().catch(() => ({ done: true }))).done; ) {
      hush();
      const blocks = (held + read.value).split("\n\n");
      held = blocks.pop();
      blocks.forEach(heard);
    }
  }
  clearTimeout(quiet);
  streaming = false;
  told();
  setTimeout(listen, wait);
  wait = Math.min(wait * 2, 30000);
}
if (document.getElementById("pool")) {
  sampled();
  told();
  listen();
  setInterval(refresh, 5000);
  setInterval(told, 1000);
}
