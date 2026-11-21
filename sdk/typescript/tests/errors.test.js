import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import { afterEach, test } from "node:test"
import * as sdk from "hostbox-sdk"

const hb = new sdk.Hostbox()

afterEach(async () => {
  for (const machine of await hb.list()) await machine.delete()
})

test("every code in the registry has its own error class", () => {
  const codes = JSON.parse(process.env.HOSTBOX_TEST_CODES)
  assert.deepEqual(Object.keys(sdk.errorsByCode).sort(), codes)
  for (const [code, kind] of Object.entries(sdk.errorsByCode)) {
    assert.equal(sdk[kind.name], kind)
    assert.ok(kind.prototype instanceof sdk.HostboxError)
    assert.equal(new kind({ message: "m" }).code, code)
  }
  assert.equal(new Set(Object.values(sdk.errorsByCode)).size, codes.length)
  assert.equal(sdk.raised({ code: "new_one" }).constructor, sdk.HostboxError)
})

test("the types declare every export and nothing else", async () => {
  const types = await readFile(new URL("../src/index.d.ts", import.meta.url), "utf8")
  const declared = [...types.matchAll(/^export (?:class|function|const) (\w+)/gm)].map((m) => m[1])
  assert.deepEqual(declared.sort(), Object.keys(sdk).sort())
})

async function refused(kind, call) {
  const error = await call().then(() => null, (e) => e)
  assert.ok(error instanceof kind, `${error} is not ${kind.name}`)
  assert.deepEqual([error.code, error.requestId.slice(0, 4)], [kind.code, "req_"])
  return error
}

test("each refusal rejects with its typed error", async () => {
  const machine = await hb.create({ name: "t" }, { idempotencyKey: "k" })
  await refused(sdk.NotFound, () => hb.get("nope"))
  await refused(sdk.NameTaken, () => hb.create({ name: "t" }))
  await refused(sdk.BadRequest, () => hb.create({ name: "-bad" }))
  await refused(sdk.UnknownField, () => hb.create({ colour: "red" }))
  await refused(sdk.SpecNotAllowed, () => hb.create({ memMiB: 9999 }))
  await refused(sdk.IdempotencyConflict, () => hb.create({ vcpus: 2 }, { idempotencyKey: "k" }))
  await refused(sdk.NotAFile, () => machine.readFile("/data/home"))
  await refused(sdk.MissingParent, () => machine.writeFile("/data/home/a/b", ""))
  await refused(sdk.MachineNotStopped, () => machine.saveSnapshot("s"))
  await machine.stop()
  await refused(sdk.MachineNotRunning, () => machine.exec("true"))
  await refused(sdk.InvalidKey, () => new sdk.Hostbox({ token: "hba_wrong" }).get("t"))
})

test("a failed operation rejects with its code and its operation", async () => {
  for (const name of ["a", "b"]) await hb.create({ name, memMiB: 2048 })
  const waiting = hb.create({ name: "c" }).catch((e) => e)
  while (!(await hb.list()).some((m) => m.name === "c")) await new Promise((r) => setTimeout(r, 50))
  await (await hb.get("c")).delete()
  const error = await waiting
  assert.ok(error instanceof sdk.Superseded)
  assert.deepEqual([error.operationId.slice(0, 3), error.requestId.slice(0, 4)], ["op_", "req_"])
})
