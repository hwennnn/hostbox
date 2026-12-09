"""Fill a Docker install with idle 256 MiB machines one at a time, sampling what the
host holds after each, then time execs in the full pool with 0, 1, 4, and every
machine spinning a CPU. Run as root on the host: python3 density.py OUT MODE MAX."""

import http.client
import json
import os
import socket
import statistics
import sys
import time
import uuid

API = http.client.HTTPConnection("127.0.0.1", 8817, timeout=120)
CG = "/sys/fs/cgroup"
MEMINFO = ("MemTotal", "MemFree", "MemAvailable", "Cached", "AnonPages", "Shmem",
           "Slab", "SReclaimable", "SUnreclaim", "KernelStack", "PageTables", "Percpu")
SPIN = ["hostbox-job", "start", "spin", "--", "sha256sum", "/dev/zero"]
STAT = ("anon", "file", "kernel", "sock", "shmem", "slab", "kernel_stack", "pagetables")


class Engine(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect("/var/run/docker.sock")


def call(method, path, body=None, headers=None):
    token = open("/etc/hostbox/token").read().strip()
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if method in ("POST", "PATCH", "DELETE"):
        h["Idempotency-Key"] = str(uuid.uuid4())
    data = None if body is None else json.dumps(body)
    for again in (True, False):
        try:
            API.request(method, path, data, h | (headers or {}))
            r = API.getresponse()
            break
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
            API.close()  # an idle connection ends; the key makes a retry safe
            if not again:
                raise
    raw = r.read()
    return r.status, json.loads(raw) if raw else None


def settle(op):
    while op["state"] not in ("succeeded", "failed"):
        op = call("GET", f"/v1/operations/{op['id']}?wait=25s")[1]
    return op


def kib(path, keys):
    out = {}
    for line in open(path):
        name, _, rest = line.partition(":")
        if name in keys:
            out[name] = int(rest.split()[0])
    return out


def proc(pid):
    return kib(f"/proc/{pid}/smaps_rollup", ("Rss", "Pss"))


def unit_pid(unit):
    return int(open(f"{CG}/system.slice/{unit}/cgroup.procs").readline())


def cgroup(path):
    stat = dict(line.split() for line in open(f"{path}/memory.stat"))
    return {"current": int(open(f"{path}/memory.current").read()) >> 10} | {
        k: int(stat[k]) >> 10 for k in STAT
    }


def sample(n, machines):
    engine = Engine("docker")
    engine.request("GET", "/containers/json")
    containers = json.loads(engine.getresponse().read())
    shims = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            argv = open(f"/proc/{pid}/cmdline").read().split("\0")
            if argv[0].endswith("containerd-shim-runc-v2"):
                shims[argv[argv.index("-id") + 1]] = proc(pid)
        except (OSError, ValueError):
            continue
    guests, others = {}, {}
    for c in containers:
        row = {"shim": shims.get(c["Id"])}
        for parent in ("hostbox.slice", "system.slice"):  # the proxy's is the engine's
            if os.path.isdir(scope := f"{CG}/{parent}/docker-{c['Id']}.scope"):
                row |= cgroup(scope)
        mine = c["Labels"].get("hostbox.machine")
        (guests if mine in machines else others)[mine or c["Names"][0]] = row
    return {
        "n": n, "at": time.time(), "load": open("/proc/loadavg").read().split()[:3],
        "meminfo": kib("/proc/meminfo", MEMINFO),
        "units": {u: int(open(f"{CG}/{u}/memory.current").read()) >> 10 for u in (
            "hostbox.slice", "system.slice/docker.service",
            "system.slice/containerd.service", "system.slice/hostboxd.service")},
        "procs": {name: proc(unit_pid(f"{unit}.service")) for name, unit in (
            ("dockerd", "docker"), ("containerd",) * 2, ("hostboxd",) * 2
        )},
        "guests": guests, "others": others,
    }


def both(n, machines):
    first = sample(n, machines)
    os.sync()
    open("/proc/sys/vm/drop_caches", "w").write("3")
    time.sleep(2)
    return {"cached": first, "dropped": sample(n, machines)}


def stats(taken):
    taken = sorted(taken)
    return {"n": len(taken), "p50": round(statistics.median(taken), 2),
            "p95": round(taken[int(len(taken) * 0.95) - 1], 2), "max": taken[-1]}


def execs(machines, rounds, busy=()):
    """Execs in spinning machines wait on their own CPU limit, so the two kinds are
    told apart: an idle machine's wait is the one its neighbours cause."""
    taken = {m: [] for m in machines}
    for _ in range(rounds):
        for m in machines:
            word = uuid.uuid4().hex
            t0 = time.perf_counter()
            code, ran = call("POST", f"/v1/machines/{m}/exec", {"argv": ["echo", word]})
            taken[m].append(round((time.perf_counter() - t0) * 1000, 2))
            assert code == 200 and ran["stdout"] == word + "\n", (code, ran)
    kinds = {"idle": [m for m in machines if m not in busy], "busy": list(busy)}
    return {"all": stats(sum(taken.values(), []))} | {
        kind: stats(sum((taken[m] for m in ms), [])) for kind, ms in kinds.items() if ms
    } | {"ms": taken}


def main():
    out, mode, most = sys.argv[1], sys.argv[2], int(sys.argv[3])
    egress = {"mode": mode, "hosts": ["example.com"] if mode == "allowlist" else []}
    machines, f = [], open(out, "a")

    def write(row):
        f.write(json.dumps({"mode": mode} | row) + "\n")
        f.flush()

    try:
        write({"fill": both(0, set())})
        while len(machines) < most:
            n = len(machines)
            body = {"templateId": "base", "memMiB": 256, "persistentDiskGiB": 1,
                    "egress": egress, "failFast": True, "name": f"dense-{n}"}
            code, op = call("POST", "/v1/machines", body)
            if code == 202:
                machines.append(op["machineId"])
                op = settle(op)
            if code != 202 or op["state"] != "succeeded":
                write({"refused": n + 1, "code": code, "answer": op})
                break
            time.sleep(3)
            row = both(len(machines), set(machines))
            if len(machines) == 1:
                row["alone"] = execs(machines, 20)
            write({"fill": row})
            left = row["dropped"]["meminfo"]["MemAvailable"]
            print(mode, len(machines), left >> 10, flush=True)
            if left < 700 << 10:
                break
        if "--busy" in sys.argv:
            busy = 0
            for k in sorted({min(k, len(machines)) for k in (0, 1, 4, len(machines))}):
                for m in machines[busy:k]:
                    code, _ = call("POST", f"/v1/machines/{m}/exec", {"argv": SPIN})
                    assert code == 200
                busy = max(busy, k)
                time.sleep(5)
                timed = execs(machines, 20, machines[:busy])
                held = sample(len(machines), set(machines))
                write({"busy": busy, "execs": timed, "at": held})
                print(mode, "busy", busy, flush=True)
    finally:
        failed = 0
        for m in machines:  # recorded as each create was accepted
            try:
                code, op = call("DELETE", f"/v1/machines/{m}",
                                headers={"X-Confirm-Delete": m})
                said = settle(op)["state"] if code == 202 else code
            except Exception as e:
                said = repr(e)
            print("delete", m, said, flush=True)
            failed += said != "succeeded"
        os.sync()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
