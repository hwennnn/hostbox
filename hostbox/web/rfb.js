// What a viewer reads from a guest's VNC server, RFB 3.8 with no password,
// and what it answers. It touches no page: the viewer paints what feed returns.
const VERSION = "RFB 003.008\n";
// 32 bits a pixel, true colour, red in the lowest byte: a pixel is R, G, B, unused.
const PAGE = [32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 0, 8, 16, 0, 0, 0];
const RAW = 0, COPY = 1, ZRLE = 16, SIZE = -223;
const QUEUED = 1 << 26; // Bytes not yet read: a 4K screen's raw frame, twice over.
// ZRLE only where the browser inflates zlib; raw is there for a server without it.
const ASKED = [...(globalThis.DecompressionStream ? [ZRLE] : []), COPY, RAW, SIZE];
const ENCODINGS = [2, 0, 0, ASKED.length, ...ASKED.flatMap((e) => [e >>> 24 & 255, e >>> 16 & 255, e >>> 8 & 255, e & 255])];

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
  constructor(format = PAGE) {
    [this.chunks, this.length, this.step, this.rects, this.busy] = [[], 0, this.version, 0, Promise.resolve()];
    [this.format, this.pixel] = [format, pixels(format)];
  }

  // The bytes to send and the things to draw, from the bytes that came, in the order they came.
  feed(bytes) {
    if (this.stopped) return Promise.reject(STOPPED);
    this.chunks.push(bytes);
    this.length += bytes.length;
    const out = { send: [], draw: [] };
    if (this.length > QUEUED)
      return (this.chunks = [], this.busy = Promise.reject(new Error(`the server sent ${this.length} bytes this viewer has not read yet`)));
    return (this.busy = this.busy.then(async () => {
      while (!this.stopped && await this.step(out));
      if (this.stopped) throw STOPPED;
      return out;
    }));
  }

  // A connection the page closed or replaced: what it was decoding is dropped.
  stop() {
    this.stopped = true;
    this.zlib?.stop();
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
    out.send.push(Uint8Array.of(0, 0, 0, 0, ...this.format), Uint8Array.from(ENCODINGS));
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
    const { size: n, put } = this.pixel.raw, zrle = 16 + (this.need(16)?.getUint32(12) ?? 0);
    const size = ASKED.includes(encoding) && { [RAW]: 12 + w * h * n, [COPY]: 16, [ZRLE]: zrle, [SIZE]: 12 }[encoding];
    if (!size) throw new Error(`encoding ${encoding} was not asked for`);
    // A ZRLE rectangle's pixels are held before its data is read, so its size is bounded first: 8K is half of this.
    if (encoding === ZRLE && w * h > 1 << 26) throw new Error(`a ZRLE rectangle of ${w} by ${h} is more than this page holds`);
    // The most a rectangle's tiles inflate to: plain RLE of runs of 1, or a full palette, in every tile.
    const tiles = Math.ceil(w / 64) * Math.ceil(h / 64), c = this.pixel.zrle.size, most = w * h * (c + 1) + tiles * (1 + 127 * c);
    if (encoding === ZRLE && zrle - 16 > most + (most >> 8) + 64)
      throw new Error(`a ZRLE rectangle of ${zrle - 16} bytes is past what ${w} by ${h} pixels can take`);
    const whole = this.need(size);
    if (!whole) return false;
    // What one read draws is held until the page draws it, so all its rectangles' pixels are bounded too.
    if ((encoding === RAW || encoding === ZRLE) && (out.pixels = (out.pixels ?? 0) + w * h) > 1 << 26)
      throw new Error("the server sent more to draw at once than this page holds");
    const bytes = new Uint8Array(whole.buffer, whole.byteOffset, size);
    if (encoding === RAW) {
      const pixels = new Uint8ClampedArray(w * h * 4);
      for (let k = 0; k < w * h; k++) put(bytes, 12 + k * n, pixels, k * 4);
      out.draw.push({ kind: "raw", x, y, w, h, pixels });
    } else if (encoding === COPY) {
      out.draw.push({ kind: "copy", x, y, w, h, sx: whole.getUint16(12), sy: whole.getUint16(14) });
    } else if (encoding === SIZE) out.draw.push({ kind: "size", width: w, height: h });
    else (this.zlib ??= new Inflate()).write(bytes.slice(16));
    this.rects -= 1;
    this.drop(size);
    return encoding !== ZRLE || this.tiles(out, x, y, w, h, most);
  }

  // A ZRLE rectangle's 64-pixel tiles, read as the browser inflates them: a tile that runs short is read again once what it lacked has come.
  async tiles(out, x, y, w, h, most) {
    const pixels = new Uint8ClampedArray(w * h * 4), zlib = this.zlib;
    for (let ty = 0; ty < h; ty += 64) {
      for (let tx = 0; tx < w; tx += 64) {
        const spot = (k, tw) => ((ty + Math.floor(k / tw)) * w + tx + k % tw) * 4;
        for (;;) {
          try {
            zlib.at = tile(zlib.out, zlib.at, pixels, spot, Math.min(64, w - tx), Math.min(64, h - ty), this.pixel.zrle);
            break;
          } catch (error) {
            if (error !== SHORT) throw error;
            await zlib.more(SHORT.at - zlib.at, most);
          }
        }
      }
    }
    out.draw.push({ kind: "raw", x, y, w, h, pixels });
    return true;
  }
}

