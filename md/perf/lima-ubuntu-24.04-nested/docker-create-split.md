# Where a Docker create's time goes, on a 4-CPU Ubuntu VM

Create to first exec on Docker, split by step, through the API, on a release built from the 2026-12-09 source installed with the Docker runtime. The raw numbers, every sample, are in [`docker-create-split.json`](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/docker-create-split.json). The decision they lead to is in [performance](/hostbox/spec/performance/#what-gets-there).

**The host.** A Lima virtual machine under Apple's hypervisor: Ubuntu 24.04 arm64, kernel 6.8, 4 vCPUs, 7.7 GiB, ext4 on a virtio disk, Docker Engine 29.1.3 with the containerd image store and two image records besides the install's. The pool is an xfs file on a loop device, sized by the installer. The virtual machine shares the Mac's CPUs with other work, and the Mac's load average was 7.5 to 14 through the runs: the load of each round is in the table. A guest under Apple's hypervisor sees no steal time, so the load moves the tails most, and these are not the numbers of a quiet host. The release's `base` was built with one line of `templates/base/snapshot.sh` changed, the date it checks on the pinned day's `trixie-security` index, since the index that day now carries `Mon, 07 Dec 2026 23:22:40 UTC`; the timed code is the commit's.

**The runs.** A driver on the standard library, as root inside the virtual machine, on one kept-alive connection to `127.0.0.1:8817` with the owner token: for each sample, `POST /v1/machines` of `base` with `egress` `none`, or `allowlist` naming `example.com`, then `GET /v1/operations/{id}?wait=25s` until it succeeds, then `POST /v1/machines/{id}/exec` of `echo <nonce>`, checked, then a delete, waited for. One warm-up a mode, then the two modes in turn, alternating which goes first. "Plain" is the release as installed. "Steps" is the same file with sixteen `base.step` calls added inside the Docker runtime's `disk` and `launch` calls, swapped in and `hostboxd` restarted, so the operation's `steps` splits them; the release's own file was put back and its hash checked after each turn. Rounds 1 and 3 alternate plain and steps in turns of 10, three turns; round 2 is steps alone.

p50 / p95 in ms, 30 samples each:

| Round, code, Mac load | Mode | Create to first exec | `POST` to its `202` | `202` to `succeeded` | The first exec | Delete |
|---|---|---|---|---|---|---|
| 1, plain, 10.9 to 14.0 | `none` | 205 / 938 | 21 / 64 | 149 / 878 | 29 / 41 | 89 / 214 |
| 1, steps | `none` | 202 / 597 | 20 / 33 | 150 / 532 | 31 / 39 | 86 / 192 |
| 2, steps, 7.5 to 8.3 | `none` | 159 / 250 | 17 / 34 | 112 / 172 | 29 / 46 | 66 / 104 |
| 3, plain, 6.2 to 14.1 | `none` | 167 / 524 | 18 / 46 | 117 / 388 | 31 / 75 | 70 / 180 |
| 3, steps | `none` | 163 / 380 | 17 / 47 | 117 / 298 | 30 / 48 | 67 / 193 |
| 1, plain, 10.9 to 14.0 | `allowlist` | 515 / 1737 | 21 / 42 | 459 / 1648 | 29 / 41 | 300 / 1476 |
| 1, steps | `allowlist` | 517 / 1562 | 21 / 36 | 455 / 1511 | 33 / 39 | 284 / 1302 |
| 2, steps, 7.5 to 8.3 | `allowlist` | 386 / 477 | 17 / 21 | 341 / 439 | 27 / 36 | 242 / 268 |
| 3, plain, 6.2 to 14.1 | `allowlist` | 397 / 969 | 18 / 42 | 346 / 893 | 30 / 53 | 245 / 350 |
| 3, steps | `allowlist` | 410 / 876 | 18 / 41 | 365 / 786 | 29 / 54 | 253 / 413 |

Within a round, plain and steps differ by less than the rounds differ from each other, so the steps cost nothing that shows.

By step, round 2, the quietest, p50 / p95 in ms and the share of the p50:

| Step | `none` | `allowlist` | Whose |
|---|---|---|---|
| `POST` to its `202`: the template's inspect, the checks, the commit, its sync | 17 / 34, 10% | 17 / 21, 4% | hostbox's and one engine inspect |
| The disk: the uid, `xfs_quota`, the volume | 6 / 12, 3% | 6 / 8, 2% | hostbox's 2, `xfs_quota` 1, the engine's 2 |
| The machine network | 1 / 2 | 14 / 27, 4% | The engine's |
| Container create | 24 / 37, 15% | 26 / 45, 7% | The engine's |
| The proxy image's check | | 9 / 12, 2% | The engine's |
| `/data`'s tree | 5 / 8, 3% | 4 / 7, 1% | The engine's |
| Container start, and its inspect | 62 / 102, 39% | 83 / 110, 21% | The engine's |
| The resolver helper: create, start, wait, remove | | 109 / 139, 28% | The engine's |
| The proxy joining the network | | 20 / 40, 5% | The engine's |
| The policy handed to the proxy | | 43 / 51, 11% | The engine's exec and the proxy's Python |
| Between the calls: observations, commits, waits | 12 / 26, 8% | 13 / 20, 3% | hostbox's |
| The first exec | 29 / 46, 18% | 27 / 36, 7% | The engine's exec, 25 and 23 of it inside `hostboxd` |

Over all 90 steps samples a mode the shares are the same within 2 points: on `none` the container's create, tree, start, and inspect are 58% of the p50 of 170, and hostbox's own work, the `202`, the uid and quota, and the time between the calls, is 19%. On `allowlist` the helper is 29% of 418.

**The limiter** is the engine's container lifecycle. On `none`, the default, the container's create and start are 85 of 159 ms, and with the disk and the operation's bookkeeping that a shell made beforehand would also skip, 109. On `allowlist` the engine's work is 80% of the p50, and its largest part is a second container on every create, the resolver helper.

**The policy on the proxy's stdin.** `hostboxd` now writes each policy to the running proxy's stdin through the engine's attach, where it ran an exec of the proxy's control in the proxy's container ([security](/hostbox/spec/security/#egress)). Measured on the same virtual machine, on a release of the change merged with the re-pinned Debian snapshot that `base` needs, installed with `--runtime docker`: the same driver, `allowlist` alone. The three files the change touches, `hostbox/runtime/docker.py` and `hostbox/egress/control.py` and `docker.py`, were swapped in the install between the original and changed versions, `hostboxd` restarted, each turn a warm-up and 10 samples, in the order ABBAAB and then BAABBA; the release's own files were put back and their hashes checked after each round. Both copies of `runtime/docker.py` carry four `base.step` calls: `egress` before `_egress`, `policy` before the comparison that sends the policy, `egress-end` after it, and `trust`. So `policy` is the handover, and `egress` holds the whole launch before it, the first step named holding the time before it. The Mac's load average was 5.6 to 6.6 in round 1, while two gates ran on it, and 4.6 to 5.0 in round 2. p50 / p95 in ms, 30 samples each:

| Round, code | Create to first exec | `POST` to its `202` | `202` to `succeeded` | The first exec | Delete | The policy step |
|---|---|---|---|---|---|---|
| 1, exec | 307 / 323 | 13 / 15 | 271 / 285 | 24 / 29 | 217 / 229 | 36.3 / 44.5 |
| 1, stdin | 273 / 306 | 13 / 15 | 234 / 267 | 25 / 30 | 188 / 200 | 2.1 / 3.0 |
| 2, exec | 306 / 335 | 12 / 18 | 272 / 302 | 23 / 30 | 219 / 242 | 35.0 / 41.2 |
| 2, stdin | 266 / 314 | 11 / 15 | 233 / 276 | 23 / 28 | 184 / 216 | 2.1 / 2.7 |

The handover went from 35 to 2 ms at p50, and a create to first exec, and a delete, which sends the policy too, each gained about 35 ms. The rest of the launch did not move: `egress` was 217 and 222 ms with the exec, and 218 and 216 with stdin. The samples are in `docker-create-split.json` as rounds `F331-1` and `F331-2`, code `exec` and `stdin`, with the steps `egress` and `policy`.

The commands, and the driver as it ran, `drive.py`:

```sh
sudo sh install.sh --from hostbox-0.1.0-linux-arm64.tar.gz --yes
sudo python3 drive.py split.jsonl 10 plain   # OUT ROUNDS LABEL: one turn
```

```python
import http.client
import json
import os
import sys
import time
import uuid

TOKEN = open("/etc/hostbox/token").read().strip()
conn = http.client.HTTPConnection("127.0.0.1", 8817, timeout=60)


def call(method, path, body=None, headers=None):
    h = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    if method in ("POST", "PATCH", "DELETE"):
        h["Idempotency-Key"] = str(uuid.uuid4())
    h |= headers or {}
    data = None if body is None else json.dumps(body).encode()
    conn.request(method, path, data, h)
    r = conn.getresponse()
    raw = r.read()
    return r.status, (json.loads(raw) if raw else None)


def settle(op):
    while op["state"] not in ("succeeded", "failed"):
        code, op = call("GET", f"/v1/operations/{op['id']}?wait=25s")
        assert code == 200, (code, op)
    return op


def one(mode, n, label):
    word = uuid.uuid4().hex
    egress = {"mode": mode, "hosts": ["example.com"] if mode == "allowlist" else []}
    body = {"templateId": "base", "name": f"split-{mode[:2]}-{n}", "egress": egress}
    t0 = time.perf_counter()
    code, op = call("POST", "/v1/machines", body)
    t1 = time.perf_counter()
    assert code == 202, (code, op)
    op = settle(op)
    t2 = time.perf_counter()
    assert op["state"] == "succeeded", op
    mid = op["machineId"]
    code, ran = call("POST", f"/v1/machines/{mid}/exec", {"argv": ["echo", word]})
    t3 = time.perf_counter()
    assert code == 200 and ran["stdout"] == word + "\n", (code, ran)
    code, gone = call("DELETE", f"/v1/machines/{mid}", headers={"X-Confirm-Delete": mid})
    assert code == 202, (code, gone)
    gone = settle(gone)
    t4 = time.perf_counter()
    ms = lambda a, b: round((b - a) * 1000, 2)  # noqa: E731
    return {"label": label, "mode": mode, "n": n,
            "total": ms(t0, t3), "post": ms(t0, t1), "op": ms(t1, t2),
            "exec": ms(t2, t3), "delete": ms(t3, t4), "execMs": ran["durationMs"],
            "steps": op.get("steps"), "load": open("/proc/loadavg").read().split()[:3]}


def main():
    out, rounds = sys.argv[1], int(sys.argv[2])
    label = sys.argv[3] if len(sys.argv) > 3 else "plain"
    for mode in ("none", "allowlist"):  # warm-ups, not recorded
        one(mode, 0, label)
    with open(out, "a") as f:
        for n in range(1, rounds + 1):
            for mode in (("none", "allowlist") if n % 2 else ("allowlist", "none")):
                s = one(mode, n, label)
                f.write(json.dumps(s) + "\n")
                f.flush()
                print(label, mode, n, s["total"], s["post"], s["op"], s["exec"], flush=True)
    os.sync()


main()
```

The step names, in the order a create meets them: `uid`, `volumes`, `quota`, `diskvolume`, `hold` in `disk`; then `launch` for the first inspect, the disk's owners, and the image's declared paths, `network`, `create`, `check`, `tree`, `start`, `inspect`, `resolver`, `egress`, `join`, `policy`, and `trust` in `launch`. `trust` is under 0.1 ms with no secrets.
