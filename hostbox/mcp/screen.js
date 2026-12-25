// The screen in a chat. It calls this server's own tools through the chat, with the
// agent's token, and holds no credential of its own.
const EVERY_MS = 500, HELD_MS = 2000, RETRY_MS = 5000;
const [img, dot, name, said, take, link, note, url] = ["screen", "dot", "name", "said", "take", "link", "note", "url"].map((id) => document.getElementById(id));
const waiting = new Map();
let asked = 0, machine = null, canOpen = false, held = false, ended = false, live = "live";
let timer = 0, flying = false, inView = true, tabShown = document.visibilityState !== "hidden";

function ask(method, params) {
  parent.postMessage({ jsonrpc: "2.0", id: ++asked, method, params }, "*");
  return new Promise((resolve, reject) => waiting.set(asked, { resolve, reject }));
}
const tell = (method, params) => parent.postMessage({ jsonrpc: "2.0", method, params }, "*");
const call = (name) => ask("tools/call", { name, arguments: { machine } });
const read = (result) => { try { return JSON.parse(result?.content?.[0]?.text); } catch { return {}; } };
function state(colour, words, wait) {
  dot.className = `dot ${colour}`;
  if (colour !== "g") live = "live";
  said.textContent = words;
  img.classList.toggle("dim", colour !== "g");
  return wait;
}

async function look() {
  let result;
  try {
    result = await call(held ? "desktop_status" : "desktop_screenshot");
  } catch (error) {
    return state("r", `Can't reach ${machine} through this chat (${error.message}). Retrying.`, RETRY_MS);
  }
  const [part] = result.content ?? [];
  if (held) {
    held = result.isError || read(result).controller !== "agent";
    return held ? HELD_MS : 0;
  }
  if (!result.isError && part?.type === "image") {
    img.src = `data:${part.mimeType};base64,${part.data}`;
    img.hidden = take.hidden = false;
    return state("g", live, EVERY_MS);
  }
  const refused = read(result);
  held = img.hidden = take.hidden = refused.code === "control_held";
  if (held) return state("a", "A person has control. The screen is hidden here until they hand it back.", HELD_MS);
  const words = refused.message ? `${refused.message.replace(/\.?$/, ".")} Retrying.` : "No screen from hostbox. Retrying.";
  return state("r", words, RETRY_MS);
}

async function poll() {
  timer = 0;
  if (ended || flying || !machine || !inView || !tabShown) return;
  flying = true;
  const wait = await look();
  flying = false;
  timer = setTimeout(poll, wait);
}
const seen = () => timer || poll();

take.addEventListener("click", async () => {
  take.disabled = true;
  try {
    const result = await call("desktop_view");
    if (ended) return; // Torn down meanwhile: open nothing, show nothing.
    const given = read(result);
    if (result.isError || !given.url) throw new Error(given.message ?? "no link came back");
    const control = new URL(given.url);
    control.searchParams.set("control", "");
    url.textContent = control.href;
    const minutes = Math.max(1, Math.round((Date.parse(given.expiresAt) - Date.now()) / 60000)) || 5;
    note.textContent = `Your chat can't open links. Paste this in your browser to take control (works once, expires in ${minutes} min):`;
    const opened = canOpen && (await ask("ui/open-link", { url: control.href }).then(() => true, () => false));
    if (ended) return;
    link.hidden = opened; // Refused by the chat or the person, the link is still unspent.
    if (opened) state("g", (live = "Opened in your browser")); // Until a state other than live.
  } catch (error) {
    if (!ended) state("r", `No link to take control: ${error.message}`);
  }
  take.disabled = false;
});

addEventListener("message", ({ source, data }) => {
  if (source !== parent || data?.jsonrpc !== "2.0") return;
  const { id, method, params } = data;
  if (method === undefined) {
    const answer = waiting.get(id);
    waiting.delete(id);
    if (data.error) answer?.reject(new Error(data.error.message));
    else answer?.resolve(data.result);
  } else if (method === "ui/notifications/tool-input") {
    machine = params?.arguments?.machine ?? null;
    name.textContent = name.title = machine ?? "";
    img.alt = `${machine} screen, view only`;
    take.disabled = !machine;
  } else if (method === "ui/notifications/tool-result") {
    if (params?.isError) state("r", read(params).message ?? "The call failed.");
    else seen();
  } else if (method === "ui/resource-teardown") {
    ended = true;
    clearTimeout(timer);
    waiting.forEach((answer) => answer.reject(new Error("the view was closed")));
    waiting.clear();
    parent.postMessage({ jsonrpc: "2.0", id, result: {} }, "*");
  }
});

document.addEventListener("visibilitychange", () => { tabShown = document.visibilityState !== "hidden"; seen(); });
if (typeof IntersectionObserver === "function") {
  new IntersectionObserver(([entry]) => { inView = entry.isIntersecting; seen(); }).observe(document.body);
}
if (typeof ResizeObserver === "function") {
  new ResizeObserver(() => {
    const { width, height } = document.body.getBoundingClientRect();
    tell("ui/notifications/size-changed", { width: Math.ceil(width), height: Math.ceil(height) });
  }).observe(document.body);
}
ask("ui/initialize", { protocolVersion: "2026-01-26", appInfo: { name: "hostbox screen", version: "1" }, appCapabilities: {} })
  .then((answer) => {
    canOpen = Boolean(answer?.hostCapabilities?.openLinks);
    tell("ui/notifications/initialized", {});
  });