// How to paint a pixel of the format asked for as R, G, B, 255. A raw PIXEL is the whole pixel.
// A ZRLE CPIXEL is 3 bytes where a 32-bit pixel's colours fit in its low or its high three
// bytes: the pixel's bytes in its own order less the one they leave out (RFC 6143, 7.7.5).
function pixels([bits, depth, big, , ...rest]) {
  const max = [0, 2, 4].map((i) => rest[i] << 8 | rest[i + 1]), shift = rest.slice(6, 9), size = bits / 8;
  const used = max.reduce((all, m, i) => (all | m << shift[i]) >>> 0, 0), low = used < 1 << 24, high = !(used & 255);
  const own = bits === 32 && !big && `${max}` === "255,255,255" && `${shift}` === "0,8,16";
  const reader = (n, skip) => ({ size: n, put: (b, at, to, i) => {
    let v = 0;
    for (let k = 0; !own && k < n; k++) v = (v | b[at + k] << 8 * (big ? size - 1 - skip - k : skip + k)) >>> 0;
    for (let c = 0; c < 3; c++) to[i + c] = own ? b[at + c] : (v >>> shift[c] & max[c]) * 255 / max[c];
    to[i + 3] = 255;
  } });
  const three = bits === 32 && depth <= 24 && (low || high);
  return { raw: reader(size, 0), zrle: three ? reader(3, (big ? high : low) ? 0 : 1) : reader(size, 0) };
}

// The connection's one zlib stream, which every ZRLE rectangle goes on with, inflated by the browser.
// A browser holds all that one write inflates to before it gives any of it, and deflate inflates up
// to about 1032 times, so the stream is written PIECE bytes at a time, each once the last gave all it had.
const PIECE = 1 << 16; // At most about 66 MB inflated at once, and few waits a frame.
class Inflate {
  constructor() {
    const stream = new DecompressionStream("deflate");
    [this.writer, this.reader, this.out, this.at] = [stream.writable.getWriter(), stream.readable.getReader(), new Uint8Array(0), 0];
    [this.queued, this.written] = [[], null];
  }

  write(bytes) {
    if (bytes.length) this.queued.push(bytes);
  }

  // The next piece of what came, written once the piece before it has given all it will.
  next() {
    const piece = this.queued[0].subarray(0, PIECE);
    this.queued[0] = this.queued[0].subarray(PIECE);
    if (!this.queued[0].length) this.queued.shift();
    this.written = this.writer.write(piece).catch(() => {});
  }

