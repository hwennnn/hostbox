// The viewer's script on a stand-in page: what it says before and after a frame.
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const web = new URL("../../hostbox/web/", import.meta.url);
const { Rfb, update } = await import(new URL("rfb.js", web));
const GREETING = Buffer.concat([
  Buffer.from("RFB 003.008\n"),
  Buffer.from([1, 1, 0, 0, 0, 0]),
  Buffer.from([0, 4, 0, 2, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0, 0, 0, 0, 0]),
]);
const FRAME = Buffer.concat([Buffer.from([0, 0, 0, 1, 0, 0, 0, 0, 0, 4, 0, 2, 0, 0, 0, 0]), Buffer.alloc(32, 7)]);

test("the viewer is connected only once a frame is drawn, and backs off until then", async () => {
  let painted = 0;
  const element = () => ({ lastChild: {}, dataset: {}, classList: { toggle() {} }, append() {}, replaceChildren(...all) { this.children = all; } });
  const page = Object.fromEntries(["screen", "size", "said", "why"].map((id) => [id, element()]));
  page.screen.parentElement = element();
  page.screen.getContext = () => ({ putImageData: () => painted++, drawImage: () => painted++ });
  const [timers, sockets] = [[], []];
  class Socket {
    readyState = 1;
    constructor() { sockets.push(this); }
    send() {}
    close() {}
  }
  const source = fs.readFileSync(new URL("screen.js", web), "utf8")
    .replace('import { Rfb, update } from "/web/rfb.js";', "").replace("export const told", "const told");
  vm.runInContext(source, vm.createContext({
    Rfb, update, Uint8Array, Date, AbortSignal, ImageData: class {}, WebSocket: Socket,
    location: { hash: "", protocol: "http:", host: "localhost" },
    document: { body: { dataset: { machine: "m_1", name: "desk" } }, getElementById: (id) => page[id], createElement: element, addEventListener() {} },
    crypto: { randomUUID: () => "key" },
    fetch: async () => ({ ok: true, json: async () => ({ ticket: "t", url: "/vnc" }) }),
    setTimeout: (fn, delay, ...args) => timers.push({ fn, delay, args }),
  }));
  const settle = () => new Promise(setImmediate);
  const said = () => page.said.children?.[1];
  const retry = async () => {
    sockets.at(-1).onclose();
    const timer = timers.splice(timers.findIndex(({ fn }) => fn.name === "watch"), 1)[0];
    timer.fn(...timer.args);
    await settle();
    return timer.delay;
  };
  await settle();
  sockets[0].onmessage({ data: GREETING });
  assert.notEqual(said(), "connected");
  assert.equal(painted, 0);
  const delays = [];
  for (let i = 0; i < 3; i++) {
    delays.push(await retry());
    sockets.at(-1).onmessage({ data: GREETING });
  }
  assert.deepEqual(delays, [1000, 2000, 4000]);
  sockets.at(-1).onmessage({ data: FRAME });
  assert.deepEqual([said(), painted, page.screen.hidden], ["connected", 1, false]);
  assert.equal(await retry(), 1000);
});
