// hostbox/web/rfb.js against a guest server's bytes, under Node's test runner.
import assert from "node:assert/strict";
import { test } from "node:test";
import { Rfb, key, keysym, pointer, update } from "../../hostbox/web/rfb.js";

const u16 = (n) => [n >> 8, n & 255];
const s32 = (n) => [(n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255];
const text = (s) => [...Buffer.from(s)];
const rect = (x, y, w, h, encoding) => [...u16(x), ...u16(y), ...u16(w), ...u16(h), ...s32(encoding)];
// What TigerVNC's Xvnc says to a viewer: its version, None as the one security
// type, success, then ServerInit with its own 32-bit pixel format and name.
const GREETING = [
  ...text("RFB 003.008\n"), 1, 1, 0, 0, 0, 0,
  ...u16(4), ...u16(2), 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0,
  ...s32(7), ...text("hostbox"),
];
const UPDATE = [
  2, 3, 0, 0, 0, ...s32(2), ...text("hi"),
  0, 0, ...u16(3),
  ...rect(0, 0, 2, 1, 0), 255, 0, 0, 0, 0, 255, 0, 0,
  ...rect(2, 1, 2, 1, 1), ...u16(0), ...u16(0),
  ...rect(0, 0, 8, 4, -223),
];
const heard = (rfb, bytes, step) => {
  const all = { send: [], draw: [] };
  for (let at = 0; at < bytes.length; at += step) {
    const read = rfb.feed(Uint8Array.from(bytes.slice(at, at + step)));
    all.send.push(...read.send);
    all.draw.push(...read.draw);
  }
  return all;
};

for (const step of [1, 7, 4096]) {
  test(`the handshake, a raw rectangle, a CopyRect, and a DesktopSize, ${step} bytes at a time`, () => {
    const rfb = new Rfb();
    const opened = heard(rfb, GREETING, step);
    const sent = opened.send.map((b) => [...b]);
    assert.deepEqual(sent.slice(0, 3), [text("RFB 003.008\n"), [1], [1]]);
    assert.deepEqual(sent[3], [0, 0, 0, 0, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 0, 8, 16, 0, 0, 0]);
    assert.deepEqual(sent[4], [2, 0, ...u16(3), ...s32(1), ...s32(0), ...s32(-223)]);
    assert.deepEqual(opened.draw, [{ kind: "init", width: 4, height: 2, name: "hostbox" }]);
    const { send, draw } = heard(rfb, UPDATE, step);
    assert.deepEqual(send, []);
    assert.deepEqual(draw.map((d) => d.kind), ["raw", "copy", "size", "done"]);
    assert.deepEqual({ ...draw[0], pixels: [...draw[0].pixels] }, {
      kind: "raw", x: 0, y: 0, w: 2, h: 1, pixels: [255, 0, 0, 255, 0, 255, 0, 255],
    });
    assert.deepEqual(draw[1], { kind: "copy", x: 2, y: 1, w: 2, h: 1, sx: 0, sy: 0 });
    assert.deepEqual(draw[2], { kind: "size", width: 8, height: 4 });
  });
}

test("an update request asks for the whole screen, incrementally or not", () => {
  assert.deepEqual([...update(false, 1280, 800)], [3, 0, 0, 0, 0, 0, ...u16(1280), ...u16(800)]);
  assert.deepEqual([...update(true, 8, 4)], [3, 1, 0, 0, 0, 0, 0, 8, 0, 4]);
});

test("a server that wants a password, or speaks another version, is refused in words", () => {
  const password = [...text("RFB 003.008\n"), 1, 2];
  assert.throws(() => new Rfb().feed(Uint8Array.from(password)), /password/);
  assert.throws(() => new Rfb().feed(Uint8Array.from(text("RFB 003.003\n"))), /003\.008/);
  const said = [...text("RFB 003.008\n"), 0, ...s32(4), ...text("full")];
  assert.throws(() => new Rfb().feed(Uint8Array.from(said)), /full/);
  const odd = [...GREETING, 0, 0, ...u16(1), ...rect(0, 0, 1, 1, 16)];
  assert.throws(() => new Rfb().feed(Uint8Array.from(odd)), /encoding 16/);
});

test("a key is the keysym of what the browser reports, and the pointer is a mask and a place", () => {
  const sym = (key, code) => keysym({ key, code });
  const keys = ["a", "A", "é", "€", " ", "Enter", "Tab", "Backspace", "Escape", "ArrowLeft", "Delete", "F1", "F12"];
  assert.deepEqual(keys.map((k) => sym(k)),
    [0x61, 0x41, 0xe9, 0x10020ac, 0x20, 0xff0d, 0xff09, 0xff08, 0xff1b, 0xff51, 0xffff, 0xffbe, 0xffc9]);
  const sided = [["Shift", "ShiftLeft"], ["Shift", "ShiftRight"], ["Control", "ControlLeft"], ["Alt", "AltRight"]];
  assert.deepEqual(sided.map(([k, c]) => sym(k, c)), [0xffe1, 0xffe2, 0xffe3, 0xffea]);
  assert.deepEqual(["Dead", "Unidentified", "Meta", "Process"].map((k) => sym(k)), [null, null, null, null]);
  assert.deepEqual([...key(true, 0x61)], [4, 1, 0, 0, 0, 0, 0, 0x61]);
  assert.deepEqual([...key(false, 0x10020ac)], [4, 0, 0, 0, 1, 0, 0x20, 0xac]);
  assert.deepEqual([...pointer(5, 1279, 799)], [5, 5, 4, 255, 3, 31]);
});