  stop() {
    [this.reader.cancel(), this.writer.abort()].forEach((done) => done.catch(() => {}));
  }

  // Until n bytes are held past `at`, and never more than most.
  async more(n, most) {
    const parts = [this.out.subarray(this.at)];
    for (let held = parts[0].length; held < n;) {
      parts.push(await this.read());
      held += parts.at(-1).length;
      if (held > most) throw new Error(`a ZRLE rectangle inflates past the ${most} bytes its tiles can take`);
    }
    [this.out, this.at] = [new Uint8Array(parts.reduce((n, part) => n + part.length, 0)), 0];
    parts.reduce((at, part) => (this.out.set(part, at), at + part.length), 0);
  }

  // A browser's write resolves once its bytes are inflated and what they give is queued,
  // so a read still waiting a task after that has nothing more to come.
  async read() {
    this.reading ??= this.reader.read();
    for (;;) {
      if (!this.written) {
        if (!this.queued.length) throw new Error("a ZRLE rectangle ended before its tiles did");
        this.next();
      }
      const idle = this.written.then(() => new Promise((done) => setTimeout(done, 0, IDLE)));
      const got = await Promise.race([this.reading, idle]).catch((error) => {
        throw new Error(`the server's ZRLE data does not inflate: ${error.message}`);
      });
      if (got === IDLE) {
        this.written = null;
        continue;
      }
      this.reading = null;
      if (got.done) throw STOPPED;
      return got.value;
    }
  }
}

const IDLE = Symbol("idle"), STOPPED = new Error("the viewer closed this connection");
const SHORT = new Error("more of the tile is still to inflate");
// One ZRLE tile of tw by th pixels from b at `at`: where it ends, or SHORT until it has all come.
function tile(b, at, to, spot, tw, th, { size: n, put }) {
  const has = (more) => {
    if (at + more > b.length) throw Object.assign(SHORT, { at: at + more });
  };
  const byte = () => (has(1), b[at++]);
  const colour = (c = new Uint8ClampedArray(4)) => (has(n), put(b, at, c, 0), at += n, c);
  const length = (left, run = 1, more = 255) => {
    while (more === 255) if ((run += more = byte()) > left) throw new Error(`a ZRLE run of ${run} is past its tile`);
    return run;
  };
  const kind = byte(), all = tw * th;
  const palette = Array.from({ length: kind <= 16 ? kind : kind >= 130 ? kind - 128 : 0 }, () => colour());
  const pick = (i) => {
    if (i >= palette.length) throw new Error(`ZRLE index ${i} is past a palette of ${palette.length}`);
    return palette[i];
  };
  if (kind === 0) {
    has(all * n);
    for (let k = 0; k < all; k++, at += n) put(b, at, to, spot(k, tw));
  } else if (kind === 1) for (let k = 0; k < all; k++) to.set(palette[0], spot(k, tw));
  else if (kind <= 16) {
    const bits = kind > 4 ? 4 : kind > 2 ? 2 : 1, row = Math.ceil(tw * bits / 8);
    has(row * th);
    for (let k = 0; k < all; k++) {
      const x = k % tw, shift = 8 - bits - x * bits % 8;
      to.set(pick(b[at + Math.floor(k / tw) * row + Math.floor(x * bits / 8)] >> shift & (1 << bits) - 1), spot(k, tw));
    }
    at += row * th;
  } else if (kind === 128 || kind >= 130) {
    for (let k = 0; k < all;) {
      const index = kind === 128 ? null : byte(), c = index === null ? colour() : pick(index & 127);
      const run = index === null || index & 128 ? length(all - k) : 1;
      for (const end = k + run; k < end; k++) to.set(c, spot(k, tw));
    }
  } else throw new Error(`ZRLE subencoding ${kind} is not one RFB defines`);
  return at;
}

function text(view, at) {
  return new TextDecoder().decode(new Uint8Array(view.buffer, view.byteOffset + at, view.byteLength - at));
}
