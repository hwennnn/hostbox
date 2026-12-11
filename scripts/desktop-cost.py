"""What one desktop machine costs its host, driven through the API as an agent would,
as root on a Docker or Firecracker install with its own Python, which has websockets:
  /opt/hostbox/VERSION/bin/python scripts/desktop-cost.py OUT CASE [--tabs N]
      [--mem-mib M] [--template T] [--minutes M] [--settle S]
      [--allow HOST] [--watch] [--keep]
CASE is idle, plain, tabs, anim, loop, bare, stopped, suspended, or resumed, as
docs/perf/desktop-cost/README.md says.
It writes one JSON object to OUT and deletes the machine it made, unless --keep."""

import argparse
import contextlib
import http.client
import json
import os
import re
import statistics
import struct
import subprocess
import threading
import time
import uuid
from pathlib import Path

CG, API = Path("/sys/fs/cgroup"), ("127.0.0.1", 8817)
DROP, LIB = Path("/proc/sys/vm/drop_caches"), Path("/var/lib/hostbox")
UNITS = ("hostboxd.service", "docker.service", "containerd.service")
PAGES = r"""import http.server, random, urllib.parse
W = 'the of a page an agent reads with its browser and more words to fill it '
def heavy(n):
    rows = ''.join(f'<tr><td>{i}<td>row {i} of {n}<td>{i * 7}' for i in range(2000))
    return (f'<title>heavy {n}</title>' + '<canvas width=1280 height=800></canvas>' * 6
            + f'<script src="/big.js?n={n}"></script><table>{rows}</table>'
            + ''.join(f'<p>{i}: ' + W * 12 for i in range(1500)))
def big(n):
    return ('var D=[' + ','.join('{a:%d,b:"%08x",c:[%d,%d]}' % (i, random.getrandbits(
        32), i, n) for i in range(100000)) + '];var M=new Map(D.map(d=>[d.b,d])),p=0;'
        'for(c of document.querySelectorAll("canvas")){const x=c.getContext("2d"),m=x.'
        'createImageData(1280,800),d=m.data,s=d.subarray(0,65536);crypto.getRandomValues(s);'
        'for(let i=65536;i<d.length;i+=65536)d.set(s.subarray(0,d.length-i),i);x.putIm'
        'ageData(m,0,0);p++}document.title+=" painted "+p')
ANIM = ('<title>anim</title><body style=margin:0><canvas id=c></canvas><script>const '
        'W=c.width=innerWidth,H=c.height=innerHeight,x=c.getContext("2d"),r=Math.random,'
        'b=[...Array(300)].map(()=>[r()*W,r()*H,4-8*r(),4-8*r()]);(function f(){x.fill'
        'Style="#123";x.fillRect(0,0,W,H);for(const p of b){p[0]=(p[0]+p[2]+W)%W;p[1]=('
        'p[1]+p[3]+H)%H;x.fillStyle=`hsl(${p[0]%360},80%,60%)`;x.beginPath();x.arc(p[0]'
        ',p[1],12,0,7);x.fill()}requestAnimationFrame(f)})()</script>')
PAGE = {'/anim': ANIM, '/plain': '<title>plain</title>' + ('<p>' + W * 8) * 30,
        '/form': '<title>form</title><p>' + W * 20 + '<input aria-label=Note><button on'
        'click="c.textContent=++n">Count</button><p id=c>0</p><script>let n=0</script>',
        '/': ''.join(f'<a href="/heavy?n={k}" target=_blank rel=noopener>heavy {k}</a> '
                     for k in range(1, 20))}
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        n = int(urllib.parse.parse_qs(url.query).get('n', ['0'])[0])
        made = {'/heavy': heavy, '/big.js': big}.get(url.path)
        body = made(n) if made else PAGE[url.path]
        self.send_response(200); self.end_headers(); self.wfile.write(body.encode())
server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page)
open('pages.port', 'w').write(str(server.server_port))
server.serve_forever()
"""  # fmt: skip


Refused = type("Refused", (Exception,), {})
PAGED = ("plain", "tabs", "anim", "loop")


