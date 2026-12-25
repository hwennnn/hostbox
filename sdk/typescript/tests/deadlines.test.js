import assert from "node:assert/strict"
import test from "node:test"
import { Hostbox, Machine } from "../src/index.js"

const pending = (id) => ({ id, machineId: id, state: "running" })

for (const scenario of ["fork", "success", "failure", "backoff", "retry", "transport", "hint"]) {
  test(`wait deadline during ${scenario}`, async (t) => {
    let now = 0
    const methods = [], limits = []
    const clock = globalThis.performance
    globalThis.performance = { now: () => now }
    t.after(() => { globalThis.performance = clock })
    t.mock.method(Date, "now", () => now)
    t.mock.method(globalThis, "setTimeout", (resolve, ms) => {
      if (scenario === "fork") return limits.push(ms)
      now += ms
      resolve()
    })
    t.mock.method(globalThis, "clearTimeout", () => {})
    t.mock.method(AbortSignal, "timeout", (ms) => {
      if (methods.length) limits.push(ms)
      return new AbortController().signal
    })
    const fetch = async (url, { method }) => {
      methods.push(method)
      if (method === "POST") {
        return Response.json(scenario === "fork" ? { operations: [pending("a"), pending("b")] } : pending("b"))
      }
      if (scenario === "transport") {
        now += 1000
        throw new DOMException("poll expired", "TimeoutError")
      }
      if (scenario === "hint" && limits.length === 1) {
        return Response.json({ error: { retryable: true, retryAfterSeconds: 3 } }, { status: 503 })
      }
      if (["backoff", "retry"].includes(scenario) && limits.length === 1) {
        now += scenario === "backoff" ? 950 : 250
        return Response.json({ error: { retryable: true } }, { status: 503 })
      }
      const op = pending(url.pathname.split("/").at(-1))
      if (scenario === "fork") now += op.id === "a" ? 600 : 0
      else now += scenario === "retry" ? 200 : 1100
      const state = scenario === "failure" ? "failed" : "succeeded"
      return Response.json({ ...op, state, machine: op, error: {} })
    }
    const hb = new Hostbox({ url: "https://sdk.invalid", token: "fake", fetch })
    if (scenario === "fork") {
      const kids = await new Machine(hb, { id: "parent" }).fork("kid", 2, { timeout: 1 })
      assert.deepEqual(kids.map((kid) => kid.id), ["a", "b"])
    } else if (scenario === "retry") {
      assert.equal((await hb.create({}, { timeout: 1 })).id, "b")
    } else {
      await assert.rejects(hb.create({}, { timeout: 1 }), { name: "TimeoutError", message: /operation b/ })
    }
    const expected = { fork: [1000, 400], retry: [1000, 650] }[scenario] ?? [1000]
    assert.deepEqual(methods, ["POST", ...expected.map(() => "GET")])
    assert.deepEqual(limits, expected)
    if (["backoff", "hint"].includes(scenario)) assert.equal(now, 1000)
  })
}

for (const [timeout, state] of [[0, "succeeded"], [0, "running"], [undefined, "running"]]) {
  test(`initial ${state} with timeout ${timeout}`, async () => {
    const methods = []
    const fetch = async (url, { method }) => {
      methods.push(method)
      if (method === "GET") assert.equal(url.searchParams.get("wait"), "25s")
      const reply = method === "POST" ? state : "succeeded"
      return Response.json({ ...pending("b"), state: reply, machine: { id: "b" } })
    }
    const hb = new Hostbox({ url: "https://sdk.invalid", token: "fake", fetch, retrySeconds: 0 })
    const result = hb.create({}, { timeout })
    if (timeout === 0 && state === "running") {
      await assert.rejects(result, { name: "TimeoutError", message: /operation b/ })
    } else {
      assert.equal((await result).id, "b")
    }
    assert.deepEqual(methods, timeout == null ? ["POST", "GET"] : ["POST"])
  })
}

for (const mode of ["delayed", "bounded", "backoff"]) {
  test(`fork failure stops ${mode} sibling`, { timeout: 1500 }, async (t) => {
    let fail, release, sibling, discarded = false
    const timers = new Map(), calls = []
    t.mock.method(globalThis, "setTimeout", (fn, ms) => {
      timers.set(fn, ms)
      if (ms === 100) fail()
      return fn
    })
    t.mock.method(globalThis, "clearTimeout", (fn) => timers.delete(fn))
    const fetch = async (url, { method, signal }) => {
      const id = url.pathname.split("/").at(-1)
      calls.push(id)
      if (method === "POST") return Response.json({ operations: [pending("a"), pending("b")] })
      if (id === "a") {
        await new Promise((resolve) => { fail = resolve })
        return Response.json({ ...pending(id), state: "failed", error: { code: "start_failed" } })
      }
      if (sibling) return Response.json({ ...pending(id), state: "succeeded", machine: { id } })
      sibling = signal
      if (mode === "backoff") return Response.json({ error: { retryable: true } }, { status: 503 })
      fail()
      await new Promise((resolve) => { release = resolve })
      return new Response(new ReadableStream({
        start(controller) { controller.enqueue(new TextEncoder().encode(JSON.stringify(pending(id)))) },
        cancel() { discarded = true },
      }))
    }
    const hb = new Hostbox({ url: "https://sdk.invalid", token: "fake", fetch })
    const parent = new Machine(hb, { id: "parent" })
    const options = mode === "bounded" ? { timeout: 5 } : {}
    await assert.rejects(parent.fork("kid", 2, options), { name: "StartFailed", operationId: "a" })
    assert.equal(timers.size, 0)
    if (release) assert.ok(sibling.aborted)
    release?.()
    await new Promise(setImmediate)
    assert.deepEqual(calls, ["fork", "a", "b"])
    assert.equal(timers.size, 0)
    if (release) assert.ok(discarded)
  })
}
