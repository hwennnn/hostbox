"""Usage: uv run python scripts/bench-engine-trace.py [rounds]

Name where create to first exec goes: run a hostboxd with every Engine API call and
every commit timed, drive create, exec, delete through the client, and print the
calls of the last round. Its timings are for attribution and are never reported as
bench numbers, because the wrappers add work.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter, sleep
from uuid import uuid4

from hostbox.client.client import HostboxError, Client
from hostbox.dirs import NAMES

ID = r"[0-9a-f]{16,}|m_[0-9a-z]+[-_a-z]*|i_[0-9a-z]+"
BOOT = """
import json, sys, time
from hostbox.runtime import docker_socket as s
from hostbox.store import store as st
trace = open(sys.argv[1], "a", buffering=1)
def note(kind, what, began):
    now = time.perf_counter()
    trace.write(json.dumps([round(began * 1000, 2), round((now - began) * 1000, 2), kind, what]) + "\\n")
inner = s.Engine.request
async def request(self, method, path, *rest, **more):
    began = time.perf_counter()
    try:
        return await inner(self, method, path, *rest, **more)
    finally:
        note("engine", f"{method} {path.split('?')[0]}", began)
s.Engine.request = request
outer = st.Store.transaction
from contextlib import contextmanager
@contextmanager
def transaction(self, *a, **k):
    began = time.perf_counter()
    with outer(self, *a, **k) as tx:
        yield tx
    note("commit", "transaction", began)
st.Store.transaction = transaction
from hostbox.cli.main import main
sys.argv = ["hostbox", "up", "--runtime", "docker"]
sys.exit(main())
"""


def main() -> None:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    with tempfile.TemporaryDirectory(prefix="hostbox-trace-") as home:
        path, log = Path(home), Path(home) / "trace.jsonl"
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
        env |= dict.fromkeys(NAMES, home)
        env["HOSTBOX_PORT"] = "0"
        daemon = subprocess.Popen(
            [sys.executable, "-c", BOOT, str(log)], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        try:
            while True:
                try:
                    url, token = (
                        (path / "hostboxd.url").read_text(),
                        (path / "token").read_text(),
                    )
                    client = Client(url, token)
                    client.healthz()
                    if token:
                        break
                except (FileNotFoundError, HostboxError):
                    pass
                sleep(0.05)
            for _ in range(rounds):
                log.write_text("")
                began = perf_counter()
                stamps = [("start", began)]
                answer = client.create({"name": f"trace-{uuid4().hex[:8]}"})
                stamps.append(("create accepted", perf_counter()))
                machine = client.settle(answer, 60)
                stamps.append(("create settled", perf_counter()))
                said = client.exec(machine["id"], {"argv": ["echo", "hi"]})
                assert said["exitCode"] == 0
                stamps.append(("exec answered", perf_counter()))
                client.settle(client.delete(machine["id"], machine["id"]), 60)
                stamps.append(("deleted", perf_counter()))
                sleep(0.2)
            rows = [json.loads(x) for x in log.read_text().splitlines()]
            marks = [(t * 1000, name) for name, t in stamps]
            events = sorted(
                [(t, 0, d, k, w) for t, d, k, w in rows]
                + [(t, 1, 0, "client", name) for t, name in marks]
            )
            zero = marks[0][0]
            for at, _, took, kind, what in events:
                print(f"{at - zero:9.1f} ms {took:8.1f} ms  {kind:7} {what}")
            sums: dict[str, list[float]] = {}
            for _, took, kind, what in rows:
                sums.setdefault(re.sub(ID, "<id>", what), []).append(took)
            print()
            for name, took in sorted(sums.items(), key=lambda x: -sum(x[1])):
                print(f"{sum(took):8.1f} ms {len(took):3} x  {name}")
        finally:
            daemon.terminate()
            daemon.wait(30)


if __name__ == "__main__":
    main()