def call(method, path, body=None, key=None, raw=False):
    api = http.client.HTTPConnection(*API, timeout=120)
    token = Path("/etc/hostbox/token").read_text().strip()
    api.request(method, path, None if body is None else json.dumps(body), {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Idempotency-Key": key or str(uuid.uuid4()),
        "X-Confirm-Delete": path.split("/")[-1]})
    r = api.getresponse()
    data = r.read()
    if r.status >= 400:
        raise Refused({"status": r.status} | json.loads(data or b"{}").get("error", {}))
    return data if raw else json.loads(data or b"null")


def settle(op):
    while op["state"] not in ("succeeded", "failed"):
        op = call("GET", f"/v1/operations/{op['id']}?wait=25s")
    return op


def kind(argv):
    """Which part of the desktop a process is; Chromium's argv is one string."""
    argv = [a for a in argv if a]
    argv = argv[0].split() if len(argv) == 1 else argv or ["?"]
    name = os.path.basename(argv[0])
    if "chrom" in name:
        typed = [a.split("=", 1)[1] for a in argv if a.startswith("--type=")]
        return "chromium-" + (typed[0] if typed else "browser")
    return name


def pairs(path):
    return dict(line.split()[:2] for line in path.read_text().splitlines())


def net(rows):
    """Bytes in and out of a namespace, loopback aside, from its /proc/net/dev."""
    nics = [r.split(":")[1].split() for r in rows.splitlines()[2:] if ":" in r
            and r.split(":")[0].strip() != "lo"]
    return [sum(int(n[0]) for n in nics), sum(int(n[8]) for n in nics)]


def cgroup(scope, proc=Path("/proc")):
    stat, cpu = pairs(scope / "memory.stat"), pairs(scope / "cpu.stat")
    pss, nic = {}, None
    for pid in (scope / "cgroup.procs").read_text().split():
        try:
            argv = (proc / pid / "cmdline").read_bytes().decode(errors="replace")
            rollup = (proc / pid / "smaps_rollup").read_text()
            nic = nic or net((proc / pid / "net/dev").read_text())
        except OSError:
            continue  # gone since the list was read
        k, held = kind(argv.split("\0")), re.search(r"^Pss:\s+(\d+)", rollup, re.M)
        n, kib = pss.get(k, (0, 0))
        pss[k] = (n + 1, kib + int(held[1]))
    mib = lambda n: round(int(n) / 2**20, 1)  # noqa: E731
    now, peak = ((scope / f"memory.{k}").read_text() for k in ("current", "peak"))
    return {"at": time.time(), "currentMiB": mib(now), "peakMiB": mib(peak)} | {
        f"{k}MiB": mib(stat[k]) for k in ("anon", "file", "shmem")} | {
        "cpuUsec": int(cpu["usage_usec"]),
        "oomKill": int(pairs(scope / "memory.events").get("oom_kill", 0)), "net": nic,
        "pssKiB": {k: {"procs": n, "kib": kib} for k, (n, kib) in sorted(pss.items())}}


def rest(samples):
    """Memory at rest, the median over the window, and CPU seconds a minute."""
    minutes = (samples[-1]["at"] - samples[0]["at"]) / 60
    med = lambda k: round(statistics.median(s[k] for s in samples), 1)  # noqa: E731
    cpu, last = (samples[-1]["cpuUsec"] - samples[0]["cpuUsec"]) / 1e6, samples[-1]
    def a_minute(k):  # any counter that went back was reset: no rate from them
        for a, b in zip(samples, samples[1:], strict=False):
            if any(y < x for x, y in zip(k(a), k(b), strict=False)):
                return None
        return round((sum(k(last)) - sum(k(samples[0]))) / minutes)

    return {k: med(k) for k in ("currentMiB", "anonMiB", "fileMiB", "shmemMiB")} | {
        "peakMiB": last["peakMiB"], "minutes": round(minutes, 2),
        "cpuSecondsPerMinute": round(cpu / minutes, 2) if minutes else None,
        "pssMiB": round(sum(p["kib"] for p in last["pssKiB"].values()) / 1024, 1),
        "netBytesPerMinute": a_minute(lambda s: s["net"] or [0]),
        "viewerBytesPerMinute": a_minute(lambda s: [s.get("viewerBytes", 0)])}


