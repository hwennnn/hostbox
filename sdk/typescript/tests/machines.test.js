import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import { afterEach, test } from "node:test"
import { Hostbox, HostUnavailable, Machine, MissingKey } from "hostbox-sdk"

const hb = new Hostbox()
const INTERLEAVED = "echo one; sleep 0.2; echo two >&2; sleep 0.2; echo three"
const count = async () => (await hb.list()).length

afterEach(async () => {
  for (const machine of await hb.list()) await machine.delete()
})

test("the README example runs", async () => {
  const readme = await readFile(new URL("../README.md", import.meta.url), "utf8")
  const [, example] = readme.match(/```js\n(.*?)```/s)
  const printed = []
  const run = Object.getPrototypeOf(async () => {}).constructor
  await run("Hostbox", "console", example.replace(/^import .*\n/m, ""))(Hostbox, { log: (...said) => printed.push(said.join(" ")) })
  assert.deepEqual(printed, ["0 hello\n"])
  assert.equal(await count(), 0)
})

test("a create resolves with a ready machine, and a key makes one", async () => {
  const machine = await hb.create({ name: "t", metadata: { k: "v" } })
  assert.deepEqual([machine.name, machine.state, machine.data.runtime.ready], ["t", "running", true])
  assert.equal((await hb.get("t")).id, machine.id)
  assert.equal((await hb.create({ desiredState: "stopped" })).state, "stopped")
  const first = await hb.create({ name: "u" }, { idempotencyKey: "once" })
  assert.equal((await hb.create({ name: "u" }, { idempotencyKey: "once" })).id, first.id)
  assert.equal(await count(), 3)
})

test("a create whose answer was lost is sent again under its key and makes one", async () => {
  const lost = []
  const losing = async (url, init) => {
    const response = await fetch(url, init)
    if (init.method === "POST" && !lost.length) {
      lost.push(await response.text())
      throw new TypeError("fetch failed", { cause: new Error("the answer was lost") })
    }
    return response
  }
  const machine = await new Hostbox({ fetch: losing }).create({ name: "t" })
  assert.deepEqual([machine.name, lost.length, await count()], ["t", 1, 1])
})

const cutOff = (response) => {
  const body = new ReadableStream({ start: (c) => c.error(new TypeError("terminated")) })
  return new Response(body, { status: response.status, headers: response.headers })
}

test("a create whose body was lost after the headers is sent again under its key", async () => {
  const keys = []
  const losing = async (url, init) => {
    const response = await fetch(url, init)
    if (init.method !== "POST") return response
    keys.push(init.headers["Idempotency-Key"])
    return keys.length === 1 ? cutOff(response) : response
  }
  const machine = await new Hostbox({ fetch: losing }).create({ name: "t" })
  assert.deepEqual([machine.name, machine.state, await count()], ["t", "running", 1])
  assert.deepEqual([keys.length, keys[0]], [2, keys[1]])
})

test("an exec whose body was lost rejects with host_unavailable and is not sent again", async () => {
  const machine = await hb.create()
  const sent = []
  const losing = async (url, init) => { sent.push(url); return cutOff(await fetch(url, init)) }
  const lost = await new Machine(new Hostbox({ fetch: losing }), machine.data).exec("true").catch((e) => e)
  assert.ok(lost instanceof HostUnavailable, `${lost} is not HostUnavailable`)
  assert.deepEqual([lost.retryable, sent.length], [false, 1])
})

test("exec resolves with the code, the output, and whether it was cut", async () => {
  const machine = await hb.create()
  const done = await machine.exec(["cat", "/data/nope"])
  assert.deepEqual([done.exitCode, done.stdout, done.truncated], [1, "", false])
  assert.match(done.stderr, /No such file/)
  assert.equal((await machine.exec(["head", "-c", "2M", "/dev/zero"])).truncated, true)
})

test("stop, start, suspend, resume, and list", async () => {
  const machine = await hb.create({ name: "t", metadata: { k: "v" } })
  assert.equal((await machine.stop({ timeoutSeconds: 0 })).state, "stopped")
  assert.equal((await machine.stop()).state, "stopped")
  assert.equal((await machine.start()).state, "running")
  assert.equal((await machine.suspend()).state, "suspended")
  assert.equal((await machine.resume()).state, "running")
  await hb.create({ name: "u" })
  assert.deepEqual((await hb.list()).map((m) => m.name), ["u", "t"])
  assert.deepEqual((await hb.list({ metadata: { k: "v" } })).map((m) => m.name), ["t"])
  assert.deepEqual(await hb.list({ state: "stopped" }), [])
})

test("execStream yields the output as it comes, then the exit", async () => {
  const got = []
  for await (const event of (await hb.create()).execStream(INTERLEAVED)) got.push(event)
  const end = got.pop()
  assert.deepEqual(got, [
    { type: "stdout", data: "one\n" }, { type: "stderr", data: "two\n" }, { type: "stdout", data: "three\n" },
  ])
  assert.deepEqual([end.type, end.exitCode, end.id.slice(0, 3)], ["exit", 0, "ex_"])
})

test("a stream cut before its exit rejects and is not sent again", async () => {
  const machine = await hb.create()
  const sent = []
  const cut = async (url) => {
    sent.push(url)
    return new Response('event: stdout\ndata: {"data": "partial"}\n\n', { status: 200 })
  }
  const got = new Machine(new Hostbox({ fetch: cut }), machine.data).execStream("true")
  assert.deepEqual((await got.next()).value, { type: "stdout", data: "partial" })
  const lost = await got.next().catch((error) => error)
  assert.ok(lost instanceof HostUnavailable)
  assert.deepEqual([lost.code, lost.retryable, sent.length], ["host_unavailable", false, 1])
})

test("a file written reads back byte for byte", async () => {
  const machine = await hb.create()
  const data = new Uint8Array(256 * 300).map((_, i) => i % 256)
  const put = await machine.writeFile("/data/home/a/b.bin", data, { parents: true })
  assert.deepEqual(put, { path: "/data/home/a/b.bin", size: data.length })
  assert.deepEqual(await machine.readFile("/data/home/a/b.bin"), data)
})

test("a snapshot makes a machine, and a fork copies the disk", async () => {
  const parent = await hb.create({ name: "p" })
  await parent.exec("echo kept > /data/file")
  const saved = await (await parent.stop()).saveSnapshot("saved")
  assert.deepEqual([saved.name, saved.state], ["saved", "ready"])
  const child = await hb.create({ name: "c", snapshotId: saved.id })
  assert.equal((await child.exec("cat /data/file")).stdout, "kept\n")
  const kids = await parent.fork("kid", 2)
  assert.deepEqual(kids.map((k) => [k.name, k.state]), [["kid-1", "stopped"], ["kid-2", "stopped"]])
  assert.equal((await (await kids[1].start()).exec("cat /data/file")).stdout, "kept\n")
})

test("it reads no token it was not given", async () => {
  const token = process.env.HOSTBOX_TOKEN
  delete process.env.HOSTBOX_TOKEN
  try {
    const error = await new Hostbox().get("t").catch((e) => e)
    assert.ok(error instanceof MissingKey)
    assert.deepEqual([error.code, error.status, error.requestId.slice(0, 4)], ["missing_key", 401, "req_"])
  } finally {
    process.env.HOSTBOX_TOKEN = token
  }
})

