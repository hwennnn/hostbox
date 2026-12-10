// A browser's DecompressionStream is a TransformStream: a write resolves once its bytes are
// inflated and all they give is queued, which the decoder counts on to find a rectangle cut
// short. Node's resolves a write before it inflates, so the tests inflate with this one.
import zlib from "node:zlib";

globalThis.DecompressionStream = class {
  constructor() {
    const inflate = zlib.createInflate();
    return new TransformStream({
      transform: (chunk, out) => new Promise((done, fail) => {
        globalThis.inflateWrites?.push(chunk.length);
        // A read side the decoder cancelled takes nothing more, as in a browser.
        const take = (part) => { try { out.enqueue(new Uint8Array(part)); } catch {} };
        inflate.on("data", take).once("error", fail).write(chunk);
        inflate.flush(zlib.constants.Z_SYNC_FLUSH, () => (inflate.off("data", take).off("error", fail), done()));
      }),
    });
  }
};