class Updates:
    """Whole RFB updates in the server's bytes, in raw 32-bit pixels, the encoding a
    client that sets none gets."""

    def __init__(self):
        self.held, self.done = bytearray(), 0

    def feed(self, data):
        self.held += data
        while (n := self.whole()) is not None:
            self.done += self.held[0] == 0
            del self.held[:n]

    def whole(self):
        b = self.held
        if not b:
            return None
        if b[0] == 2:  # a bell
            return 1
        if b[0] == 3:  # cut text
            end = 8 + struct.unpack(">I", b[4:8])[0] if len(b) >= 8 else None
        elif b[0] == 0:  # a framebuffer update
            end = 4
            for _ in range(struct.unpack(">H", b[2:4])[0] if len(b) >= 4 else 0):
                if len(b) < end + 12:
                    return None
                w, h, encoding = struct.unpack(">HHi", b[end + 4:end + 12])
                if encoding != 0:
                    raise ValueError(f"an update in encoding {encoding}, not raw")
                end += 12 + w * h * 4
            end = end if len(b) >= 4 else None
        else:
            raise ValueError(f"a server message of type {b[0]}")
        return end if end is not None and len(b) >= end else None


def watch(machine, stop, seen):
    """A viewer as the page is: RFB 3.8, and the next update asked once the last one
    has come whole and 100 ms after the last ask, so a still screen holds one ask."""
    from websockets.sync.client import connect

    path = f"/v1/machines/{machine}"
    ticket = call("POST", f"{path}/access", {"purpose": "vnc"})["ticket"]
    with connect(f"ws://{API[0]}:{API[1]}{path}/vnc", max_size=None,
                 subprotocols=["hostbox-vnc.v1", f"hostbox-ticket.{ticket}"]) as ws:
        ws.send(ws.recv()[:12])  # each of the server's steps is one message
        for _ in range(2):  # no password; then share the screen
            ws.send(b"\x01" if ws.recv() else b"")
        w, h = struct.unpack(">HH", ws.recv()[:4])  # and its 32-bit pixels, raw
        asked, incremental, updates, want = 0, 0, Updates(), 0
        while not stop.is_set():
            if updates.done >= want and time.monotonic() > asked + 0.1:
                ws.send(struct.pack(">BBHHHH", 3, incremental, 0, 0, w, h))
                asked, incremental, want = time.monotonic(), 1, updates.done + 1
            try:
                data = ws.recv(timeout=0.1)
            except TimeoutError:
                continue
            seen["bytes"] += len(data)
            updates.feed(data)


def units():
    found = {}
    for u in UNITS:  # Firecracker's host may run no engine
        with contextlib.suppress(OSError):
            found[u] = int(pairs(CG / "system.slice" / u / "cpu.stat")["usage_usec"])
    return found


def held(machine, lib=LIB):
    """Bytes of the host's disk that the machine's disk and memory image take."""
    paths = [*lib.glob(f"installs/*/disks/{machine}.ext4"),
             *lib.glob(f"installs/*/images/{machine}/*")]
    where = '{{or (index .Options "device") .Mountpoint}}'  # the pool's, mounted or not
    argv = ["docker", "volume", "inspect", "-f", where, "hostbox-disk-"]
    with contextlib.suppress(OSError):
        said = subprocess.run([*argv[:-1], argv[-1] + machine], capture_output=True,
                              text=True).stdout.strip()
        paths += [Path(d, f) for d, _, fs in os.walk(said) for f in fs] if said else []
    return sum(p.lstat().st_blocks * 512 for p in paths)


def scope_of(machine, lib=LIB):
    """The microVM's cgroup, which the jailer names by its uid, or the container's."""
    for record in lib.glob("installs/*/instances/*.json"):
        if (vm := json.loads(record.read_text()))["machine_id"] == machine:
            return CG / "hostbox.slice" / str(vm["uid"])
    mine = f"label=hostbox.machine={machine}"
    argv = ["docker", "ps", "-q", "--no-trunc", "--filter", mine]
    container = subprocess.run(argv, capture_output=True, text=True).stdout.split()[0]
    return CG / "hostbox.slice" / f"docker-{container}.scope"


def up(args, name, out):
    body = {"templateId": args.template, "persistentDiskGiB": 1, "failFast": True,
            "name": name, "memMiB": args.mem_mib, "egress": {"mode": "none"} | (
                {"mode": "allowlist", "hosts": [args.allow]} if args.allow else {})}
    key = str(uuid.uuid4())
    try:
        op = call("POST", "/v1/machines", body, key)
    except OSError:  # the answer was lost: the same key answers with the same create
        op = call("POST", "/v1/machines", body, key)
    machine = out["machine"] = op["machineId"]  # before the wait, so the delete has it
    if (op := settle(op))["state"] != "succeeded":
        raise Refused(op.get("error", {}))
    call("POST", f"/v1/machines/{machine}/desktop", {"action": "start"})
    for _ in range(300):
        try:
            return machine, act(machine)
        except Refused:
            time.sleep(2)  # the broker answers once Chromium is up
    raise Refused({"message": "the browser never answered"})


