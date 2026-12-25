"""Where a new desktop's first screen goes: one JSON line a run, from the create to the
first screenshot that is drawn, on the host's clock and the guest's.

sudo /opt/hostbox/VERSION/bin/python first_frame.py RUNS [TEMPLATE] >> OUT.jsonl
"""

import json
import os
import struct
import sys
import time
import zlib
from pathlib import Path

from hostbox.client.client import Client

# The guest's clock and boot, its disks' counters, and each process's start and CPU.
PROBE = r"""read up _ </proc/uptime; echo "now $(date +%s.%N) $up $(getconf CLK_TCK)"
for d in vda vdb; do
  [ -e /sys/block/$d/stat ] && echo "blk $d $(cat /sys/block/$d/stat)"
done
for p in /proc/[0-9]*; do
  s=$(cat $p/stat 2>/dev/null) &&
    printf "ps %s\t%s\n" "$(tr '\0\n' '  ' <$p/cmdline | cut -c1-90)" "$s"
done; :"""
EVERY = 0.5  # seconds between screenshots, as scripts/journey.sh takes them
DRAWN_SECONDS = 120  # a screen still blank by then fails the run


def drawn(png: bytes) -> bool:
    """As the journey reads it: 32 byte values or more in the filtered rows."""
    at, data = 8, b""
    while at < len(png):
        n, chunk = struct.unpack(">I4s", png[at : at + 8])
        data += png[at + 8 : at + 8 + n] if chunk == b"IDAT" else b""
        at += 12 + n
    return len(set(zlib.decompress(data))) >= 32


def probe(client: Client, machine: str) -> dict:
    out = client.exec(machine, {"argv": ["sh", "-c", PROBE]})["stdout"]
    seen: dict = {"ps": []}
    for line in out.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "now":
            now, up, tck = map(float, rest.split())
            seen["booted"], seen["tck"] = now - up, tck
        elif kind == "blk":
            name, *counts = rest.split()
            seen[name] = {"reads": int(counts[0]), "readMiB": int(counts[2]) / 2048,
                          "readMs": int(counts[3]),
                          "writes": int(counts[4])}  # fmt: skip
        elif kind == "ps":
            cmd, _, stat = rest.partition("\t")
            fields = stat.rsplit(") ", 1)[1].split()
            cpu = int(fields[11]) + int(fields[12])
            seen["ps"].append({"cmd": cmd.strip(), "cpu": cpu,
                               "start": int(fields[19])})
    return seen


def started(seen: dict, word: str, since: float) -> float | None:
    """When the first process whose command holds word started, from since, in s."""
    at = [p["start"] / seen["tck"] for p in seen["ps"] if word in p["cmd"]]
    return round(seen["booted"] + min(at) - since, 3) if at else None


def run(client: Client, template: str) -> dict:
    began = time.time()
    asked = {"templateId": template, "persistentDiskGiB": 1}
    accepted = client.create(asked)
    machine = accepted.get("machineId") or accepted["id"]
    try:  # a create that fails leaves its machine stopped, with its disk
        client.settle(accepted)
        ran = time.time()
        ops = client.operations(machine)
        steps = {s["step"]: s["ms"] for o in ops for s in o.get("steps", [])}
        before = probe(client, machine)
        asked = time.time()
        client.desktop(machine, {"action": "start"})
        answered, shots = time.time(), 0
        while not drawn(client.screenshot(machine)):
            if time.time() - answered > DRAWN_SECONDS:
                raise RuntimeError(f"{machine}: no screen drawn in {DRAWN_SECONDS} s")
            shots += 1
            time.sleep(EVERY)
        first = time.time()
        after = probe(client, machine)
    finally:  # waited for, so a failed delete fails the run and runs never overlap
        client.settle(client.delete(machine, client.machine(machine)["name"]))
    cpu = {}
    for p in after["ps"]:
        name = p["cmd"].split(" ")[0].rsplit("/", 1)[-1] or "?"
        kind = next((w[7:] for w in p["cmd"].split() if w.startswith("--type=")), "")
        key = f"{name} {kind}".strip()
        cpu[key] = round(cpu.get(key, 0) + p["cpu"] / after["tck"], 2)
    at = {"guestBooted": round(after["booted"] - began, 3),
          "init": started(after, "hostbox-agent", began),
          "running": round(ran - began, 3),
          "asked": round(asked - began, 3), "Xvnc": started(after, "Xvnc", began),
          "openbox": started(after, "openbox", began),
          "broker": started(after, "browser.py serve", began),
          "chromium": started(after, "chromium", began),
          "zygote": started(after, "--type=zygote", began),
          "gpu": started(after, "--type=gpu-process", began),
          "renderer": started(after, "--type=renderer", began),
          "answered": round(answered - began, 3),
          "drawn": round(first - began, 3)}  # fmt: skip
    disks = {d: {k: round(after[d][k] - before[d][k], 1) for k in after[d]}
             for d in ("vda", "vdb") if d in after and d in before}  # fmt: skip
    return {"template": template, "at": at, "steps": steps, "shots": shots + 1,
            "cpu": cpu, "disks": disks, "load": os.getloadavg()[0]}  # fmt: skip


def main() -> None:
    token = Path("/etc/hostbox/token").read_text().strip()
    client = Client("http://127.0.0.1:8817", token)
    template = (sys.argv[2:] or ["desktop"])[0]
    for _ in range(int(sys.argv[1])):
        print(json.dumps(run(client, template)), flush=True)


if __name__ == "__main__":
    main()
