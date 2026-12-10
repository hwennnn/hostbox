// hostbox/web/rfb.js against a guest server's bytes, under Node's test runner.
import assert from "node:assert/strict";
import { test } from "node:test";
import zlib from "node:zlib";
import "./inflate.mjs";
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
const heard = async (rfb, bytes, step) => {
  const all = { send: [], draw: [] };
  for (let at = 0; at < bytes.length; at += step) {
    const read = await rfb.feed(Uint8Array.from(bytes.slice(at, at + step)));
    all.send.push(...read.send);
    all.draw.push(...read.draw);
  }
  return all;
};

for (const step of [1, 7, 4096]) {
  test(`the handshake, a raw rectangle, a CopyRect, and a DesktopSize, ${step} bytes at a time`, async () => {
    const rfb = new Rfb();
    const opened = await heard(rfb, GREETING, step);
    const sent = opened.send.map((b) => [...b]);
    assert.deepEqual(sent.slice(0, 3), [text("RFB 003.008\n"), [1], [1]]);
    assert.deepEqual(sent[3], [0, 0, 0, 0, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 0, 8, 16, 0, 0, 0]);
    assert.deepEqual(sent[4], [2, 0, ...u16(4), ...s32(16), ...s32(1), ...s32(0), ...s32(-223)]);
    assert.deepEqual(opened.draw, [{ kind: "init", width: 4, height: 2, name: "hostbox" }]);
    const { send, draw } = await heard(rfb, UPDATE, step);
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

test("a server that wants a password, speaks another version, or sends what the viewer cannot read, is refused in words", async () => {
  const refused = (bytes, why) => assert.rejects(new Rfb().feed(Uint8Array.from(bytes)), why);
  await refused([...text("RFB 003.008\n"), 1, 2], /password/);
  await refused(text("RFB 003.003\n"), /003\.008/);
  await refused([...text("RFB 003.008\n"), 0, ...s32(4), ...text("full")], /full/);
  await refused([...GREETING, 0, 0, ...u16(1), ...rect(0, 0, 1, 1, 5)], /encoding 5/);
  const zrle = (data) => [...GREETING, 0, 0, ...u16(1), ...rect(0, 0, 1, 1, 16), ...s32(data.length), ...data];
  await refused(zrle(text("not zlib")), /ZRLE data does not inflate/);
  await refused(zrle(await deflater()([17])), /subencoding 17/);
  await refused(zrle(await deflater()([130, 0, 0, 0, 1, 1, 1, 2])), /palette of 2/);
});

// One zlib stream for a connection, flushed at the end of each rectangle, as a ZRLE server writes it.
const deflater = () => {
  const stream = zlib.createDeflate();
  return (bytes) => new Promise((done) => {
    const parts = [], take = (part) => parts.push(part);
    stream.on("data", take).write(Buffer.from(bytes));
    stream.flush(zlib.constants.Z_SYNC_FLUSH, () => (stream.off("data", take), done([...Buffer.concat(parts)])));
  });
};
const runLength = (n) => [...Array(Math.floor((n - 1) / 255)).fill(255), (n - 1) % 255];
// Each bits-wide index from the left of its byte, each row starting a new byte.
const packed = (indices, w, bits) => indices.reduce((bytes, index, k) => {
  const at = (k % w) * bits % 8;
  if (at === 0) bytes.push(0);
  bytes[bytes.length - 1] |= index << (8 - bits - at);
  return bytes;
}, []);
// Pictures of one or two tiles, each as RGB colours and as one ZRLE subencoding.
const C = [[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 255, 255], [0, 255, 255]];
const of = (w, h, pick) => ({ w, h, rgb: Array.from({ length: w * h }, (_, k) => C[pick(k)]) });
const PICTURES = [
  ["raw", of(3, 2, (k) => k % 5), (p, c) => [0, ...p.rgb.flatMap(c)]],
  ["solid", of(5, 3, () => 3), (p, c) => [1, ...c(C[3])]],
  ...[2, 3, 5].map((n) => [`a packed palette of ${n}`, of(9, 2, (k) => k % n), (p, c) =>
    [n, ...C.slice(0, n).flatMap(c), ...packed(p.rgb.map((rgb) => C.indexOf(rgb)), 9, n > 4 ? 4 : n > 2 ? 2 : 1)]]),
  ["plain RLE", of(64, 8, (k) => (k < 300 ? 0 : 1)), (p, c) => [128, ...c(C[0]), ...runLength(300), ...c(C[1]), ...runLength(212)]],
  ["palette RLE over two tiles", of(70, 2, (k) => (k % 70 === 0 || k % 70 === 64 ? 2 : 4)), (p, c) =>
    [64, 6].flatMap((tw) => [130, ...c(C[2]), ...c(C[4]), 0, 129, ...runLength(tw - 1), 0, 129, ...runLength(tw - 1)])],
];
const FORMATS = [
  ["the page's own pixel format", undefined, (rgb) => [...rgb, 0], (rgb) => rgb],
  ["a 16-bit pixel format", [16, 16, 0, 1, 0, 31, 0, 63, 0, 31, 11, 5, 0, 0, 0, 0], (rgb) => {
    const v = (rgb[0] >> 3) << 11 | (rgb[1] >> 2) << 5 | rgb[2] >> 3;
    return [v & 255, v >> 8];
  }],
  // A CPIXEL is the three bytes of the pixel, in its own order, that hold the colours.
  ...[[1, 16, 8, 0, "low", (rgb) => [0, ...rgb]], [1, 24, 16, 8, "high", (rgb) => [...rgb, 0]], [0, 8, 16, 24, "high", (rgb) => [0, ...rgb]]]
    .map(([big, r, g, b, where, pixel]) => [`a ${big ? "big" : "little"}-endian 32-bit format in the ${where} three bytes`,
      [32, 24, big, 1, 0, 255, 0, 255, 0, 255, r, g, b, 0, 0, 0], pixel, (rgb) => rgb]),
];

// Each runs to its end or fails at once: a decoder that waits forever fails by the timeout.
const ONCE = { timeout: 5000 };
for (const [name, format, pixel, cpixel = pixel] of FORMATS) {
  for (const step of [1, 7, 4096]) {
    test(`every ZRLE subencoding in ${name}, ${step} bytes at a time, draws the raw picture`, ONCE, async () => {
      const deflate = deflater(), body = [];
      for (const [, p, encode] of PICTURES) {
        const data = await deflate(encode(p, cpixel));
        body.push(...rect(1, 2, p.w, p.h, 0), ...p.rgb.flatMap(pixel), ...rect(1, 2, p.w, p.h, 16), ...s32(data.length), ...data);
      }
      const rfb = new Rfb(format);
      const opened = await heard(rfb, GREETING, step);
      if (format) assert.deepEqual([...opened.send[3]], [0, 0, 0, 0, ...format]);
      const { draw } = await heard(rfb, [0, 0, ...u16(2 * PICTURES.length), ...body], step);
      assert.equal(draw.pop().kind, "done");
      PICTURES.forEach(([what, p], k) => {
        const [raw, zrle] = draw.slice(2 * k, 2 * k + 2).map((d) => ({ ...d, pixels: [...d.pixels] }));
        assert.deepEqual(raw, { kind: "raw", x: 1, y: 2, w: p.w, h: p.h, pixels: p.rgb.flatMap((rgb) => [...rgb, 255]) }, what);
        assert.deepEqual(zrle, raw, what);
      });
    });
  }
}

const opened = async (rfb = new Rfb()) => (await rfb.feed(Uint8Array.from(GREETING)), rfb);
const zrle = (data, w = 1, h = 1) => [0, 0, ...u16(1), ...rect(0, 0, w, h, 16), ...s32(data.length), ...data];

test("a ZRLE rectangle whose bytes are all inflated before its tiles end is refused there", ONCE, async () => {
  const rfb = await opened(), deflate = deflater();
  const { draw } = await rfb.feed(Uint8Array.from(zrle(await deflate([1, 1, 2, 3]))));
  assert.deepEqual(draw.map((d) => d.kind), ["raw", "done"]);
  await assert.rejects(rfb.feed(Uint8Array.from(zrle(await deflate([1, 255])))), /ended before its tiles/);
});

test("a run past its tile, and more than a rectangle can hold, are refused before the rest is read", ONCE, async () => {
  let rfb = await opened();
  const run = await deflater()([128, 1, 2, 3, ...Buffer.alloc(1 << 20, 255)]);
  await assert.rejects(rfb.feed(Uint8Array.from(zrle(run, 64, 64))), /run of 4336 is past its tile/);
  assert.ok(rfb.zlib.out.length <= 1 << 16, `held ${rfb.zlib.out.length} inflated bytes`);
  rfb = await opened();
  await assert.rejects(rfb.feed(Uint8Array.from(zrle(await deflater()([0, 1, 2, 3, ...Buffer.alloc(2048)])))), /inflates past/);
  rfb = await opened();
  await assert.rejects(rfb.feed(Uint8Array.from(zrle([]).with(17, 1))), /65536 bytes is past what 1 by 1/);
  rfb = await opened();
  await assert.rejects(rfb.feed(Uint8Array.from(zrle([], 65535, 65535))), /65535 by 65535 is more than this page holds/);
  rfb = await opened();
  await assert.rejects(rfb.feed(new Uint8Array((1 << 26) + 1)), /has not read yet/);
});

test("rectangles that each fit, but together hold more pixels than the page does, are refused", ONCE, async () => {
  const rfb = await opened(), deflate = deflater(), solid = [];
  for (let k = 0; k < 64 * 64; k++) solid.push(1, 9, 9, 9);
  const update = [0, 0, ...u16(5)];
  for (let k = 0; k < 5; k++) {
    const data = await deflate(solid);
    update.push(...rect(0, 0, 4096, 4096, 16), ...s32(data.length), ...data);
  }
  await assert.rejects(rfb.feed(Uint8Array.from(update)), /more to draw at once than this page holds/);
});

test("a stopped decoder gives back no draw, and inflates nothing more", ONCE, async () => {
  const rfb = await opened(), deflate = deflater();
  const read = rfb.feed(Uint8Array.from(zrle(await deflate([1, 1, 2, 3]))));
  rfb.stop();
  await assert.rejects(read, /closed/);
  await assert.rejects(rfb.feed(Uint8Array.from(zrle(await deflate([1, 1, 2, 3])))), /closed/);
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

test("a ZRLE rectangle's bytes go to the browser's inflater a piece at a time", ONCE, async () => {
  const rfb = await opened(), deflate = deflater(), tiles = [];
  for (let t = 0; t < 6; t++) tiles.push(0, ...Array.from({ length: 64 * 64 * 3 }, () => Math.random() * 256 | 0));
  const data = await deflate(tiles);
  assert.ok(data.length > 1 << 16, `only ${data.length} bytes`);
  globalThis.inflateWrites = [];
  const { draw } = await rfb.feed(Uint8Array.from(zrle(data, 384, 64)));
  const writes = globalThis.inflateWrites;
  delete globalThis.inflateWrites;
  assert.deepEqual(draw.map((d) => d.kind), ["raw", "done"]);
  assert.deepEqual([draw[0].pixels[0], draw[0].pixels[1], draw[0].pixels[2]], tiles.slice(1, 4));
  assert.ok(writes.length > 1 && Math.max(...writes) <= 1 << 16, `writes ${writes}`);
});