def ref(page, pattern):
    return re.search(pattern + r" \[(e\d+)\]", page["snapshot"])[1]


def act(machine, body=None):
    """A browser action, or with no body the snapshot."""
    at = f"/v1/machines/{machine}/browser/"
    return call("POST", at + "actions", body) if body else call("GET", at + "snapshot")


def open_pages(machine, case, tabs):
    """One page a tab, opened from the guest's index by clicks on its links."""
    job = ["hostbox-job", "start", "pages", "--", "python3", "pages.py"]
    write = ["sh", "-c", "cat >pages.py"]
    for argv in write, job, ["sleep", "2"], ["cat", "pages.port"]:
        body = {"argv": argv, "stdin": PAGES, "cwd": "/tmp"}
        said = call("POST", f"/v1/machines/{machine}/exec", body)
    base = "http://127.0.0.1:" + said["stdout"]
    pages = {"plain": ["/plain"], "anim": ["/anim"], "loop": ["/form"]}.get(
        case, [f"/heavy?n={k}" for k in range(tabs)])
    act(machine, {"type": "navigate", "url": base + "/"})
    time.sleep(3)
    for k in range(1, len(pages)):
        act(machine, {"type": "click", "ref": ref(act(machine), f'link "heavy {k}"')})
        time.sleep(3)
        act(machine, {"type": "tab", "tab": "t1", "action": "select"})
    act(machine, {"type": "navigate", "url": base + pages[0]})
    return base


