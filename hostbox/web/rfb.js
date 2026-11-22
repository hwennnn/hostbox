// What a viewer reads from a guest's VNC server, RFB 3.8 with no password,
// and what it answers. It touches no page: the viewer paints what feed returns.
const VERSION = "RFB 003.008\n";
// 32 bits a pixel, true colour, red in the lowest byte: a pixel is R, G, B, unused.
const FORMAT = [0, 0, 0, 0, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 0, 8, 16, 0, 0, 0];
const RAW = 0, COPY = 1, SIZE = -223;
const ENCODINGS = [2, 0, 0, 3, ...[COPY, RAW, SIZE].flatMap((e) => [e >>> 24 & 255, e >>> 16 & 255, e >>> 8 & 255, e & 255])];

export const update = (incremental, width, height) =>
  Uint8Array.of(3, incremental ? 1 : 0, 0, 0, 0, 0, width >> 8, width & 255, height >> 8, height & 255);
const u32 = (n) => [n >>> 24 & 255, n >>> 16 & 255, n >>> 8 & 255, n & 255];
export const key = (down, sym) => Uint8Array.of(4, down ? 1 : 0, 0, 0, ...u32(sym));
export const pointer = (mask, x, y) => Uint8Array.of(5, mask, x >> 8, x & 255, y >> 8, y & 255);

const NAMED = {
  Backspace: 0xff08, Tab: 0xff09, Enter: 0xff0d, Escape: 0xff1b, Delete: 0xffff, Home: 0xff50,
  ArrowLeft: 0xff51, ArrowUp: 0xff52, ArrowRight: 0xff53, ArrowDown: 0xff54, PageUp: 0xff55,
  PageDown: 0xff56, End: 0xff57, Insert: 0xff63, ContextMenu: 0xff67, CapsLock: 0xffe5,
};
const SIDED = { Shift: 0xffe1, Control: 0xffe3, Alt: 0xffe9 };

// X's keysym for what the browser reports: a character is its own code point,
// Latin-1 as is and the rest above 0x1000000. Null for what has none, Meta too.
export function keysym({ key, code = "" }) {
  if (key in SIDED) return SIDED[key] + (code.endsWith("Right") ? 1 : 0);
  if (key in NAMED) return NAMED[key];
  const f = /^F([1-9]|1[0-2])$/.exec(key);
  if (f) return 0xffbd + Number(f[1]);
  if ([...key].length !== 1) return null;
  const point = key.codePointAt(0);
  return point < 0x100 ? point : 0x1000000 + point;
}

export class Rfb {
  constructor() {
    [this.chunks, this.length, this.step, this.rects] = [[], 0, this.version, 0];
  }

  // The bytes to send and the things to draw, from the bytes that came.
  feed(bytes) {
    this.chunks.push(bytes);
    this.length += bytes.length;
    const out = { send: [], draw: [] };
    while (this.step(out));
    return out;
  }

  // The first n bytes as a DataView, or null until they have all come.
  need(n) {
    if (this.length < n) return null;
    if (this.chunks[0].length < n) {
      const all = new Uint8Array(this.length);
      this.chunks.reduce((at, chunk) => (all.set(chunk, at), at + chunk.length), 0);
      this.chunks = [all];
    }
    const first = this.chunks[0];
    return new DataView(first.buffer, first.byteOffset, n);
  }

  drop(n) {
    this.chunks[0] = this.chunks[0].subarray(n);
    this.length -= n;
    if (!this.chunks[0].length) this.chunks.shift();
    return true;
  }

  said(at, view = this.need(at + 4)) {
    const told = view && this.need(at + 4 + view.getUint32(at));
    if (told) throw new Error(`the server said: ${text(told, at + 4)}`);
    return false;
  }

  version(out) {
    const view = this.need(12);
    if (!view) return false;
    if (text(view, 0) !== VERSION) throw new Error(`the server speaks ${text(view, 0).trim()}; this viewer reads ${VERSION.trim()}`);
    out.send.push(new TextEncoder().encode(VERSION));
    this.step = this.security;
    return this.drop(12);
  }

  security(out) {
    const view = this.need(1), types = view && this.need(1 + view.getUint8(0));
    if (view?.getUint8(0) === 0) return this.said(1);
    if (!types) return false;
    if (!new Uint8Array(types.buffer, types.byteOffset + 1, types.byteLength - 1).includes(1))
      throw new Error("the server asks for a password, and hostbox's has none");
    out.send.push(Uint8Array.of(1));
    this.step = this.result;
    return this.drop(types.byteLength);
  }

  result(out) {
    const view = this.need(4);
    if (!view) return false;
    if (view.getUint32(0) !== 0) return this.said(4);
    out.send.push(Uint8Array.of(1));
    this.step = this.init;
    return this.drop(4);
  }

  init(out) {
    const head = this.need(24), view = head && this.need(24 + head.getUint32(20));
    if (!view) return false;
    const [width, height] = [view.getUint16(0), view.getUint16(2)];
    out.draw.push({ kind: "init", width, height, name: text(view, 24) });
    out.send.push(Uint8Array.from(FORMAT), Uint8Array.from(ENCODINGS));
    this.step = this.message;
    return this.drop(view.byteLength);
  }

  message() {
    const kind = this.need(1)?.getUint8(0), sizes = { 1: 6, 2: 1, 3: 8, 0: 4 };
    const head = kind !== undefined && this.need(sizes[kind] ?? 0);
    if (!head) return false;
    if (kind === 0) {
      [this.rects, this.step] = [head.getUint16(2), this.rect];
      return this.drop(4);
    }
    const more = { 1: () => 6 * head.getUint16(4), 2: () => 0, 3: () => head.getUint32(4) }[kind];
    if (!more) throw new Error(`server message type ${kind} is not one this viewer reads`);
    const whole = this.need(head.byteLength + more());
    return whole ? this.drop(whole.byteLength) : false;
  }

  rect(out) {
    if (this.rects === 0) {
      out.draw.push({ kind: "done" });
      this.step = this.message;
      return true;
    }
    const view = this.need(12);
    if (!view) return false;
    const [x, y, w, h] = [0, 2, 4, 6].map((at) => view.getUint16(at)), encoding = view.getInt32(8);
    const size = { [RAW]: 12 + w * h * 4, [COPY]: 16, [SIZE]: 12 }[encoding];
    if (size === undefined) throw new Error(`encoding ${encoding} was not asked for`);
    const whole = this.need(size);
    if (!whole) return false;
    if (encoding === RAW) {
      const pixels = new Uint8ClampedArray(whole.buffer.slice(whole.byteOffset + 12, whole.byteOffset + size));
      for (let i = 3; i < pixels.length; i += 4) pixels[i] = 255;
      out.draw.push({ kind: "raw", x, y, w, h, pixels });
    } else if (encoding === COPY) {
      out.draw.push({ kind: "copy", x, y, w, h, sx: whole.getUint16(12), sy: whole.getUint16(14) });
    } else out.draw.push({ kind: "size", width: w, height: h });
    this.rects -= 1;
    return this.drop(size);
  }
}

function text(view, at) {
  return new TextDecoder().decode(new Uint8Array(view.buffer, view.byteOffset + at, view.byteLength - at));
}