def loop(machine, base, until, out):
    taken, k = [], 0
    while time.time() < until:
        t0, k = time.time(), k + 1
        try:
            act(machine, {"type": "navigate", "url": f"{base}/form?n={k}"})
            page = act(machine)
            act(machine, {"type": "click", "ref": ref(page, 'button "Count"')})
            note = ref(page, 'textbox "Note"')
            act(machine, {"type": "type", "ref": note, "text": f"w{k}"})
            call("GET", f"/v1/machines/{machine}/desktop/screenshot", raw=True)
        except (Refused, TypeError) as e:
            out["errors"].append({"at": time.time(), "said": str(e)})
        taken.append(time.time() - t0)
        time.sleep(max(0, 1 - taken[-1]))
    q = [round(t, 3) for t in sorted(taken)]
    out["loop"] = {"rounds": len(q), "p50": q[len(q) // 2], "p95": q[len(q) * 19 // 20]}


def meminfo():
    rows = pairs(Path("/proc/meminfo"))
    return {k: int(rows[k + ":"]) for k in ("MemTotal", "MemAvailable", "Cached")}


def diagnose(out):
    argv = ["journalctl", "-k", "-o", "cat", "--since", f"@{int(out['started'])}"]
    said = subprocess.run(argv, capture_output=True, text=True).stdout.splitlines()
    out["kernel"] = [x for x in said if re.search(r"oom|Killed process", x)][-20:]
    out |= {"slots": call("GET", "/v1/pool")["slots"], "meminfoAfterKiB": meminfo()}


def delete(machine):
    op = settle(call("DELETE", f"/v1/machines/{machine}"))
    if op["state"] != "succeeded":
        raise Refused(op.get("error", {}))


def noted(out, what, *args):
    try:
        what(*args)
    except Exception as e:  # noqa: BLE001, it is what the run found
        out["errors"].append({"at": time.time(), "said": f"{what.__name__}: {e}"})


def run(args, out):
    machine = up(args, f"cost-{args.case}-{int(time.time())}", out)[0]
    base = args.case in PAGED and open_pages(machine, args.case, args.tabs)
    gone = {"stopped": "stop", "suspended": "suspend"}.get(args.case)
    if args.case == "bare":
        call("POST", f"/v1/machines/{machine}/desktop", {"action": "stop"})
    time.sleep(args.settle)  # the pages load and the browser settles
    if gone and settle(call("POST", f"/v1/machines/{machine}/{gone}", {}))[
            "state"] != "succeeded":  # fmt: skip
        raise Refused({"message": f"the {gone} failed"})
    scope, stop, seen = not gone and scope_of(machine), threading.Event(), {"bytes": 0}
    if args.watch:
        seeing = (machine, stop, seen)
        threading.Thread(target=watch, args=seeing, daemon=True).start()
        time.sleep(10)  # the first frame, which the window leaves out
    sample = lambda: [] if gone else [cgroup(scope) | {"viewerBytes": seen["bytes"]}]  # noqa: E731
    until, was, samples = time.time() + args.minutes * 60, units(), sample()
    looping = threading.Thread(target=loop, args=(machine, base, until, out))
    looping.start() if args.case == "loop" else None
    while time.time() < until:
        time.sleep(min(10, max(0, until - time.time())))
        samples += sample()
    stop.set()
    looping.join() if args.case == "loop" else None
    spent = {u: round((t - was[u]) / 1e6, 2) for u, t in units().items() if u in was}
    out |= {"samples": samples, "rest": samples and rest(samples), "viewer": args.watch
            and seen, "hostCpuSeconds": spent, "heldBytes": held(machine)}
    out["tabsAfter"] = None if gone or args.case == "bare" else act(machine)["tabs"]


def image(machine):
    """What the machine's memory image holds on disk, beside its files' sizes."""
    found = [p.stat() for p in LIB.glob(f"installs/*/images/{machine}/*")]
    return {"heldBytes": sum(f.st_blocks * 512 for f in found),
            "sizeBytes": sum(f.st_size for f in found)}  # fmt: skip


def timed(what, *args):
    began, said = time.time(), what(*args)
    return round(time.time() - began, 2), said


def shell(machine, script):
    body = {"argv": ["sh", "-c", script]}
    return call("POST", f"/v1/machines/{machine}/exec", body)["stdout"].split()[0]


def lifecycle(machine, verb):
    if (op := settle(call("POST", f"/v1/machines/{machine}/{verb}", {})))[
            "state"] != "succeeded":  # fmt: skip
        raise Refused(op.get("error", {}))


def resumed(args, out):
    """Two suspends and resumes of a desktop whose browser ran, with a tmpfs file of
    random bytes hashed before them and after each resume."""
    machine = up(args, f"cost-resumed-{int(time.time())}", out)[0]
    open_pages(machine, "plain", 1)
    time.sleep(60)
    out["mark"] = shell(machine, "head -c 64M /dev/urandom >/dev/shm/mark; "
                                 "sha256sum /dev/shm/mark")  # fmt: skip
    for _ in range(2):
        took, _ = timed(lifecycle, machine, "suspend")
        r = {"suspendSeconds": took} | image(machine)
        r["resumeSeconds"] = timed(lifecycle, machine, "resume")[0]
        r["firstSnapshotSeconds"], page = timed(act, machine)
        r |= {"tabs": page["tabs"], "mark": shell(machine, "sha256sum /dev/shm/mark")}
        out.setdefault("rounds", []).append(r)
        if r["mark"] != out["mark"]:
            out["errors"].append({"at": time.time(), "said": "the memory changed"})


def measure(args, out):
    os.sync()
    DROP.write_text("3")  # charge it what it reads
    try:
        noted(out, resumed if args.case == "resumed" else run, args, out)
        noted(out, diagnose, out)
    finally:  # whatever a read did
        if out.get("machine") and not args.keep:
            noted(out, delete, out["machine"])


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("case", choices=("idle", *PAGED, "bare", "stopped", "suspended",
                                        "resumed"))
    for flag, default in (("--tabs", 1), ("--mem-mib", None), ("--minutes", 5.0),
                          ("--settle", 60)):  # fmt: skip
        p.add_argument(flag, type=float if default == 5.0 else int, default=default)
    p.add_argument("--template", default="desktop")
    p.add_argument("--allow", help="egress allowlist with this one host, not none")
    p.add_argument("--watch", action="store_true")
    p.add_argument("--keep", action="store_true")
    args = p.parse_args()
    out = vars(args) | {"started": time.time(), "meminfoKiB": meminfo(),
                        "load": os.getloadavg(), "errors": []}
    try:
        measure(args, out)
    finally:
        Path(args.out).write_text(json.dumps(out) + "\n")
    raise SystemExit(1 if out["errors"] else 0)


if __name__ == "__main__":
    main()
